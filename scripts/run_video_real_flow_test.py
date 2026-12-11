#!/usr/bin/env python3
"""双机图像注入真实全流程端到端测试脚本（使用仓库现有正式组件）。

串联真实组件：
- 流程 A（文件视频真实流程）：
  真实 1 ms C 实时飞行核心 (quadrotor_hil_rt) -> 契约核验 + 真实 model_step 观察
  -> ssh_ccore_file_cli 驱动注入机推流真实航拍视频 -> 模型机 target_algorithm_cli
  解码/SEI 校验/NanoDet 实时检测画框 -> 常驻 TCP 结果通道回传模型侧并逐帧确认对账。
- 流程 B（虚拟相机真实流程）：
  真实 1 ms C 实时飞行核心按内置航线自稳飞行 -> gazebo_pose_cli 常驻位姿桥驱动 Gazebo
  虚拟相机 -> gazebo_ssh_cli 绑定真实模型契约经注入机编码打 SEI 回传 -> 模型机
  target_algorithm_cli 解码/SEI 校验/实时弹窗展示 -> 常驻 TCP 结果通道回传并逐帧对账。

说明：本脚本用于普通千兆网下的真实软件全流程端到端验证，不替代实体飞控、车载以太网及同步 RS422 硬件验收。
"""

import argparse
import collections
import json
import math
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, ccore_configuration, fixture
from video_injection.result_channel import acknowledge_result, receive_result

SSH_TARGET = "user@192.168.100.154"
SSH_SOCK = "/tmp/hil-image-ssh-1000"
REMOTE_DIR = "/home/user/hil-video-release-20261203-pacer-soak"
REMOTE_PY = "/home/user/hil-video-injection-20261126/runtime/python3.12/bin/python3"
REMOTE_DB = "/home/user/hil-video-injection-20261126/video.sqlite"
SRC_IP = "192.168.100.154"
DST_IP = "192.168.100.181"
IFACE = "eno1"
NANODET_DIR = Path("/home/user/桌面/视觉算法测试-1MoCZ3")
NANODET_PY = NANODET_DIR / ".venv/bin/python3"
CCORE_BIN = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
CCORE_CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"
CCORE_MISSION = ROOT / "missions/z_mission.json"


def _udp_cmd(port: int, cmd: str, params: dict) -> dict:
    payload = json.dumps({"request_id": f"realflow-{cmd}-{time.monotonic_ns()}", "cmd": cmd, "params": params}).encode("utf-8")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(2.0)
        s.sendto(payload, ("127.0.0.1", port))
        data, _ = s.recvfrom(65535)
    reply = json.loads(data.decode("utf-8"))
    if not reply.get("accepted"):
        raise RuntimeError(f"C 核心指令 {cmd} 被拒绝：{reply}")
    return reply


def _start_ccore_with_mission(core: LocalCcore) -> None:
    """启动真实 1 ms C 实时核心，并按正式流程加载 builtin_mission (z_mission.json) 起飞巡航。"""
    env = dict(os.environ, HIL_ALLOW_NONRT="1", HIL_UDP_CMD_PORT=str(core.command_port),
               HIL_UDP_STATUS_PORT=str(core.status_port), HIL_UDP_SENSOR_PORT=str(core.sensor_port),
               HIL_V3_TCP_PORT=str(core.v3_port))
    with (core.output / "ccore-runtime.log").open("xb") as log:
        core.process = subprocess.Popen((str(core.executable),), cwd=str(ROOT), env=env,
                                        stdout=log, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            _udp_cmd(core.command_port, "get_hil_status", {})
            break
        except (OSError, RuntimeError):
            time.sleep(0.02)
    else:
        raise RuntimeError("C 核心管理端口启动超时")

    contract = json.loads(core.model_contract.read_text(encoding="utf-8"))
    cfg = ccore_configuration("quadrotor_hil", contract, core.fixture_configuration)
    _udp_cmd(core.command_port, "configure", {
        "configuration": cfg,
        "resource_context": {"terrain_sha256": None, "obstacle_sha256": None, "ground_down": 0.0},
        "expected_boundary": {"lifecycle": "STOPPED", "model_step": 0, "model_revision": 0, "control_source": "none"},
    })
    mission = json.loads(CCORE_MISSION.read_text(encoding="utf-8"))
    _udp_cmd(core.command_port, "select_control_source", {"source": "demo_mission"})
    _udp_cmd(core.command_port, "load_mission", mission)
    _udp_cmd(core.command_port, "start", {})


class ModelResultReceiver:
    """模型侧结果接收服务端：接收每帧算法结果，落盘并返回 HIL_VIDEO_RESULT_ACK_V1。"""

    def __init__(self, output_jsonl: Path):
        self.output_jsonl = output_jsonl
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self.received_count = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def _serve(self):
        with self.output_jsonl.open("w", encoding="utf-8") as fh:
            while not self._stop.is_set():
                try:
                    conn, _ = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    try:
                        record = receive_result(conn)
                        acknowledge_result(conn, record)
                        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                        fh.flush()
                        self.received_count += 1
                    except Exception:
                        pass

    def stop(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=3)


def _ssh_run(remote_cmd: str, timeout: int = 20) -> str:
    cmd = ["ssh", "-S", SSH_SOCK, "-o", "BatchMode=yes", SSH_TARGET, remote_cmd]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"远端命令失败 ({res.returncode}): {res.stderr.strip()}")
    return res.stdout.strip()


