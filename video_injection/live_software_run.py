"""实时源视频联调执行器；不得用于实体同步或模型实时线程。"""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import secrets
import struct
import time

from .continuous_encoder import ContinuousH264Encoder
from .decode import DecodedFrame
from .live_source import LiveFrameSelector
from .rtp import H264RtpPacketizer, RedundantRtpUdpSender, RtpSendError, RtpUdpSender, output_addresses
from .rtp_probe import reassemble_h264, rtp_packets_sha256
from .sei import encode_metadata, insert_metadata


@dataclass(frozen=True)
class LiveSentFrame:
    decision: object
    pixels_sha256: str
    sei_json_sha256: str
    rtp_timestamp: int
    packets: tuple


class SoftwareLiveVideoRun:
    """单调用方同步编码与发送；默认回环，不能在模型实时线程调用。"""

    def __init__(self, destination, *, source_id, run_id, fps=30, network_source=None, output_interface=None,
                 backup_destination=None, backup_source=None, backup_interface=None, clock_source=None,
                 diagnostic_frame_gaps=False, selection_policy="STRICT_SLOT", width=1280, height=720):
        if type(source_id) is not str or not source_id.strip() or type(run_id) is not str or not run_id.strip():
            raise ValueError("实时源 ID 和试验 ID 不能为空")
        destination, bind_host = output_addresses(destination, network_source, output_interface)
        backup_options = (backup_destination, backup_source, backup_interface)
        if any(value is not None for value in backup_options):
            if any(value is None for value in backup_options) or network_source is None:
                raise ValueError("主备联调须完整指定两路目标、源地址和网卡")
            backup_destination, backup_source = output_addresses(backup_destination, backup_source, backup_interface)
        self.source_id, self.run_id = source_id, run_id
        if clock_source not in (None, "GAZEBO_SIM_TIME_NOT_MODEL"):
            raise ValueError("不支持的实时源时钟标识")
        if type(diagnostic_frame_gaps) is not bool or (diagnostic_frame_gaps and clock_source != "GAZEBO_SIM_TIME_NOT_MODEL"):
            raise ValueError("跳帧诊断仅用于 Gazebo 仿真时间")
        self.clock_source = clock_source
        self.diagnostic_frame_gaps = diagnostic_frame_gaps
        self.source_descriptor_sha256 = hashlib.sha256(("LIVE_SOURCE:" + source_id).encode("utf-8")).hexdigest()
        self.destination = destination
        self.network_source = network_source
        self.output_interface = output_interface
        self.backup = None if backup_destination is None else {"destination": backup_destination,
                                                               "source": backup_source, "interface": backup_interface}
        self.selector = LiveFrameSelector(fps=fps, phase_tolerance_ns=(500_000_000 // fps
                                           if diagnostic_frame_gaps else 1_000_000), selection_policy=selection_policy,
                                          width=width, height=height)
        self.width, self.height = width, height
        self.events = []
        self._sequence = 0
        self._encoder_sequence = 0
        self._ssrc = secrets.randbits(32)
        self._stack = ExitStack()
        # 在打开编码器和网络前拒绝超大固定元数据。
        encode_metadata(self._metadata(frame_index=0xffffffffffffffff, epoch=0xffffffffffffffff,
                                       frame_time_ns=0xffffffffffffffff, model_time_ns=0xffffffffffffffff,
                                       nominal_ns=0xffffffffffffffff, pixels_sha256="0" * 64))
        try:
            self._encoder = self._stack.enter_context(ContinuousH264Encoder(intra_only=True, width=width, height=height))
            if self.backup is None:
                self._sender = self._stack.enter_context(RtpUdpSender(self.destination, bind=(bind_host, 0),
                                                                    interface=output_interface))
            else:
                self._sender = self._stack.enter_context(RedundantRtpUdpSender(
                    (destination, bind_host, output_interface), (backup_destination, backup_source, backup_interface)))
        except Exception:
            self._stack.close()
            raise

    @property
    def state(self):
        return self.selector.state

    def _record(self, kind, **fields):
        self.events.append({"kind": kind, "local_monotonic_ns": time.monotonic_ns(), **fields})

    def _metadata(self, *, frame_index, epoch, frame_time_ns, model_time_ns, nominal_ns, pixels_sha256,
                  odometry=None, odometry_status="NOT_CONFIGURED", model_observation=None, annotations=None,
                  camera_geometry=None, gazebo_sampled_state=None):
        metadata = {"schema": "HIL_VIDEO_LIVE_SEI_V1", "run_id": self.run_id, "source_id": self.source_id,
                "source_descriptor_sha256": self.source_descriptor_sha256, "source_kind": "LIVE",
                "target_fps": self.selector.fps,
                "resource_sha256": None, "frame_index": frame_index, "epoch": epoch,
                "frame_sim_time_ns": frame_time_ns, "model_sim_time_ns": model_time_ns,
                "nominal_sim_time_ns": nominal_ns, "pixels_sha256": pixels_sha256,
                "annotation_status": "NOT_SUPPLIED", "annotations": [],
                "odometry_status": odometry_status, "odometry": odometry}
        if self.clock_source is not None:
            metadata["clock_source"] = self.clock_source
            metadata["diagnostic_frame_gaps"] = self.diagnostic_frame_gaps
        if (self.width, self.height) != (1280, 720):
            metadata["output_width"], metadata["output_height"] = self.width, self.height
        if self.selector.selection_policy != "STRICT_SLOT":
            metadata["selection_policy"] = self.selector.selection_policy
        if model_observation is not None:
            metadata["model_observation"] = model_observation
        if camera_geometry is not None:
            metadata["camera_geometry"] = camera_geometry
        if gazebo_sampled_state is not None:
            metadata["gazebo_sampled_state"] = gazebo_sampled_state
        if annotations is not None:
            metadata["annotation_status"] = "PROVIDER_SUPPLIED_NOT_VERIFIED"
            metadata["annotations"] = annotations["items"]
            metadata["annotation_source"] = annotations["source"]
            metadata["annotation_frame_rgb_sha256"] = annotations["rgb_sha256"]
            metadata["annotation_coordinate_space"] = "RAW_IMAGE_PIXELS_1280X720"
        return metadata

    def _fault(self, reason):
        self.selector.state = "FAULT"
        self._record("FAULT", reason=reason)
        self._stack.close()

    def observe_clock(self, *, epoch, sim_time_ns, state):
        previous = self.state
        previous_epoch = self.selector.epoch
        try:
            self.selector.observe_clock(epoch=epoch, sim_time_ns=sim_time_ns, state=state)
        except ValueError as exc:
            if previous not in ("FAULT", "STOPPED"):
                self._fault(str(exc))
            raise
        if previous_epoch is not None and epoch != previous_epoch:
            self._record("CLOCK_EPOCH_RESET", previous_epoch=previous_epoch, epoch=epoch,
                         sim_time_ns=sim_time_ns, synchronization_qualified=False)
        if self.state != previous:
            self._record("CLOCK_STATE", epoch=epoch, sim_time_ns=sim_time_ns, state=state,
                         synchronization_qualified=False)
        if self.state == "STOPPED":
            self._stack.close()

    def offer(self, frame):
        """同步处理一帧；本机编码可能阻塞，调用方负责在非实时线程执行。"""
        try:
            decision = self.selector.offer(frame)
            if decision is None:
                self._record("FRAME_DROPPED", frame_index=frame.frame_index, frame_sim_time_ns=frame.sim_time_ns,
                             reason=self.selector.last_drop_reason)
                return None
            if frame.annotations is not None and (self.width, self.height) != (1280, 720):
                raise ValueError("非默认尺寸尚不支持实时标注")
            if decision.skipped_slots >= 3 and not self.diagnostic_frame_gaps:
                raise RuntimeError("连续三个及以上时隙缺帧")
            pixels_sha256 = hashlib.sha256(frame.pixels).hexdigest()
            decoded = DecodedFrame(self.source_descriptor_sha256, frame.frame_index, frame.sim_time_ns // 1000,
                                   self.width, self.height, "yuv420p", pixels_sha256, frame.pixels)
            # 编码器临时 RTP 时间戳只需会话内递增；源帧号可在新代次重新开始。
            encoded_packets = self._encoder.encode(decoded, model_step=self._encoder_sequence)
            self._encoder_sequence += 1
            metadata = self._metadata(frame_index=frame.frame_index, epoch=frame.epoch,
                                      frame_time_ns=frame.sim_time_ns, model_time_ns=decision.observed_model_time_ns,
                                      nominal_ns=decision.nominal_sim_time_ns, pixels_sha256=pixels_sha256,
                                      odometry=frame.odometry, odometry_status=frame.odometry_status,
                                      model_observation=frame.model_observation, annotations=frame.annotations,
                                      camera_geometry=frame.camera_geometry, gazebo_sampled_state=frame.gazebo_sampled_state)
            access_unit, sei_sha256 = insert_metadata(reassemble_h264(encoded_packets), metadata)
            packetizer = H264RtpPacketizer(ssrc=self._ssrc, sequence=self._sequence)
            packets = [bytearray(packet) for packet in packetizer.packetize(access_unit, model_step=0)]
            rtp_timestamp = ((frame.sim_time_ns * 90_000 + 500_000_000) // 1_000_000_000) & 0xffffffff
            for packet in packets:
                struct.pack_into("!I", packet, 4, rtp_timestamp)
            self._sequence = packetizer.sequence
            send_started_ns = time.monotonic_ns()
            try:
                if self.backup is not None:
                    switch = self._sender.prepare_send()
                    if switch is not None:
                        self._record("NETWORK_LINK_SWITCHED", frame_index=frame.frame_index,
                                     frame_sim_time_ns=frame.sim_time_ns, **switch)
                sent_bytes = self._sender.send(packets)
            except RtpSendError as exc:
                if exc.packets_sent:
                    self._record("NETWORK_UDP_PARTIAL_SEND" if self.network_source else "LOCAL_UDP_PARTIAL_SEND", frame_index=frame.frame_index,
                                 frame_sim_time_ns=frame.sim_time_ns, packets_sent=exc.packets_sent,
                                 packets_total=len(packets), bytes_sent=exc.bytes_sent,
                                 network_channel=None if self.backup is None else self._sender.active)
                raise
            self._record("NETWORK_UDP_SENT" if self.network_source else "LOCAL_UDP_SENT", frame_index=frame.frame_index, epoch=frame.epoch,
                         frame_sim_time_ns=frame.sim_time_ns, model_sim_time_ns=decision.observed_model_time_ns,
                         nominal_sim_time_ns=decision.nominal_sim_time_ns, skipped_slots=decision.skipped_slots,
                         pixels_sha256=pixels_sha256, sei_json_sha256=sei_sha256, rtp_timestamp=rtp_timestamp,
                         odometry_status=frame.odometry_status,
                         camera_geometry=frame.camera_geometry,
                         odometry_sim_time_ns=None if frame.odometry is None else frame.odometry["sim_time_ns"],
                         odometry_age_ns=None if frame.odometry is None else frame.odometry["age_ns"],
                         observed_model_step=None if frame.model_observation is None else frame.model_observation["model_step"],
                         model_receipt_sha256=None if frame.model_observation is None else frame.model_observation["receipt_sha256"],
                         rtp_ssrc=self._ssrc, first_sequence=struct.unpack_from("!H", packets[0], 2)[0],
                         last_sequence=struct.unpack_from("!H", packets[-1], 2)[0], packets=len(packets),
                         network_channel=None if self.backup is None else self._sender.active,
                         bytes_sent=sent_bytes, send_started_ns=send_started_ns,
                         rtp_datagrams_sha256=rtp_packets_sha256(packets))
            return LiveSentFrame(decision, pixels_sha256, sei_sha256, rtp_timestamp, tuple(packets))
        except (OSError, ValueError, RuntimeError) as exc:
            if self.state != "STOPPED" and (not self.events or self.events[-1]["kind"] != "FAULT"):
                self._fault(str(exc))
            raise

    def close(self):
        self._stack.close()
        if self.state in ("READY", "RUNNING", "PAUSED"):
            self.selector.state = "STOPPED"
            self._record("STOPPED")

    def export_report(self, path):
        if self.state not in ("STOPPED", "FAULT"):
            raise ValueError("试验结束或故障后才能导出报告")
        sent = [event for event in self.events if event["kind"] in ("NETWORK_UDP_SENT", "LOCAL_UDP_SENT")]
        elapsed_ns = sent[-1]["local_monotonic_ns"] - sent[0]["local_monotonic_ns"] if len(sent) > 1 else None
        # 首末发送完成时间之间的平均吞吐量；包含中间暂停，不代表目标端帧率。
        measured_fps = ((len(sent) - 1) * 1_000_000_000 / elapsed_ns
                        if elapsed_ns is not None and elapsed_ns > 0 else None)
        delivery_summary = {"sent_frames": len(sent), "sender_elapsed_ns": elapsed_ns,
                            "sender_observed_fps": measured_fps,
                            "skipped_nominal_slots": sum(event["skipped_slots"] for event in sent),
                            "source_selection_drops": sum(event["kind"] == "FRAME_DROPPED" for event in self.events),
                            "scope": "SENDER_DIAGNOSTIC_NOT_ACCEPTANCE"}
        report = {"format": "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1", "created_utc": datetime.now(timezone.utc).isoformat(),
                  "state": self.state, "source_id": self.source_id, "run_id": self.run_id,
                  "target_fps": self.selector.fps, "output_width": self.width, "output_height": self.height,
                  "source_descriptor_sha256": self.source_descriptor_sha256, "destination": {"host": self.destination[0],
                  "port": self.destination[1]}, "model_time_source": self.clock_source or "CALLER_SUPPLIED_UNQUALIFIED",
                  "transmission_scope": "NETWORK_UDP_UNQUALIFIED" if self.network_source else "LOCAL_UDP_ONLY",
                  "network_source": self.network_source, "output_interface": self.output_interface,
                  "backup": self.backup,
                  "diagnostic_frame_gaps": self.diagnostic_frame_gaps, "hardware_sync": "NOT_VERIFIED",
                  "target_consumption": "NOT_VERIFIED", "delivery_summary": delivery_summary, "events": self.events}
        with Path(path).open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write("\n")
        return report

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
