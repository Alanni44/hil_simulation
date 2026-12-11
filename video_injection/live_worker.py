"""实时源的非实时工作线程：有界时钟队列和单帧最新值缓存。"""

from collections import deque
import threading

from .live_source import LiveFrame


class _LiveTriggerControl:
    """将外部触发适配到实时源门控；步号参数在此为仿真纳秒。"""

    def __init__(self, worker, kind, value):
        self.worker = worker
        self.policy = {"trigger_kind": kind, "trigger_value": value}

    @property
    def state(self):
        return "ARMED" if not self.worker._triggered and self.worker.run.state == "RUNNING" else self.worker.run.state

    def advance(self, sim_time_ns, *, manual_trigger=False, event=None, model_observation=None):
        with self.worker._condition:
            current = self.worker._last_clock
            if (current is None or current[1:] != (sim_time_ns, "RUNNING") or self.worker._clocks
                    or self.worker._stop or self.worker._abort):
                raise ValueError("实时源状态已变化，不能按旧时钟触发")
            self.worker._triggered = True
        self.worker.run._record("LIVE_TRIGGERED", model_sim_time_ns=sim_time_ns,
                                trigger_kind=self.policy["trigger_kind"], trigger_value=event)

    def _record(self, kind, sim_time_ns, **fields):
        self.worker.run._record(kind, model_sim_time_ns=sim_time_ns, **fields)


class LiveVideoWorker:
    """run 只由工作线程访问；调用方可在编码期间提交时钟和状态。"""

    def __init__(self, run, convert, *, trigger_server=None, trigger_kind=None, trigger_value=None):
        self.run, self.convert = run, convert
        if trigger_server is not None and (trigger_kind not in ("MANUAL", "EVENT") or
                                           (trigger_kind == "EVENT" and (type(trigger_value) is not str or not trigger_value.strip()))
                                           or (trigger_kind == "MANUAL" and trigger_value is not None)):
            raise ValueError("实时源触发策略无效")
        self._condition = threading.Condition()
        self._clocks = deque()
        self._frame = None
        self._last_clock = None
        self._stop = False
        self._abort = None
        self.failure = None
        self._triggered = trigger_server is None
        self._trigger_server = trigger_server
        self._trigger_control = (_LiveTriggerControl(self, trigger_kind, trigger_value)
                                 if trigger_server is not None else None)
        self.replaced_frames = 0
        self.discarded_frames = 0
        self.gated_frames = 0
        self._thread = threading.Thread(target=self._work, name="video-live-worker")
        self._thread.start()

    def clock(self, epoch, sim_time_ns, state):
        with self._condition:
            if self._stop or self._abort or self.failure:
                return
            previous = self._last_clock
            if previous is not None:
                old_epoch, old_time, old_state = previous
                if epoch < old_epoch or (epoch == old_epoch and
                        (sim_time_ns < old_time or (old_state == "PAUSED" and sim_time_ns != old_time))):
                    self._abort = "模型代次变化或仿真时间不连续"
                    self._frame = None
                    self._condition.notify()
                    return
                if epoch > old_epoch:
                    self._clocks.clear()
                    if self._frame is not None:
                        self._frame = None
                        self.discarded_frames += 1
                    self._triggered = self._trigger_server is None
            item = (epoch, sim_time_ns, state)
            self._last_clock = item
            if self._clocks and self._clocks[-1][0] == epoch and self._clocks[-1][2] == state:
                self._clocks[-1] = item
            elif len(self._clocks) < 64:
                self._clocks.append(item)
            else:
                self._abort = "模型状态队列已满"
            if state != "RUNNING" and self._frame is not None:
                self._frame = None
                self.discarded_frames += 1
            self._condition.notify()

    def frame(self, epoch, frame_index, sim_time_ns, image, *, odometry=None, odometry_status="NOT_CONFIGURED"):
        with self._condition:
            if self._stop or self._abort or self.failure or self._last_clock is None or self._last_clock[2] != "RUNNING":
                return False
            if not self._triggered:
                self.gated_frames += 1
                return False
            if self._frame is not None:
                self.replaced_frames += 1
            self._frame = (epoch, frame_index, sim_time_ns, image, odometry, odometry_status)
            self._condition.notify()
            return True

    def invalidate_clock(self):
        """复位通知先于新时钟时，阻止旧缓存继续交付。"""
        with self._condition:
            self._clocks.clear()
            self._last_clock = None
            if self._frame is not None:
                self._frame = None
                self.discarded_frames += 1
            self._triggered = self._trigger_server is None
            self._condition.notify()

    def abort(self, reason):
        with self._condition:
            if not self._stop:
                self._abort = reason
                self._frame = None
                self._condition.notify()

    def request_stop(self):
        with self._condition:
            self._stop = True
            if self._frame is not None:
                self.discarded_frames += 1
                self._frame = None
            self._condition.notify()

    def _work(self):
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._abort or self._stop or self._clocks or self._frame)
                    if self._abort:
                        raise RuntimeError(self._abort)
                    if self._stop:
                        break
                    if self._clocks:
                        clock = self._clocks.popleft()
                        frame = None
                    else:
                        clock, frame = None, self._frame
                        self._frame = None
                if clock is not None:
                    self.run.observe_clock(epoch=clock[0], sim_time_ns=clock[1], state=clock[2])
                    if self.run.state == "STOPPED":
                        break
                    if self._trigger_server is not None:
                        with self._condition:
                            allow = (clock[2] == "RUNNING" and self._last_clock == clock and not self._clocks
                                     and not self._stop and not self._abort)
                        self._trigger_server.poll(self._trigger_control, clock[1], allow_trigger=allow)
                else:
                    epoch, frame_index, sim_time_ns, image, odometry, odometry_status = frame
                    pixels = self.convert(image)
                    with self._condition:
                        if (self._stop or self._abort or self._last_clock is None or self._last_clock[0] != epoch
                                or self._last_clock[2] != "RUNNING"
                                or any(item[2] != "RUNNING" for item in self._clocks)):
                            self.discarded_frames += 1
                            continue
                    self.run.offer(LiveFrame(epoch, frame_index, sim_time_ns, pixels, odometry, odometry_status))
        except Exception as exc:
            self.failure = str(exc)
            if self.run.state not in ("FAULT", "STOPPED"):
                self.run._fault("实时源工作线程失败：" + self.failure)
        finally:
            self.run.close()
            self.run._record("LIVE_WORKER_SUMMARY", replaced_frames=self.replaced_frames,
                             discarded_frames=self.discarded_frames, gated_frames=self.gated_frames)

    def close(self):
        self.request_stop()
        self._thread.join()

    @property
    def is_alive(self):
        return self._thread.is_alive()