def _create_remote_aerial_policy(run_id: str) -> str:
    script = (
        f"set -e; cd '{REMOTE_DIR}'; "
        f"ASSET=$({REMOTE_PY} -m video_injection.catalog_cli --db '{REMOTE_DB}' assets | "
        f"{REMOTE_PY} -c 'import json,sys; rows=json.load(sys.stdin); "
        f"aerial=[r for r in rows if \"aerial\" in r[\"path\"]]; print((aerial or rows)[-1][\"asset_id\"])'); "
        f"{REMOTE_PY} -m video_injection.catalog_cli --db '{REMOTE_DB}' policy \"$ASSET\" "
        f"--run '{run_id}' --model quadrotor_hil --scene REAL_FLOW_FILE "
        f"--trigger MANUAL --loop --operator real-flow-test | "
        f"{REMOTE_PY} -c 'import json,sys; print(json.load(sys.stdin)[\"policy_id\"])'"
    )
    return _ssh_run(script)


def _start_target_algorithm(run_id: str, processor: str, seconds: float, out_dir: Path, result_port: int, visual: bool):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "scripts"), str(NANODET_DIR), str(ROOT)))
    if visual:
        env.setdefault("DISPLAY", ":0")
    else:
        env.pop("DISPLAY", None)
    cmd = [
        str(NANODET_PY), "-u", "-m", "video_injection.target_algorithm_cli",
        "--bind", DST_IP, "--port", "0", "--run-id", run_id,
        "--processor", processor, "--seconds", str(seconds),
        "--queue-frames", "4", "--result-port", str(result_port),
        "--output", str(out_dir),
    ]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if not select.select([proc.stdout], [], [], 20)[0]:
        proc.terminate()
        raise RuntimeError("target_algorithm_cli 启动超时")
    line = proc.stdout.readline().strip()
    if not line:
        _, err = proc.communicate(timeout=5)
        raise RuntimeError(f"target_algorithm_cli 启动失败：{err}")
    info = json.loads(line)
    return proc, int(info["bind"][1])


