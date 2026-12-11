"""将本机 C 模型状态低频映射到 Gazebo Classic 摄像机载体。"""

import argparse
from contextlib import nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from .model_clock import CcoreModelClock, ModelClockError
from .model_state_profile import Motion13Profile


LAUNCHER = Path(__file__).resolve().parents[1] / "scripts/gazebo_video_scene.sh"


class GazeboPoseWriter:
    """保持一个 Gazebo 传输发布器；回执只表示发布调用返回。"""

    def __init__(self, entity):
        read_fd, write_fd = os.pipe()
        try:
            self.process = subprocess.Popen(["bash", str(LAUNCHER), "pose", entity, str(write_fd)],
                                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                            pass_fds=(write_fd,))
        except Exception:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        self.status_fd = read_fd
        try:
            self._expect(b"R", 8)
        except Exception:
            self.close()
            raise

    def _expect(self, expected, timeout):
        if not select.select([self.status_fd], [], [], timeout)[0] or os.read(self.status_fd, 1) != expected:
            raise RuntimeError("Gazebo 位姿发布器不可用或未响应")

    def publish(self, pose):
        self.process.stdin.write((" ".join(repr(value) for value in pose) + "\n").encode("ascii"))
        self.process.stdin.flush()
        self._expect(b"P", 5)

    def close(self):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=3)
        os.close(self.status_fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def multiply(a, b):
    w, x, y, z = a
    v, i, j, k = b
    return (w*v-x*i-y*j-z*k, w*i+x*v+y*k-z*j,
            w*j-x*k+y*v+z*i, w*k+x*j-y*i+z*v)


def gazebo_pose(values, origin):
    """将 NED/FRD 状态转换为 ENU/FLU；origin 为 NED 原点的 ENU 坐标。"""
    n, e, d, _, _, _, w, x, y, z, _, _, _ = values
    if not all(math.isfinite(v) for v in (n, e, d, w, x, y, z)):
        raise ValueError("模型位姿包含非有限数值")
    norm = math.sqrt(w*w + x*x + y*y + z*z)
    if abs(norm - 1.0) > 0.01:
        raise ValueError("模型姿态四元数不是单位四元数")
    q = tuple(v / norm for v in (w, x, y, z))
    root = math.sqrt(0.5)
    w, x, y, z = multiply(multiply((0, root, root, 0), q), (0, 1, 0, 0))
    roll = math.atan2(2*(w*x+y*z), 1-2*(x*x+y*y))
    pitch = math.asin(max(-1.0, min(1.0, 2*(w*y-z*x))))
    yaw = math.atan2(2*(w*z+x*y), 1-2*(y*y+z*z))
    return (origin[0]+e, origin[1]+n, origin[2]-d, roll, pitch, yaw)


def inspect_model(model_port, contract, *, require_contract_digest=False):
    """只读核验模型状态与位姿桥契约，不启动 Gazebo 或移动载体。"""
    profile = Motion13Profile.load(contract)
    clock = CcoreModelClock(("127.0.0.1", model_port))
    model_name, revision = clock.configuration()
    initial = clock.read()
    if model_name != profile.model_name or initial.model_revision != revision:
        raise ValueError("模型名称或配置版本与契约不一致")
    if require_contract_digest and initial.model_contract_sha256 is None:
        raise ValueError("模型未报告构建契约摘要，严格模式拒绝启动")
    if initial.model_contract_sha256 is not None and initial.model_contract_sha256 != profile.contract_sha256:
        raise ValueError("模型构建契约摘要不匹配")
    gazebo_pose(profile.project(initial.model_state), (0, 0, 0))
    return profile, clock, initial, model_name, revision


def run(model_port, contract, origin, interval, seconds, entity, *, require_contract_digest=False, report=None):
    profile, clock, initial, model_name, revision = inspect_model(
        model_port, contract, require_contract_digest=require_contract_digest)
    print("模型契约：{}，摘要校验：{}；非实时位姿联调".format(
        model_name, "匹配" if initial.model_contract_sha256 else "模型未提供摘要，未验证"), flush=True)
    check = subprocess.run(["bash", str(LAUNCHER), "model", "-m", entity, "-p"],
                               capture_output=True, text=True, timeout=5)
    try:
        current_pose = [float(value) for value in check.stdout.split()]
    except ValueError as exc:
        raise RuntimeError("无法读取 Gazebo 载体位姿：" + check.stderr.strip()) from exc
    if check.returncode or len(current_pose) != 6 or not all(math.isfinite(v) for v in current_pose):
        raise RuntimeError("Gazebo 未运行或未找到载体：" + check.stderr.strip())
    with (Path(report).open('x', encoding='utf-8') if report is not None else nullcontext()) as output, \
            GazeboPoseWriter(entity) as writer:
        def record(item):
            if output is not None:
                output.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + '\n')
                output.flush()
        record({'format': 'HIL_VIDEO_POSE_BRIDGE_V1', 'kind': 'START', 'model_name': model_name,
                'vehicle_kind': profile.vehicle_kind, 'model_revision': revision,
                'contract_sha256': profile.contract_sha256, 'reported_contract_sha256': initial.model_contract_sha256,
                'entity': entity, 'origin_enu_m': list(origin), 'interval_s': interval,
                'model_time_source': 'LOCAL_CCORE_STATUS_UNQUALIFIED', 'synchronization_qualified': False})
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            sample = clock.read()
            if sample.lifecycle not in ("RUNNING", "PAUSED") or sample.model_revision != revision:
                raise RuntimeError("模型未运行或配置版本发生变化")
            if sample.model_contract_sha256 != initial.model_contract_sha256:
                raise RuntimeError("模型构建契约摘要发生变化")
            pose = gazebo_pose(profile.project(sample.model_state), origin)
            writer.publish(pose)
            record({'format': 'HIL_VIDEO_POSE_BRIDGE_V1', 'kind': 'POSE_PUBLISHED',
                    'model_step': sample.model_step, 'model_sim_time_s': sample.sim_time_s,
                    'model_lifecycle': sample.lifecycle, 'request_started_monotonic_ns': sample.request_started_ns,
                    'response_received_monotonic_ns': sample.response_received_ns,
                    'model_receipt_sha256': hashlib.sha256(sample.receipt).hexdigest(),
                    'published_monotonic_ns': time.monotonic_ns(), 'pose_enu_xyz_rpy': list(pose),
                    'publication': 'CALL_RETURNED_NOT_APPLICATION_VERIFIED', 'synchronization_qualified': False})
            print("模型步 {} -> 已发布 ENU 位姿 {}".format(sample.model_step,
                  " ".join("{:.3f}".format(v) for v in pose)), flush=True)
            time.sleep(interval)
        record({'format': 'HIL_VIDEO_POSE_BRIDGE_V1', 'kind': 'TIME_LIMIT_REACHED'})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-port", type=int, required=True, help="本机 C 模型管理 UDP 端口")
    parser.add_argument("--contract", type=Path, required=True, help="运行模型对应的契约 JSON")
    parser.add_argument("--origin", type=float, nargs=3, required=True, metavar=("X", "Y", "Z"),
                        help="模型 NED 原点在 Gazebo ENU 世界坐标中的位置，单位米")
    parser.add_argument("--interval", type=float, default=0.2, help="状态读取间隔秒，最小 0.1")
    parser.add_argument("--seconds", type=float, default=10, help="运行时长秒，最多 3600")
    parser.add_argument("--entity", default="camera_carrier", help="Gazebo 模型名称")
    parser.add_argument("--require-contract-digest", action="store_true", help="拒绝未报告构建契约摘要的模型")
    parser.add_argument("--report", type=Path, help="可选：独占创建逐条 JSONL 位姿观察报告")
    args = parser.parse_args()
    if not all(math.isfinite(v) for v in args.origin) or not 0.1 <= args.interval <= 10 or not 0 < args.seconds <= 3600:
        parser.error("原点、间隔或时长无效")
    try:
        run(args.model_port, args.contract, args.origin, args.interval, args.seconds, args.entity,
            require_contract_digest=args.require_contract_digest, report=args.report)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError, ModelClockError) as exc:
        parser.exit(1, "Gazebo 位姿桥失败：{}\n".format(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
