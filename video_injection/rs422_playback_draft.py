"""将未认证的 RS422 草案观察接入视频播放联调。"""

import select
import time

from .rs422_draft import DualSyncMonitor, SyncFdReader, SyncObservation
from .software_run import SoftwareVideoRun


class DraftSyncPlayback:
    """草案同步联调，不提供实体同步资格。"""

    def __init__(self, run, *, expected_flight_state=None):
        if not isinstance(run, SoftwareVideoRun) or run.state != "ARMED":
            raise ValueError("需要已准备的本机软件运行")
        self.run = run
        self.expected_flight_state = expected_flight_state
        self._last = None

    def apply(self, observation, *, manual_trigger=False, event=None, wait_timeout=0, external_trigger=None):
        if not isinstance(observation, SyncObservation):
            raise ValueError("需要已解析的同步观察")
        if self.run.state not in ("ARMED", "RUNNING", "PAUSED"):
            raise ValueError("当前软件运行不可推进")
        frame = observation.frame
        if self.expected_flight_state is not None and (frame.flight_state is not None) != self.expected_flight_state:
            self.run.invalidate_clock("CLOCK_UNSYNC", frame.model_step)
            raise ValueError("同步帧版本与配置不一致")
        self.run._record("DRAFT_SYNC_OBSERVED", frame.model_step, epoch=frame.epoch,
                         model_state=frame.state, received_monotonic_ns=observation.received_monotonic_ns,
                         synchronization_qualified=False)
        if self._last is not None:
            if frame.epoch != self._last.epoch:
                self.run.invalidate_clock("MODEL_RESET", frame.model_step)
                return None
            if frame.model_step < self._last.model_step:
                self.run.invalidate_clock("CLOCK_REGRESSION", frame.model_step)
                return None
            if self._last.state == "PAUSED" and frame.model_step != self._last.model_step:
                self.run.invalidate_clock("CLOCK_MOVED_WHILE_PAUSED", frame.model_step)
                return None
        self._last = frame
        if frame.state == "PAUSED":
            if self.run.state == "RUNNING":
                self.run.pause(frame.model_step)
            if external_trigger is not None:
                external_trigger.poll(self.run, frame.model_step, allow_trigger=False)
            return None
        if self.run.state == "PAUSED":
            self.run.resume(frame.model_step)
        if external_trigger is not None:
            external_trigger.poll(self.run, frame.model_step, model_observation=observation)
        if self.run.state not in ("ARMED", "RUNNING"):
            return None
        return self.run.advance(frame.model_step, manual_trigger=manual_trigger, event=event,
                                wait_timeout=wait_timeout, model_observation=observation)

    def export_report(self, path):
        return self.run.export_report(path, model_time_source="RS422_DRAFT_UNQUALIFIED")

    def link_expired(self):
        """调用方确认观察超时后停止软件输出；不自行设定实体失锁门限。"""
        self.run.invalidate_clock("CLOCK_UNSYNC", None if self._last is None else self._last.model_step)


class DualDraftSyncPlayback:
    """双路草案演示，不能作为实体主备或同步资格判定。"""

    def __init__(self, run, *, max_age_ns, expected_flight_state=None):
        self.bridge = DraftSyncPlayback(run, expected_flight_state=expected_flight_state)
        self.monitor = DualSyncMonitor(max_age_ns=max_age_ns)
        self.active = None

    def observe(self, channel, observation, *, manual_trigger=False, event=None, wait_timeout=0, external_trigger=None):
        if (self.bridge.expected_flight_state is not None and
                (observation.frame.flight_state is not None) != self.bridge.expected_flight_state):
            self.bridge.run.invalidate_clock("CLOCK_UNSYNC", observation.frame.model_step)
            raise ValueError("同步帧版本与配置不一致")
        self.monitor.update(channel, observation)
        if self.active is None:
            self.active = channel
            self.bridge.run._record("DRAFT_LINK_SELECTED", observation.frame.model_step, channel=channel)
        if channel == self.active:
            return self.bridge.apply(observation, manual_trigger=manual_trigger, event=event, wait_timeout=wait_timeout,
                                     external_trigger=external_trigger)
        return self.poll(observation.received_monotonic_ns, manual_trigger=manual_trigger, event=event,
                         wait_timeout=wait_timeout, external_trigger=external_trigger)

    def poll(self, now_ns, *, manual_trigger=False, event=None, wait_timeout=0, external_trigger=None):
        """由调用方周期调用：活动路过期时尝试另一条，两路均过期则停止。"""
        if self.active is None or self.bridge.run.state not in ("ARMED", "RUNNING", "PAUSED"):
            return None
        links = self.monitor.snapshot(now_ns)["links"]
        if links[self.active]["status"] == "FRESH":
            return None
        standby = "secondary" if self.active == "primary" else "primary"
        if links[standby]["status"] != "FRESH":
            self.bridge.link_expired()
            return None
        observation = self.monitor.latest(standby)
        previous = self.active
        self.bridge.run._record("DRAFT_LINK_SWITCH_ATTEMPTED", observation.frame.model_step,
                                previous_channel=previous, candidate_channel=standby)
        result = self.bridge.apply(observation, manual_trigger=manual_trigger, event=event, wait_timeout=wait_timeout,
                                   external_trigger=external_trigger)
        if self.bridge.run.state != "FAULT":
            self.active = standby
            self.bridge.run._record("DRAFT_LINK_SWITCHED", observation.frame.model_step,
                                    previous_channel=previous, active_channel=standby)
        return result