def run_flow_a_file(core: LocalCcore, run_root: Path, seconds: float, visual: bool) -> dict:
    """真实流程 A：C 实时核心 + ssh_ccore_file_cli + 航拍视频注入 + NanoDet + 结果通道回传。"""
    tag = f"realflow-file-{time.strftime('%H%M%S')}"
    out_dir = run_root / "flow_a_file"
    remote_report = f"/tmp/{tag}.json"
    result_sink = ModelResultReceiver(run_root / "flow_a_model_results.jsonl")
    result_sink.start()
    algo_proc = None
    try:
        print(f"\n>>> [真实流程 A] 文件视频注入 + 1ms C 实时飞行核心 + NanoDet 识别 + 结果回传 ({seconds:.0f}s)...")
        policy_id = _create_remote_aerial_policy(tag)
        processor = "demo_nanodet_visualizer:detect_and_display" if visual else "hil_nanodet:detect"
        algo_proc, rtp_port = _start_target_algorithm(tag, processor, seconds + 6, out_dir, result_sink.port, visual)

        cmd = [
            sys.executable, "-m", "video_injection.ssh_ccore_file_cli",
            "--ssh-target", SSH_TARGET, "--control-socket", SSH_SOCK,
            "--remote-dir", REMOTE_DIR, "--remote-python", REMOTE_PY,
            "--remote-db", REMOTE_DB, "--policy", policy_id,
            "--remote-report", remote_report,
            "--model-port", str(core.command_port), "--model-contract", str(CCORE_CONTRACT),
            "--source", SRC_IP, "--destination", DST_IP, "--interface", IFACE,
            "--port", str(rtp_port), "--seconds", str(seconds),
            "--poll-ms", "1", "--max-late-steps", "1", "--manual", "--acknowledge-network",
        ]
        sender = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=seconds + 30)
        if sender.returncode != 0:
            raise RuntimeError(f"ssh_ccore_file_cli 失败：{sender.stderr.strip()}")
        _ssh_run(f"rm -f '{remote_report}'", timeout=10)

        algo_out, algo_err = algo_proc.communicate(timeout=20)
        algo_proc = None
    finally:
        if algo_proc is not None and algo_proc.poll() is None:
            algo_proc.terminate()
            algo_proc.communicate(timeout=5)
        result_sink.stop()

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    records = [json.loads(l) for l in (out_dir / "algorithm.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    steps = [r["metadata"]["model_step"] for r in records if isinstance((r.get("metadata") or {}).get("model_step"), int)]
    cls_counts = collections.Counter()
    for r in records:
        for d in (r.get("processor_result") or {}).get("detections") or []:
            cls_counts[d.get("class", "unknown")] += 1

    flow_summary = {
        "flow": "A_FILE_CCORE_NANODET_RESULT_CHANNEL",
        "run_id": tag,
        "target_status": summary.get("status"),
        "received_and_acknowledged": summary.get("received_and_acknowledged"),
        "processed": summary.get("processed"),
        "matched_sei": summary.get("matched_sei"),
        "receiver_dropped_frames": summary.get("receiver_dropped_frames"),
        "result_peer_acknowledged": summary.get("result_peer_acknowledged"),
        "model_receiver_saved_records": result_sink.received_count,
        "model_step_range": [min(steps), max(steps)] if steps else None,
        "total_detections": sum(cls_counts.values()),
        "top_classes": dict(cls_counts.most_common(5)),
        "output_dir": str(out_dir),
    }
    print(f"    完成：处理 {flow_summary['processed']} 帧 | SEI 匹配 {flow_summary['matched_sei']} 帧 | "
          f"结果通道确认 {flow_summary['result_peer_acknowledged']}/{flow_summary['processed']} | "
          f"C核心步号 {flow_summary['model_step_range']} | 检出目标 {flow_summary['total_detections']} 个")
    return flow_summary


def run_flow_b_gazebo(core: LocalCcore, run_root: Path, seconds: float, visual: bool) -> dict:
    """真实流程 B：C 实时核心自稳飞行 + 常驻位姿桥驱动 Gazebo + 跨机编码打 SEI 回传 + 结果通道回传。"""
    tag = f"realflow-gazebo-{time.strftime('%H%M%S')}"
    out_dir = run_root / "flow_b_gazebo"
    pose_report = run_root / "flow_b_pose_bridge.jsonl"
    remote_report = f"/tmp/{tag}.json"
    gz_port = 11368
    gz_env = dict(os.environ, GAZEBO_MASTER_URI=f"http://127.0.0.1:{gz_port}")

    result_sink = ModelResultReceiver(run_root / "flow_b_model_results.jsonl")
    result_sink.start()
    gz_proc = pose_proc = algo_proc = None
    try:
        print(f"\n>>> [真实流程 B] 1ms C 实时核心自稳飞行 + 常驻位姿桥 -> Gazebo 虚拟相机 -> 双机回传 ({seconds:.0f}s)...")
        gz_log = (run_root / "flow_b_gazebo.log").open("w", encoding="utf-8")
        gz_proc = subprocess.Popen(
            ["bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "server-fast"],
            cwd=str(ROOT), env=gz_env, stdout=gz_log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        topic = "/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image"
        for _ in range(50):
            chk = subprocess.run(["bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "topic", "-l"],
                                 cwd=str(ROOT), env=gz_env, capture_output=True, text=True)
            if topic in chk.stdout:
                break
            time.sleep(0.4)
        else:
            raise RuntimeError("隔离 Gazebo 场景启动超时")

        pose_log = (run_root / "flow_b_pose_bridge.log").open("w", encoding="utf-8")
        pose_proc = subprocess.Popen(
            [sys.executable, "-m", "video_injection.gazebo_pose_cli",
             "--model-port", str(core.command_port), "--contract", str(CCORE_CONTRACT),
             "--origin", "-166", "-166", "24", "--interval", "0.1",
             "--seconds", str(seconds + 6), "--entity", "camera_carrier",
             "--report", str(pose_report)],
            cwd=str(ROOT), env=gz_env, stdout=pose_log, stderr=subprocess.STDOUT,
        )
        time.sleep(0.8)

        processor = "demo_nanodet_visualizer:display_flight"
        algo_proc, rtp_port = _start_target_algorithm(tag, processor, seconds + 6, out_dir, result_sink.port, visual)

        cmd = [
            sys.executable, "-m", "video_injection.gazebo_ssh_cli",
            "--ssh-target", SSH_TARGET, "--control-socket", SSH_SOCK,
            "--remote-dir", REMOTE_DIR, "--remote-python", REMOTE_PY,
            "--source", SRC_IP, "--destination", DST_IP, "--interface", IFACE,
            "--remote-report", remote_report, "--port", str(rtp_port),
            "--model-port", str(core.command_port), "--model-contract", str(CCORE_CONTRACT),
            "--run-id", tag, "--seconds", str(seconds), "--fps", "15",
        ]
        subprocess.run(cmd, cwd=str(ROOT), env=gz_env, capture_output=True, text=True, timeout=seconds + 30)
        _ssh_run(f"rm -f '{remote_report}'", timeout=10)

        algo_proc.communicate(timeout=20)
        algo_proc = None
    finally:
        for p in (algo_proc, pose_proc):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        if gz_proc is not None and gz_proc.poll() is None:
            try:
                os.killpg(os.getpgid(gz_proc.pid), signal.SIGTERM)
            except OSError:
                gz_proc.terminate()
            try:
                gz_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(gz_proc.pid), signal.SIGKILL)
        result_sink.stop()

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    records = [json.loads(l) for l in (out_dir / "algorithm.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    steps = [r["metadata"]["model_step"] for r in records if isinstance((r.get("metadata") or {}).get("model_step"), int)]
    pose_lines = [json.loads(l) for l in pose_report.read_text(encoding="utf-8").splitlines() if l.strip()] if pose_report.is_file() else []
    poses = [x["pose_enu_xyz_rpy"][:3] for x in pose_lines if x.get("kind") == "POSE_PUBLISHED"]
    dist_m = math.dist(poses[0], poses[-1]) if len(poses) >= 2 else 0.0

    flow_summary = {
        "flow": "B_GAZEBO_CCORE_POSE_BRIDGE_RESULT_CHANNEL",
        "run_id": tag,
        "target_status": summary.get("status"),
        "received_and_acknowledged": summary.get("received_and_acknowledged"),
        "processed": summary.get("processed"),
        "matched_sei": summary.get("matched_sei"),
        "receiver_dropped_frames": summary.get("receiver_dropped_frames"),
        "result_peer_acknowledged": summary.get("result_peer_acknowledged"),
        "model_receiver_saved_records": result_sink.received_count,
        "pose_bridge_published": len(poses),
        "flight_displacement_m": round(dist_m, 2),
        "pose_start_enu": [round(v, 2) for v in poses[0]] if poses else None,
        "pose_end_enu": [round(v, 2) for v in poses[-1]] if poses else None,
        "model_step_range": [min(steps), max(steps)] if steps else None,
        "output_dir": str(out_dir),
    }
    print(f"    完成：处理 {flow_summary['processed']} 帧 | SEI 匹配 {flow_summary['matched_sei']} 帧 | "
          f"结果通道确认 {flow_summary['result_peer_acknowledged']}/{flow_summary['processed']} | "
          f"位姿桥发布 {flow_summary['pose_bridge_published']} 次 | C核心位移 {flow_summary['flight_displacement_m']} m")
    return flow_summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("file", "gazebo", "all"), default="all")
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--no-visual", action="store_true", help="关闭桌面实时窗口，仅生成对账报告")
    args = parser.parse_args()

    run_root = Path(f"/tmp/hil-real-flow-{time.strftime('%Y%m%d-%H%M%S')}")
    run_root.mkdir(parents=True, exist_ok=False)
    print(f">>> 启动真实 1 ms C 实时飞行核心 ({CCORE_BIN.name})，报告目录：{run_root}")

    core = LocalCcore(CCORE_BIN, CCORE_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), run_root)
    results = {"format": "HIL_VIDEO_REAL_FLOW_TEST_V1", "report_root": str(run_root), "flows": {}}
    try:
        _start_ccore_with_mission(core)
        if args.mode in ("file", "all"):
            results["flows"]["file"] = run_flow_a_file(core, run_root, args.seconds, visual=not args.no_visual)
        if args.mode in ("gazebo", "all"):
            results["flows"]["gazebo"] = run_flow_b_gazebo(core, run_root, args.seconds, visual=not args.no_visual)
    finally:
        core.close()

    summary_path = run_root / "real_flow_summary.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n>>> 全部真实全流程测试结束，汇总报告：{summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
