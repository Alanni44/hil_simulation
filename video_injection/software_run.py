"""连接视频策略、模型步号调度和本机 RTP 回环的软件试验。"""

from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import struct
import time

from .encoded_prefetch import EncodedVideoPlayback
from .annotation_geometry import inspect_geometry
from .model_clock import ModelObservation, RemoteModelObservation
from .resources import assess_30fps_steps, inspect_mp4
from .rtp import H264RtpPacketizer, RedundantRtpUdpSender, RtpSendError, RtpUdpSender, output_addresses
from .rtp_probe import rtp_packets_sha256
from .rs422_draft import SyncObservation, encode_frame
from .sei import encode_metadata, frame_metadata


class SoftwareVideoRun:
    """调用方提供模型步号；默认回环，可显式配置未经验收的网络联调。"""

    def __init__(self, catalog, policy_id, destination, *, output_interface=None, network_source=None, max_late_steps=0,
                 backup_destination=None, backup_source=None, backup_interface=None, clock_provenance=None):
        if clock_provenance not in (None, "SSH_CCORE_STATUS_UNQUALIFIED"):
            raise ValueError("不支持的文件视频时钟来源")
        self.clock_provenance = clock_provenance
        policy = catalog.get_policy(policy_id)
        destination, bind_host = output_addresses(destination, network_source, output_interface)
        backup_options = (backup_destination, backup_source, backup_interface)
        if any(value is not None for value in backup_options):
            if any(value is None for value in backup_options) or network_source is None:
                raise ValueError("主备联调须完整指定两路目标、源地址和网卡")
            backup_destination, backup_source = output_addresses(backup_destination, backup_source, backup_interface)
        asset = catalog.load_asset(policy["asset_id"])
        if policy["loop"] and asset.frames[-1].duration_us is None:
            # 早期目录未记录帧时长，重新检查源文件，不修改已存数据。
            asset = inspect_mp4(asset.path)
            if asset.sha256 != policy["asset_id"]:
                raise ValueError("视频资源已变化，请重新登记")
        self.policy = policy
        self.asset = asset
        self.annotations = catalog.policy_annotations(policy_id)
        self.annotation_source = "POLICY_SNAPSHOT"
        if self.annotations is None:
            # 旧策略没有保存创建时快照，不能把当前标注冒充历史版本。
            self.annotations = catalog.annotations(asset.sha256)
            self.annotation_source = "LEGACY_RUN_CREATION"
        self._annotations_by_frame = {}
        for annotation in self.annotations:
            self._annotations_by_frame.setdefault(annotation["frame_index"], []).append(annotation)
        self.annotation_geometry = (inspect_geometry(asset) if any("bounding_box" in annotation["details"]
                                                                   for annotation in self.annotations) else None)
        # 检查每个有标注的帧及最长时间/帧号，避免开始发送后才发现常规步号范围超限。
        for index in set(self._annotations_by_frame) | {len(asset.frames) - 1}:
            indexed = asset.frames[index]
            metadata = frame_metadata(asset, policy, frame_index=index, pts_us=indexed.pts_us,
                                      pixels_sha256="0" * 64, model_step=0xffffffffffffffff,
                                      annotations=self._annotations_by_frame.get(index, []),
                                      annotation_source=self.annotation_source, cycle=0xffffffffffffffff,
                                      stream_pts_us=0xffffffffffffffff, annotation_geometry=self.annotation_geometry)
            if self.clock_provenance is not None:
                metadata.update(model_time_source=self.clock_provenance, synchronization_qualified=False)
            if max_late_steps:
                metadata.update(observed_model_step=0xffffffffffffffff, observed_lateness_steps=max_late_steps)
            encode_metadata(metadata)
        self.destination = destination
        self.output_interface = output_interface
        self.network_source = network_source
        self.max_late_steps = max_late_steps
        self.backup = None if backup_destination is None else {"destination": backup_destination,
                                                               "source": backup_source, "interface": backup_interface}
        self.state = "PREPARING"
        self.events = []
        self._last_step = None
        self._consecutive_missed = 0
        self._rtp_sequence = 0
        self._stack = ExitStack()
        try:
            self._playback = self._stack.enter_context(EncodedVideoPlayback(asset, loop=policy["loop"],
                                                                            max_late_steps=max_late_steps))
            if self.backup is None:
                self._sender = self._stack.enter_context(RtpUdpSender(destination, bind=(bind_host, 0),
                                                                    interface=output_interface))
            else:
                self._sender = self._stack.enter_context(RedundantRtpUdpSender(
                    (destination, bind_host, output_interface), (backup_destination, backup_source, backup_interface)))
        except Exception:
            self._stack.close()
            raise

    def _record(self, kind, step, **fields):
        self.events.append({"kind": kind, "model_step": step, "local_monotonic_ns": time.monotonic_ns(), **fields})

    def prepare(self, *, timeout=0):
        """首帧可用后进入软件就绪状态；不声明物理同步或接收端就绪。"""
        if self.state != "PREPARING":
            raise ValueError("当前状态不能准备视频试验")
        try:
            if not self._playback.prepare(timeout=timeout):
                return False
        except Exception as exc:
            self.state = "FAULT"
            self._record("PREPARATION_FAILED", None, detail=str(exc))
            raise
        self.state = "ARMED"
        self._record("PREFETCH_READY", None, frame_index=0)
        return True

    def advance(self, model_step, *, manual_trigger=False, event=None, wait_timeout=0, model_observation=None):
        """在给定模型步号执行触发和发送；实际同步与时限不在本接口内证明。"""
        advance_started_ns = time.monotonic_ns()
        if self.state not in ("ARMED", "RUNNING"):
            raise ValueError("当前状态不能推进视频试验")
        if type(model_step) is not int or not 0 <= model_step <= 0xffffffffffffffff:
            raise ValueError("模型步号必须为无符号 64 位整数")
        if model_observation is not None:
            if isinstance(model_observation, (ModelObservation, RemoteModelObservation)):
                observed_step, observed_state = model_observation.model_step, model_observation.lifecycle
            elif isinstance(model_observation, SyncObservation):
                observed_step, observed_state = model_observation.frame.model_step, model_observation.frame.state
            else:
                raise ValueError("飞行状态观察类型无效")
            if observed_step != model_step or observed_state != "RUNNING":
                raise ValueError("飞行状态观察必须对应当前运行中的模型步号")
        if self._last_step is not None and model_step < self._last_step:
            self.invalidate_clock("CLOCK_REGRESSION", model_step)
            raise ValueError("模型步号回退，视频试验已停止")
        self._last_step = model_step
        if self.state == "ARMED":
            kind, value = self.policy["trigger_kind"], self.policy["trigger_value"]
            if kind == "MODEL_STEP" and model_step > value + self.max_late_steps:
                self.state = "FAULT"
                self._record("TRIGGER_MISSED", model_step, expected_step=value)
                raise ValueError("已错过配置的触发步号")
            triggered = ((kind == "MODEL_STEP" and value <= model_step <= value + self.max_late_steps)
                         or (kind == "MANUAL" and manual_trigger is True)
                         or (kind == "EVENT" and event == value))
            if not triggered:
                return None
            self._playback.start(model_step)
            self.state = "RUNNING"
            self._record("TRIGGERED", model_step, trigger_kind=kind, trigger_value=value)
        try:
            previous_drops = self._playback.scheduler.dropped_frames
            previous_unavailable = self._playback.unavailable_frames
            item = self._playback.advance(model_step, wait_timeout=wait_timeout)
            skipped = self._playback.scheduler.dropped_frames - previous_drops
            if skipped:
                first, last = self._playback.scheduler.last_dropped_range
                self._record("LATE_FRAMES_DROPPED", model_step, count=skipped, first_frame=first, last_frame=last)
            if self._playback.unavailable_frames != previous_unavailable:
                decision = self._playback.last_decision
                self._record("FRAME_NOT_READY", model_step, frame_index=decision.frame_index, pts_us=decision.pts_us,
                             due_step=decision.due_step, cycle=decision.cycle,
                             pixels_sha256=self.asset.frames[decision.frame_index].pixels_sha256)
            self._consecutive_missed += skipped + (self._playback.unavailable_frames - previous_unavailable)
            if self._consecutive_missed >= 3:
                self.state = "FAULT"
                if item is not None:
                    self._record("FRAME_NOT_SENT_FAULT", model_step, frame_index=item.frame.frame_index,
                                 due_step=item.decision.due_step, pts_us=item.decision.pts_us,
                                 cycle=item.decision.cycle, pixels_sha256=item.frame.pixels_sha256)
                self._record("CONSECUTIVE_FRAMES_MISSED", model_step, count=self._consecutive_missed)
                return None
            if item is not None:
                metadata = frame_metadata(self.asset, self.policy, frame_index=item.frame.frame_index,
                                          pts_us=item.frame.pts_us, pixels_sha256=item.frame.pixels_sha256,
                                          model_step=item.decision.due_step,
                                          annotations=self._annotations_by_frame.get(item.frame.frame_index, []),
                                          annotation_source=self.annotation_source, cycle=item.decision.cycle,
                                          stream_pts_us=item.decision.pts_us, annotation_geometry=self.annotation_geometry)
                if self.clock_provenance is not None:
                    metadata.update(model_time_source=self.clock_provenance, synchronization_qualified=False)
                if self.max_late_steps:
                    metadata.update(observed_model_step=model_step,
                                    observed_lateness_steps=model_step - item.decision.due_step)
                observed_state = None
                if isinstance(model_observation, RemoteModelObservation):
                    metadata["ssh_model_observation"] = {
                        "source": "SSH_CCORE_STATUS_UNQUALIFIED", "model_step": model_observation.model_step,
                        "planned_model_step": item.decision.due_step,
                        "model_revision": model_observation.model_revision,
                        "receipt_sha256": model_observation.receipt_sha256,
                        "state": model_observation.model_state, "synchronization_qualified": False}
                elif isinstance(model_observation, ModelObservation):
                    observed_state = {
                        "source": "LOCAL_CCORE_STATE132", "model_step": model_observation.model_step,
                        "model_revision": model_observation.model_revision,
                        "model_contract_sha256": model_observation.model_contract_sha256,
                        "receipt_sha256": hashlib.sha256(model_observation.receipt).hexdigest(),
                        "synchronization_qualified": False, "snapshot": model_observation.model_state}
                elif isinstance(model_observation, SyncObservation) and model_observation.frame.flight_state is not None:
                    frame = model_observation.frame
                    values = frame.flight_state
                    observed_state = {
                        "source": "RS422_DRAFT_CCORE_V2", "model_step": frame.model_step, "epoch": frame.epoch,
                        "frame_sha256": hashlib.sha256(encode_frame(frame)).hexdigest(),
                        "synchronization_qualified": False,
                        "snapshot": {"model_step": frame.model_step,
                                     "position": dict(zip(("north_m", "east_m", "down_m"), values[:3])),
                                     **dict(zip(("vn_mps", "ve_mps", "vd_mps"), values[3:6])),
                                     "orientation": dict(zip(("q_w", "q_x", "q_y", "q_z"), values[6:10])),
                                     **dict(zip(("p_radps", "q_radps", "r_radps"), values[10:13]))}}
                if observed_state is not None:
                    if model_step == item.decision.due_step:
                        metadata["flight_state"] = observed_state
                    else:
                        observed_state["planned_model_step"] = item.decision.due_step
                        observed_state["lateness_steps"] = model_step - item.decision.due_step
                        metadata["observed_flight_state"] = observed_state
                        self._record("FLIGHT_STATE_STEP_MISMATCH", model_step, due_step=item.decision.due_step)
                sei, sei_sha256 = encode_metadata(metadata)
                ssrc = struct.unpack_from("!I", item.packets[0], 8)[0]
                sei_packets = [bytearray(packet) for packet in H264RtpPacketizer(ssrc=ssrc).packetize(
                    sei, model_step=item.decision.due_step)]
                sei_packets[-1][1] &= 0x7f
                position = item.first_vcl_packet
                packets = item.packets[:position] + tuple(sei_packets) + item.packets[position:]
                first_sequence = self._rtp_sequence
                for packet in packets:
                    struct.pack_into("!HI", packet, 2, self._rtp_sequence, (item.decision.due_step * 90) & 0xffffffff)
                    self._rtp_sequence = (self._rtp_sequence + 1) & 0xffff
                send_started_ns = time.monotonic_ns()
                try:
                    if self.backup is not None:
                        switch = self._sender.prepare_send()
                        if switch is not None:
                            self._record("NETWORK_LINK_SWITCHED", model_step, **switch)
                    sent = self._sender.send(packets)
                    send_finished_ns = time.monotonic_ns()
                except RtpSendError as exc:
                    if exc.packets_sent:
                        self._record("NETWORK_UDP_PARTIAL_SEND" if self.network_source else "LOCAL_UDP_PARTIAL_SEND", model_step, frame_index=item.frame.frame_index,
                                     due_step=item.decision.due_step, pts_us=item.decision.pts_us,
                                     cycle=item.decision.cycle, pixels_sha256=item.frame.pixels_sha256,
                                     sei_json_sha256=sei_sha256,
                                     first_sequence=first_sequence,
                                     last_sequence=(first_sequence + exc.packets_sent - 1) & 0xffff,
                                     network_channel=None if self.backup is None else self._sender.active,
                                     packets_sent=exc.packets_sent, packets_total=len(packets),
                                     bytes_sent=exc.bytes_sent, errno=exc.errno)
                    raise
                self._consecutive_missed = 0
                self._record("NETWORK_UDP_SENT" if self.network_source else "LOCAL_UDP_SENT", model_step, frame_index=item.frame.frame_index,
                             due_step=item.decision.due_step,
                             resource_sha256=item.frame.resource_sha256, pixels_sha256=item.frame.pixels_sha256,
                             pts_us=item.decision.pts_us, cycle=item.decision.cycle,
                             sei_schema=metadata["schema"], sei_json_sha256=sei_sha256,
                             advance_started_ns=advance_started_ns, send_started_ns=send_started_ns,
                             send_finished_ns=send_finished_ns, rtp_datagrams_sha256=rtp_packets_sha256(packets),
                             first_sequence=first_sequence, last_sequence=(self._rtp_sequence - 1) & 0xffff,
                             network_channel=None if self.backup is None else self._sender.active,
                             rtp_ssrc=struct.unpack_from("!I", packets[0], 8)[0],
                             packets=len(packets), bytes_sent=sent)
                item = replace(item, packets=packets)
            if self._playback.scheduler.state == "STOPPED":
                self.state = "COMPLETED"
                self._record("COMPLETED", model_step)
            return item
        except Exception as exc:
            self.state = "FAULT"
            self._record("FAILED", model_step, detail=str(exc))
            raise

    def pause(self, model_step=None):
        if self.state != "RUNNING":
            raise ValueError("当前状态不能暂停")
        self._playback.pause(model_step)
        if model_step is not None:
            self._last_step = model_step
        self.state = "PAUSED"
        self._record("PAUSED", self._last_step)

    @property
    def next_due_step(self):
        """提供计划步号，实际模型时间仍由调用方提供。"""
        return self._playback.scheduler.next_due_step

    def resume(self, model_step):
        if self.state != "PAUSED":
            raise ValueError("当前状态不能恢复")
        try:
            self._playback.resume(model_step)
        except ValueError:
            self.invalidate_clock("CLOCK_REGRESSION_OR_ADVANCE", model_step)
            raise
        self.state = "RUNNING"
        self._record("RESUMED", model_step)

    def model_reset(self):
        """调用方确认模型复位后作废旧运行和待发帧；不负责检测真实复位信号。"""
        self.invalidate_clock("MODEL_RESET", self._last_step)

    def invalidate_clock(self, reason, observed_step):
        """记录时钟不连续并作废软件运行；不自动重新同步。"""
        if self.state not in ("PREPARING", "ARMED", "RUNNING", "PAUSED"):
            raise ValueError("当前状态不能处理时钟失效")
        if reason not in ("MODEL_RESET", "CLOCK_REGRESSION", "CLOCK_REGRESSION_OR_ADVANCE",
                          "CLOCK_MOVED_WHILE_PAUSED", "CLOCK_UNSYNC"):
            raise ValueError("未知的时钟失效原因")
        self.state = "FAULT"
        self._record(reason, observed_step, previous_step=self._last_step)
        self._stack.close()

    def close(self):
        self._stack.close()
        if self.state in ("PREPARING", "ARMED", "RUNNING", "PAUSED"):
            self.state = "STOPPED"
            self._record("STOPPED", self._last_step)

    def export_report(self, path, *, model_time_source="CALLER_SUPPLIED"):
        """独占创建软件试验记录，不覆盖已有报告或声称实体设备消费。"""
        if self.state not in ("COMPLETED", "STOPPED", "FAULT"):
            raise ValueError("试验结束或失败后才能导出记录")
        summary = {
            "triggered": any(event["kind"] == "TRIGGERED" for event in self.events),
            "frames_sent": sum(event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT") for event in self.events),
            "frames_late_dropped": sum(event["count"] for event in self.events if event["kind"] == "LATE_FRAMES_DROPPED"),
            "frames_not_ready": sum(event["kind"] == "FRAME_NOT_READY" for event in self.events),
            "frames_suppressed_at_fault": sum(event["kind"] == "FRAME_NOT_SENT_FAULT" for event in self.events),
        }
        if self.state == "FAULT":
            summary["outcome"] = "FAULT"
        elif not summary["triggered"]:
            summary["outcome"] = "NOT_TRIGGERED"
        elif self.state == "STOPPED":
            summary["outcome"] = "STOPPED"
        elif summary["frames_late_dropped"] or summary["frames_not_ready"]:
            summary["outcome"] = "FINISHED_WITH_MISSES"
        else:
            summary["outcome"] = "FINISHED_NO_RECORDED_MISSES"
        report = {
            "format": "HIL_VIDEO_SOFTWARE_RUN_V1",
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "state": self.state,
            "policy": self.policy,
            "resource_sha256": self.asset.sha256,
            "source_frame_count": len(self.asset.frames),
            "malware_scan": self.asset.malware_scan,
            "malware_scan_details": self.asset.malware_scan_details,
            "source_30fps_step_check": assess_30fps_steps(self.asset),
            "annotations_at_run_creation": self.annotations,
            "annotation_source": self.annotation_source,
            "annotation_geometry": self.annotation_geometry,
            "destination": {"host": self.destination[0], "port": self.destination[1]},
            "output_interface": self.output_interface,
            "network_source": self.network_source,
            "backup": self.backup,
            "model_time_source": model_time_source,
            "max_late_steps": self.max_late_steps,
            "transmission_scope": "NETWORK_UDP_UNQUALIFIED" if self.network_source else "LOCAL_UDP_ONLY",
            "hardware_sync": "NOT_VERIFIED",
            "target_consumption": "NOT_VERIFIED",
            "summary": summary,
            "events": self.events,
        }
        with Path(path).open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
        return report

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