class DualDraftFdPump:
    """以调用方传入的两个已配置描述符推进本机草案联调。"""

    def __init__(self, playback, *, primary_fd, secondary_fd):
        if primary_fd == secondary_fd:
            raise ValueError("两路草案同步必须使用不同的描述符")
        self.playback = playback
        self.readers = {"primary": SyncFdReader(primary_fd), "secondary": SyncFdReader(secondary_fd)}

    def step(self, timeout, *, manual_trigger=False, event=None, wait_timeout=0, external_trigger=None):
        """处理一次 I/O 和超时检查；调用方负责重复调用和描述符生命周期。"""
        if timeout < 0:
            raise ValueError("等待时间不能为负")
        run = self.playback.bridge.run
        if run.state not in ("ARMED", "RUNNING", "PAUSED"):
            raise ValueError("当前软件运行不可推进")
        active = self.playback.active
        if active is not None:
            latest = self.playback.monitor.latest(active)
            if latest is not None:
                remaining = (latest.received_monotonic_ns + self.playback.monitor.max_age_ns - time.monotonic_ns()) / 1e9
                timeout = min(timeout, max(0, remaining))
        ready = select.select([reader.fd for reader in self.readers.values()], [], [], timeout)[0]
        frames = []
        for channel, reader in list(self.readers.items()):
            if reader.fd not in ready:
                continue
            try:
                observations = reader.read(0)
            except (OSError, EOFError) as exc:
                del self.readers[channel]
                self.playback.monitor.forget(channel)
                run._record("DRAFT_LINK_IO_CLOSED", None, channel=channel, detail=str(exc))
                continue
            previous = self.playback.bridge._last
            if (run.state == "RUNNING" and previous is not None
                    and previous.state == "RUNNING" and len(observations) > 1
                    and all(item.frame.state == "RUNNING" and item.frame.epoch == previous.epoch
                            and (self.playback.bridge.expected_flight_state is None or
                                 (item.frame.flight_state is not None) == self.playback.bridge.expected_flight_state)
                            for item in observations)
                    and all(a <= b for a, b in zip([previous.model_step] +
                                                   [item.frame.model_step for item in observations[:-1]],
                                                   [item.frame.model_step for item in observations]))):
                run._record("DRAFT_BATCH_COALESCED", observations[-1].frame.model_step, channel=channel,
                            skipped_observations=len(observations) - 1,
                            first_observed_step=observations[0].frame.model_step,
                            last_observed_step=observations[-1].frame.model_step)
                observations = observations[-1:]
            for observation in observations:
                frame = self.playback.observe(channel, observation, manual_trigger=manual_trigger,
                                              event=event, wait_timeout=wait_timeout, external_trigger=external_trigger)
                if frame is not None:
                    frames.append(frame)
                if run.state not in ("ARMED", "RUNNING", "PAUSED"):
                    return frames
        if not self.readers and self.playback.active is None:
            self.playback.bridge.link_expired()
            return frames
        frame = self.playback.poll(time.monotonic_ns(), manual_trigger=manual_trigger,
                                   event=event, wait_timeout=wait_timeout, external_trigger=external_trigger)
        if frame is not None:
            frames.append(frame)
        return frames
