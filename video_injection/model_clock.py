"""从本机 C 实时核只读模型状态，不推算或认证跨机同步。"""

from dataclasses import dataclass
import argparse
import ipaddress
import json
import math
import secrets
import socket
import time


class ModelClockError(RuntimeError):
    """无法取得可核对的模型状态。"""


@dataclass(frozen=True)
class ModelObservation:
    model_step: int
    sim_time_s: float
    lifecycle: str
    model_revision: int
    request_started_ns: int
    response_received_ns: int
    receipt: bytes
    model_state: dict
    model_contract_sha256: str | None = None

    @property
    def round_trip_ns(self):
        return self.response_received_ns - self.request_started_ns

    @property
    def synchronization_qualified(self):
        return False


@dataclass(frozen=True)
class RemoteModelObservation:
    """经 SSH 收到的原始模型观察；不是跨机同步的飞参。"""
    model_step: int
    lifecycle: str
    model_revision: int
    receipt_sha256: str
    model_state: dict


class CcoreModelClock:
    """返回真实观察而非预测；clock_only 模式不提供飞行状态。"""

    def __init__(self, endpoint, *, timeout=0.2, clock_only=False):
        try:
            host, port = endpoint
            address = ipaddress.ip_address(host)
        except (TypeError, ValueError) as exc:
            raise ValueError("需要本机 C 核心 IPv4 地址和端口") from exc
        if (address.version != 4 or not address.is_loopback or type(port) is not int
                or not 1 <= port <= 65535 or type(timeout) not in (int, float) or not 0 < timeout <= 2):
            raise ValueError("只读状态接口仅支持本机 IPv4 和有效超时")
        self.endpoint = (str(address), port)
        self.timeout = timeout
        self.clock_only = clock_only
        self._last_step = None

    def read(self):
        last_torn_error = None
        for attempt in range(3):
            request_id = "video-clock-" + secrets.token_hex(8)
            request = json.dumps({"request_id": request_id,
                                  "cmd": "get_video_clock" if self.clock_only else "get_hil_status"}).encode("utf-8")
            started = time.monotonic_ns()
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                    peer.settimeout(self.timeout if attempt == 0 else min(self.timeout, 0.05))
                    peer.connect(self.endpoint)
                    peer.send(request)
                    raw = peer.recv(65536)
                received = time.monotonic_ns()
                reply = json.loads(raw.decode("utf-8"))
                fields = reply["fields"]
                step, sim_time = fields["sequence"], fields["sim_time_s"]
                lifecycle, revision = fields["lifecycle"], fields["model_revision"]
                contract_sha = fields.get("model_contract_sha256")
                state_step = fields["model_state"]["model_step"]
                if reply["request_id"] != request_id or reply["accepted"] is not True:
                    raise ModelClockError("C 核心拒绝时钟查询或回执请求 ID 不匹配")
                if type(step) is not int or step < 0 or type(state_step) is not int or state_step != step:
                    err = ModelClockError("模型步号不一致：sequence={!r}，model_state.model_step={!r}".format(step, state_step))
                    if attempt < 2 and type(step) is int and type(state_step) is int and abs(state_step - step) == 1:
                        last_torn_error = err
                        continue
                    raise err
                if (type(sim_time) not in (int, float) or not math.isfinite(sim_time)
                        or abs(sim_time - step * 0.001) > 0.000001):
                    err = ModelClockError("模型仿真时间与步号不一致：sequence={!r}，sim_time_s={!r}".format(step, sim_time))
                    if (attempt < 2 and type(sim_time) in (int, float) and math.isfinite(sim_time)
                            and abs(abs(sim_time - step * 0.001) - 0.001) <= 0.00001):
                        last_torn_error = err
                        continue
                    raise err
                if self.clock_only and fields.get("model_state_scope") != "CLOCK_STEP_ONLY":
                    raise ModelClockError("轻量时钟回执缺少 CLOCK_STEP_ONLY 标识")
                if lifecycle not in ("STOPPED", "CONFIGURED", "RUNNING", "PAUSED", "FAILED") or type(revision) is not int or revision < 0:
                    raise ModelClockError("模型生命周期或版本无效：lifecycle={!r}，model_revision={!r}".format(lifecycle, revision))
                if contract_sha is not None and (type(contract_sha) is not str or len(contract_sha) != 64
                                                  or any(char not in "0123456789abcdef" for char in contract_sha)):
                    raise ModelClockError("模型契约摘要无效")
                break
            except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
                if last_torn_error is not None:
                    raise last_torn_error
                raise ModelClockError("无法读取有效的 C 核心模型状态") from exc
        if self._last_step is not None and step < self._last_step:
            raise ModelClockError("模型步号回退，必须重新建立视频试验时间基准")
        self._last_step = step
        return ModelObservation(step, float(sim_time), lifecycle, revision, started, received, raw,
                                fields["model_state"], contract_sha)

    def configuration(self):
        """读取已应用的模型标识与版本；不认证同名契约内容。"""
        request_id = "video-config-" + secrets.token_hex(8)
        request = json.dumps({"request_id": request_id, "cmd": "get_configuration_snapshot"}).encode("utf-8")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.settimeout(self.timeout)
                peer.connect(self.endpoint)
                peer.send(request)
                raw = peer.recv(65536)
            reply = json.loads(raw.decode("utf-8"))
            fields = reply["fields"]
            model_id, revision = fields["configuration"]["model_id"], fields["model_revision"]
            if (reply["request_id"] != request_id or reply["accepted"] is not True
                    or type(model_id) is not str or not model_id.strip()
                    or type(revision) is not int or revision < 0):
                raise ValueError("模型配置响应无效")
        except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise ModelClockError("无法读取已应用的模型配置") from exc
        return model_id, revision


def main():
    parser = argparse.ArgumentParser(description="只读查询本机 C 核心模型时间")
    parser.add_argument("--port", type=int, default=9997)
    args = parser.parse_args()
    try:
        sample = CcoreModelClock(("127.0.0.1", args.port)).read()
    except (ValueError, ModelClockError) as exc:
        parser.exit(1, "模型时间读取失败：{}\n".format(exc))
    print(json.dumps({"model_step": sample.model_step, "sim_time_s": sample.sim_time_s,
                      "lifecycle": sample.lifecycle, "model_revision": sample.model_revision,
                      "request_started_ns": sample.request_started_ns,
                      "response_received_ns": sample.response_received_ns,
                      "round_trip_ns": sample.round_trip_ns,
                      "synchronization_qualified": sample.synchronization_qualified}, ensure_ascii=False))


if __name__ == "__main__":
    main()
