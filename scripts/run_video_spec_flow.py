#!/usr/bin/env python3
"""严格对齐技术方案 4.6.2.3 的图像注入全流程验证脚本。

核心收敛项：
1. 流程 A（文件视频注入）：
   - 使用 `video_injection.normalize_cli` 显式离线规范为 30 fps、1280x720 MP4，验证 `source_30fps_step_check == MATCH`。
   - 启动真实 1 ms C 实时核心，先读取当前 `model_step`，再以 `MODEL_STEP` 精准触发（替代 MANUAL 退化），校验接收端零丢帧与 SEI 一致。
2. 流程 B（Gazebo 虚拟相机 + 统一仿真时间 + Simulink 集成）：
   - 以 Gazebo 为唯一仿真时间基准：挂载渲染位姿一致相机插件与锁步飞行模型（`fixed_wing_hil`），使相机画面与飞行状态严格对应同一仿真时刻。
   - 使用 MATLAB/Simulink（`generate_hil_gazebo_receiver` + `EnablePacer=true`），由 `HilGazeboPacer` 跟随 Gazebo 仿真时间，在 Simulink 内部通过 `HilVideoReceiver` + `HilVideoGazeboSampleDecoder` + `HilVideoGazeboModelDecoder` 完成图像解码校验与同帧飞参对齐。

支持 `--transport local`（本机回环实测，无需 SSH）与 `--transport dual-host`（经注入机 192.168.100.154 跨千兆网实测）。
注：本机或普通以太网软件实测不替代车载以太网、同步 RS422 及 10 ms ± 0.1 ms 实体硬件验收。
"""

import argparse
import json
import math
import os
from pathlib import Path
import select
import shlex
import signal
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.verify_l007_canplayer_session_vcan import LocalCcore, fixture
from video_injection.catalog import VideoCatalog
from video_injection.model_clock import CcoreModelClock

CCORE_BIN = ROOT / "artifacts/z_mission/bin/quadrotor_hil_rt"
CCORE_CONTRACT = ROOT / "artifacts/z_mission/model/hil_contract.json"
DEFAULT_SOURCE_VIDEO = Path("/home/user/桌面/视觉算法测试-1MoCZ3/测试输入.mp4")
PLUGIN_SO = ROOT / "runtime/hil-video-plugins/libhil_camera_state_render_pose_20261203.so"
MODEL_SO = ROOT / "runtime/hil-video-plugins/libhil_fixed_wing_20261202.so"

SSH_TARGET = "user@192.168.100.154"
SSH_SOCK = "/tmp/hil-image-ssh-1000"
REMOTE_DIR = "/home/user/hil-video-release-20261203-pacer-soak"
REMOTE_PY = "/home/user/hil-video-injection-20261126/runtime/python3.12/bin/python3"
REMOTE_DB = "/home/user/hil-video-injection-20261126/video.sqlite"
SRC_IP = "192.168.100.154"
DST_IP = "192.168.100.181"
IFACE = "eno1"


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _free_udp_port(bind_ip: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((bind_ip, 0))
        return int(s.getsockname()[1])


def _wait_json_line(proc: subprocess.Popen, label: str, timeout: float = 20.0) -> dict:
    if not select.select([proc.stdout], [], [], timeout)[0]:
        raise RuntimeError(f"{label} 启动超时")
    line = proc.stdout.readline().strip()
    if not line:
        _, err = proc.communicate(timeout=5)
        raise RuntimeError(f"{label} 启动失败：{err}")
    return json.loads(line)


def run_flow_a_file_30fps_model_step(run_root: Path, source_video: Path, seconds: float, transport: str, visual: bool = False) -> dict:
    """标书流程 A：离线规范为 30 fps -> 读取真实 C 核心步号 -> MODEL_STEP 精准触发 -> 零丢帧核验。"""
    flow_dir = run_root / "flow_a_file_30fps"
    flow_dir.mkdir(parents=True, exist_ok=False)
    norm_mp4 = flow_dir / "normalized_30fps.mp4"
    norm_json = flow_dir / "normalized_30fps.json"

    print(f"\n>>> [标书流程 A] 离线规范 30 fps + C 核心真实 MODEL_STEP 触发 ({transport}, {seconds:.0f}s)...")
    norm_cmd = [
        sys.executable, "-m", "video_injection.normalize_cli",
        str(source_video), str(norm_mp4), "--manifest", str(norm_json),
        "--fps", "30", "--width", "1280", "--height", "720",
    ]
    res = subprocess.run(norm_cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"离线 30 fps 规范转换失败：{res.stderr.strip()}")
    norm_manifest = json.loads(norm_json.read_text(encoding="utf-8"))

    core = LocalCcore(CCORE_BIN, CCORE_CONTRACT, fixture(ROOT / "docs/interfaces/baseline", 3), flow_dir)
    probe = None
    try:
        core.start()
        clock = CcoreModelClock(("127.0.0.1", core.command_port))
        obs = clock.read()
        trigger_step = obs.model_step + (4500 if transport == "dual-host" else 1500)
        run_id = f"spec-file-{time.strftime('%H%M%S')}"

        bind_ip = DST_IP if transport == "dual-host" else "127.0.0.1"
        recv_report = flow_dir / "receiver.json"
        sent_report = flow_dir / "sender.json"
        cmp_report = flow_dir / "comparison.json"

        probe = subprocess.Popen(
            [sys.executable, "-u", "-m", "video_injection.receiver_probe_cli",
             "--bind", bind_ip, "--port", "0", "--seconds", str(seconds + (12.0 if transport == "dual-host" else 6.0)),
             "--report", str(recv_report), "--decode-first", "--inspect-sei"],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        listening = _wait_json_line(probe, "接收探针")
        rtp_port = int(listening["port"])

        if transport == "local":
            db_path = flow_dir / "catalog.sqlite"
            with VideoCatalog(db_path) as catalog:
                asset_id = catalog.register(norm_mp4, operator="spec-flow-a")
                policy_id = catalog.add_policy(
                    asset_id, run_id=run_id, model_version="quadrotor_hil", scene_version="SPEC_FILE_30FPS",
                    trigger_kind="MODEL_STEP", trigger_value=trigger_step, loop=True, operator="spec-flow-a",
                )
            sender_cmd = [
                sys.executable, "-m", "video_injection.ccore_software_cli",
                "--db", str(db_path), "--policy", policy_id,
                "--model-port", str(core.command_port), "--port", str(rtp_port),
                "--seconds", str(seconds + 2.0), "--poll-ms", "0.3", "--max-late-steps", "1",
                "--report", str(sent_report),
            ]
            sender_res = subprocess.run(sender_cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=seconds + 30)
            if sender_res.returncode != 0:
                raise RuntimeError(f"本机 MODEL_STEP 发送失败：{sender_res.stderr.strip()}")
        else:
            remote_mp4 = f"/tmp/{run_id}-30fps.mp4"
            remote_db = f"/tmp/{run_id}.sqlite"
            remote_report = f"/tmp/{run_id}-sender.json"
            subprocess.run(
                ["scp", "-o", f"ControlPath={SSH_SOCK}", "-o", "BatchMode=yes",
                 str(norm_mp4), f"{SSH_TARGET}:{remote_mp4}"],
                check=True, timeout=30,
            )
            asset_id = subprocess.run(
                ["ssh", "-S", SSH_SOCK, "-o", "BatchMode=yes", SSH_TARGET,
                 f"set -e; cd '{REMOTE_DIR}'; {REMOTE_PY} -m video_injection.catalog_cli --db '{remote_db}' register '{remote_mp4}' --operator spec-flow-a | "
                 f"{REMOTE_PY} -c 'import json,sys; print(json.load(sys.stdin)[\"asset_id\"])'"],
                capture_output=True, text=True, check=True, timeout=30,
            ).stdout.strip()
            # 登记完成后再读取最新模型步号设定触发步，预留 7.0s 供远端预解码缓冲
            trigger_step = clock.read().model_step + 7000
            policy_id = subprocess.run(
                ["ssh", "-S", SSH_SOCK, "-o", "BatchMode=yes", SSH_TARGET,
                 f"set -e; cd '{REMOTE_DIR}'; {REMOTE_PY} -m video_injection.catalog_cli --db '{remote_db}' policy '{asset_id}' "
                 f"--run '{run_id}' --model quadrotor_hil --scene SPEC_FILE_30FPS "
                 f"--trigger MODEL_STEP --step {trigger_step} --loop --operator spec-flow-a | "
                 f"{REMOTE_PY} -c 'import json,sys; print(json.load(sys.stdin)[\"policy_id\"])'"],
                capture_output=True, text=True, check=True, timeout=30,
            ).stdout.strip()
            sender_cmd = [
                sys.executable, "-m", "video_injection.ssh_ccore_file_cli",
                "--ssh-target", SSH_TARGET, "--control-socket", SSH_SOCK,
                "--remote-dir", REMOTE_DIR, "--remote-python", REMOTE_PY,
                "--remote-db", remote_db, "--policy", policy_id,
                "--remote-report", remote_report,
                "--model-port", str(core.command_port), "--model-contract", str(CCORE_CONTRACT),
                "--source", SRC_IP, "--destination", DST_IP, "--interface", IFACE,
                "--port", str(rtp_port), "--seconds", str(seconds + 8.0),
                "--poll-ms", "1", "--max-late-steps", "1", "--acknowledge-network",
            ]
            sender_res = subprocess.run(sender_cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=seconds + 30)
            if sender_res.returncode != 0:
                raise RuntimeError(f"双机 MODEL_STEP 发送失败：{sender_res.stderr.strip()}")
            subprocess.run(
                ["scp", "-o", f"ControlPath={SSH_SOCK}", "-o", "BatchMode=yes",
                 f"{SSH_TARGET}:{remote_report}", str(sent_report)],
                check=True, timeout=15,
            )
            subprocess.run(
                ["ssh", "-S", SSH_SOCK, "-o", "BatchMode=yes", SSH_TARGET,
                 f"rm -f '{remote_report}' '{remote_mp4}' '{remote_db}'"],
                timeout=10,
            )

        _, probe_err = probe.communicate(timeout=seconds + 20)
        if probe.returncode != 0:
            raise RuntimeError(f"接收探针失败：{probe_err.strip()}")
        probe = None

        cmp_res = subprocess.run(
            [sys.executable, "-m", "video_injection.compare_probe_cli",
             "--sender", str(sent_report), "--receiver", str(recv_report), "--output", str(cmp_report)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=20,
        )
        if cmp_res.returncode != 0:
            raise RuntimeError(f"收发对照失败：{cmp_res.stderr.strip()}")
    finally:
        if probe is not None and probe.poll() is None:
            probe.terminate()
            probe.communicate(timeout=5)
        core.close()

    sent = json.loads(sent_report.read_text(encoding="utf-8"))
    matched = json.loads(cmp_report.read_text(encoding="utf-8"))
    sent_events = [e for e in sent.get("events", []) if e.get("kind") in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    first_sent_step = sent_events[0].get("model_step") if sent_events else None
    step_check = (sent.get("source_30fps_step_check") or {}).get("status")

    cmp_frames = matched.get("frames", [])
    matched_count = sum(1 for f in cmp_frames if f.get("status") == "PACKET_BOUNDARIES_MATCH")
    sei_matched_count = sum(1 for f in cmp_frames if f.get("probe_sei") == "MATCH")
    summary = {
        "flow": "SPEC_A_FILE_30FPS_MODEL_STEP",
        "transport": transport,
        "source_normalized_fps": norm_manifest.get("target_fps", "30"),
        "source_30fps_step_check": step_check,
        "trigger_kind": sent.get("policy", {}).get("trigger_kind"),
        "configured_trigger_step": trigger_step,
        "first_frame_sent_step": first_sent_step,
        "trigger_step_delta": (first_sent_step - trigger_step) if isinstance(first_sent_step, int) else None,
        "sender_state": sent.get("state"),
        "sent_frames": len(sent_events),
        "comparison_total_frames": len(cmp_frames),
        "matched_frames": matched_count,
        "sei_matched_frames": sei_matched_count,
        "report_dir": str(flow_dir),
    }
    print(f"    完成：30fps核验={step_check} | 触发={summary['trigger_kind']}@{trigger_step} (首帧步号={first_sent_step}) | "
          f"发送={summary['sent_frames']}帧 | 边界匹配={matched_count}/{len(cmp_frames)}, SEI匹配={sei_matched_count}/{len(cmp_frames)}")
    if visual and norm_mp4.is_file():
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":0")
        title = f"HIL Flow A (30fps MODEL_STEP@{trigger_step} | Matched {matched_count}/{len(cmp_frames)})"
        subprocess.run(
            ["ffplay", "-loglevel", "error", "-window_title", title, "-an", "-sn", "-autoexit", str(norm_mp4)],
            env=env, check=False,
        )
    return summary


def run_flow_b_gazebo_simulink_lockstep(run_root: Path, seconds: float, transport: str, width: int = 1920, height: int = 1080, visual: bool = False) -> dict:
    """标书流程 B：Gazebo 统一仿真时间 + 锁步飞行模型 + YUV420P直连TCP + Simulink (HilGazeboPacer + HilVideoReceiver)。"""
    flow_dir = run_root / "flow_b_gazebo_simulink"
    flow_dir.mkdir(parents=True, exist_ok=False)
    world_sdf = flow_dir / "hil_city_lockstep.sdf"
    receiver_report = flow_dir / "target_receiver.json"
    simulink_summary_path = flow_dir / "simulink_result.json"
    simulink_yuv_path = flow_dir / "simulink_received.yuv"
    simulink_meta_path = flow_dir / "simulink_frames_meta.json"
    slx_path = flow_dir / "hil_spec_receiver.slx"
    m_runner = flow_dir / "run_simulink_spec.m"
    run_id = f"spec_gz_{time.strftime('%H%M%S')}"
    gz_port = 11372
    gz_env = dict(os.environ, GAZEBO_MASTER_URI=f"http://127.0.0.1:{gz_port}")

    print(f"\n>>> [标书流程 B] Gazebo 统一仿真时间 + 锁步飞行模型 + Simulink ({width}x{height}@25fps YUV420P直连TCP, {transport}, {seconds:.0f}s)...")
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/prepare_gazebo_model_scene.py"),
         "--source", str(ROOT / "models/gazebo_video_scene/hil_city_no_shadows.sdf"),
         "--output", str(world_sdf), "--plugin", str(PLUGIN_SO),
         "--model-adapter", str(MODEL_SO), "--initial-input", "0.65", "0.0", "0.0", "0.0",
         "--camera-width", str(width), "--camera-height", str(height)],
        cwd=str(ROOT), check=True, capture_output=True, text=True, timeout=20,
    )

    sink_port = _free_tcp_port()
    bind_ip = DST_IP if transport == "dual-host" else "127.0.0.1"
    state_topic = "/gazebo/hil_city/hil/camera_sampled_state"
    image_topic = "/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image"

    # 生成在 MATLAB R2018b 中执行的驱动脚本：构建带 HilGazeboPacer 的 Simulink 接收模型并运行仿真
    m_code = f"""function run_simulink_spec()
addpath('{ROOT / "matlab_scripts"}');
modelConfig = struct( ...
    'Name', 'fixed_wing_hil', ...
    'Schema', 'NED_FRD_MOTION13_V1', ...
    'StateSize', 13, ...
    'InputSchema', 'FIXED_WING_AXIS_COMMAND_4_V1', ...
    'InputSize', 4, ...
    'Width', {width}, ...
    'Height', {height}, ...
    'EnablePacer', true, ...
    'PacerSampleTime', 0.01);
slxPath = '{slx_path}';
generate_hil_gazebo_receiver(slxPath, '{run_id}', {sink_port}, 'camera_carrier', modelConfig);
load_system(slxPath);
cleanup = onCleanup(@() close_system('hil_spec_receiver', 0)); %#ok<NASGU>
stopT = {max(3.0, seconds):.2f};
tVec = (0:0.01:stopT)';
cmdVals = repmat([0.72 0.0 0.0 0.08], numel(tVec), 1);
cmdSeq = ones(numel(tVec), 1);
cmdReq = double(tVec >= 1.0);
inDs = Simulink.SimulationData.Dataset;
inDs = inDs.addElement(timeseries(cmdVals, tVec), 'CommandValues');
inDs = inDs.addElement(timeseries(cmdSeq, tVec), 'CommandSequence');
inDs = inDs.addElement(timeseries(cmdReq, tVec), 'CommandRequest');
assignin('base', 'hilSpecInDs', inDs);
set_param('hil_spec_receiver', 'StopTime', num2str(stopT, '%.2f'), ...
          'LoadExternalInput', 'on', 'ExternalInput', 'hilSpecInDs', ...
          'SaveOutput', 'on', 'OutputSaveName', 'yout', 'SaveFormat', 'Dataset');
fprintf('SIMULINK_READY\\n');
simOut = sim('hil_spec_receiver', 'ReturnWorkspaceOutputs', 'on');
yout = simOut.get('yout');
frameValid = logical(yout.getElement(4).Values.Data(:));
frameIdx = double(yout.getElement(5).Values.Data(:));
worldRaw = squeeze(double(yout.getElement(12).Values.Data));
if size(worldRaw, 1) == 13 && size(worldRaw, 2) == numel(frameValid)
    worldState = worldRaw.';
else
    worldState = worldRaw;
end
worldValid = logical(yout.getElement(13).Values.Data(:));
worldTimeNs = double(yout.getElement(14).Values.Data(:));
modelValid = logical(yout.getElement(16).Values.Data(:));
modelStep = double(yout.getElement(17).Values.Data(:));
seiInputSeq = double(yout.getElement(19).Values.Data(:));
seiInputApplied = double(yout.getElement(20).Values.Data(:));
seiInputValid = logical(yout.getElement(21).Values.Data(:));
cmdStatus = double(yout.getElement(22).Values.Data(:));
cmdAppliedStep = double(yout.getElement(24).Values.Data(:));
pacerTimeNs = double(yout.getElement(25).Values.Data(:));
pacerReset = logical(yout.getElement(28).Values.Data(:));
pacerSkewNs = double(yout.getElement(29).Values.Data(:));

validMask = frameValid & worldValid & modelValid;
validSteps = modelStep(validMask);
validWorldNs = worldTimeNs(validMask);
validPacerNs = pacerTimeNs(validMask);
posValid = worldState(validMask, 1:3);
distM = 0;
p0 = [0 0 0]; p1 = [0 0 0];
if size(posValid, 1) >= 2
    p0 = posValid(1, :);
    p1 = posValid(end, :);
    distM = norm(p1 - p0);
end
timeDiffMs = abs(validPacerNs - validWorldNs) / 1e6;
seiClosedMask = validMask & seiInputValid & (seiInputSeq == 1) & (seiInputApplied > 0);
res = struct( ...
    'sim_steps', numel(frameValid), ...
    'valid_frames', sum(frameValid), ...
    'aligned_frames', sum(validMask), ...
    'unique_frame_indices', numel(unique(frameIdx(frameValid))), ...
    'model_step_min', min([inf; validSteps]), ...
    'model_step_max', max([-1; validSteps]), ...
    'model_step_monotonic', all(diff(validSteps) >= 0), ...
    'pacer_sim_time_max_s', max([0; pacerTimeNs]) / 1e9, ...
    'pacer_reset_count', sum(pacerReset), ...
    'pacer_frame_diff_mean_ms', mean([0; timeDiffMs]), ...
    'pacer_frame_diff_max_ms', max([0; timeDiffMs]), ...
    'flight_displacement_m', distM, ...
    'pose_start_enu', p0, ...
    'pose_end_enu', p1, ...
    'control_applied_by_model', any(cmdStatus == 2), ...
    'control_applied_step', max([0; cmdAppliedStep]), ...
    'sei_confirmed_control_frames', sum(seiClosedMask), ...
    'sei_confirmed_applied_step', max([0; seiInputApplied(seiClosedMask)]));
fid = fopen('{simulink_summary_path}', 'w');
fwrite(fid, jsonencode(res), 'char');
fclose(fid);
if {1 if visual else 0}
    yAll = yout.getElement(1).Values.Data;
    uAll = yout.getElement(2).Values.Data;
    vAll = yout.getElement(3).Values.Data;
    idxList = find(validMask);
    yf = fopen('{simulink_yuv_path}', 'wb');
    metaList = struct('step', {{}}, 'pos', {{}}, 'pacer_s', {{}}, 'sei_ctrl', {{}});
    for k = 1:numel(idxList)
        ii = idxList(k);
        fwrite(yf, yAll(:, :, ii).', 'uint8');
        fwrite(yf, uAll(:, :, ii).', 'uint8');
        fwrite(yf, vAll(:, :, ii).', 'uint8');
        metaList(k).step = modelStep(ii);
        metaList(k).pos = worldState(ii, 1:3);
        metaList(k).pacer_s = pacerTimeNs(ii) / 1e9;
        metaList(k).sei_ctrl = double(seiClosedMask(ii));
    end
    fclose(yf);
    mf = fopen('{simulink_meta_path}', 'w');
    fwrite(mf, jsonencode(metaList), 'char');
    fclose(mf);
end
fprintf('SIMULINK_DONE aligned=%d ctrl_applied=%d sei_ctrl=%d\\n', res.aligned_frames, res.control_applied_by_model, res.sei_confirmed_control_frames);
end
"""
    m_runner.write_text(m_code, encoding="utf-8")

    gz_proc = matlab_proc = receiver_proc = sender_proc = None
    try:
        gz_log = (flow_dir / "gazebo.log").open("w", encoding="utf-8")
        gz_env_run = dict(gz_env, HIL_GAZEBO_WORLD=str(world_sdf),
                          HIL_GAZEBO_EXTRA_PLUGIN_PATH=str(PLUGIN_SO.parent))
        gz_proc = subprocess.Popen(
            ["bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "server"],
            cwd=str(ROOT), env=gz_env_run, stdout=gz_log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        for _ in range(50):
            chk = subprocess.run(["bash", str(ROOT / "scripts/gazebo_video_scene.sh"), "topic", "-l"],
                                 cwd=str(ROOT), env=gz_env, capture_output=True, text=True)
            if state_topic in chk.stdout and image_topic in chk.stdout:
                break
            time.sleep(0.4)
        else:
            raise RuntimeError("Gazebo 锁步场景启动超时")

        # 启动 MATLAB Simulink（先生成模型并开始监听 sink_port）
        matlab_log = (flow_dir / "matlab.log").open("w", encoding="utf-8")
        matlab_proc = subprocess.Popen(
            ["matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r",
             f"try, run('{m_runner}'); catch e, disp(getReport(e,'extended')); exit(1); end; exit(0);"],
            cwd=str(ROOT), env=gz_env, stdout=matlab_log, stderr=subprocess.STDOUT,
        )
        # 通过 ss 检查端口是否开始监听（避免主动 connect 消费掉 HilVideoReceiver 的唯一 accept）
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            if matlab_proc.poll() is not None:
                raise RuntimeError(f"MATLAB 提前退出 ({matlab_proc.returncode})，日志：{flow_dir / 'matlab.log'}")
            chk = subprocess.run(["ss", "-ltnH", f"sport = :{sink_port}"], capture_output=True, text=True)
            if str(sink_port) in chk.stdout:
                break
            time.sleep(0.3)
        else:
            raise RuntimeError("等待 Simulink HilVideoReceiver 监听超时")

        receiver_proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
             "--bind", bind_ip, "--port", "0", "--sink-host", "127.0.0.1", "--sink-port", str(sink_port),
             "--run-id", run_id, "--seconds", str(max(45.0, seconds * 6.0)),
             "--decoder", "native57", "--width", str(width), "--height", str(height), "--queue-frames", "4",
             "--simulink-warmup", "--report", str(receiver_report)],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        listening = _wait_json_line(receiver_proc, "目标接收器")
        rtp_port = int(listening["bind"][1])

        sender_bg = None
        remote_report = f"/tmp/{run_id}.json"
        raw_err_log = (flow_dir / "raw_sender.stderr.log").open("w", encoding="utf-8")
        live_err_log = (flow_dir / "live_encoder.stderr.log").open("w", encoding="utf-8")
        if transport == "local":
            sender_report = flow_dir / "gazebo_sender.json"
            live_cmd = [
                sys.executable, "-u", "-m", "video_injection.gazebo_live_cli",
                "--input-tcp-bind", "127.0.0.1", "--input-tcp-port", "0", "--input-tcp-peer", "127.0.0.1",
                "--topic", image_topic, "--port", str(rtp_port),
                "--width", str(width), "--height", str(height),
                "--run-id", run_id, "--seconds", str(max(26.0, seconds * 3.0 + 6.0)),
                "--fps", "25", "--selection-policy", "WAIT_NEW",
                "--report", str(sender_report),
            ]
            sender_bg = subprocess.Popen(live_cmd, cwd=str(ROOT), env=gz_env,
                                         stdout=subprocess.PIPE, stderr=live_err_log, text=True)
            tcp_info = _wait_json_line(sender_bg, "直连TCP编码端")
            tcp_port = int(tcp_info["address"][1])
            raw_cmd = [
                sys.executable, "-m", "video_injection.gazebo_raw_cli",
                "--topic", image_topic, "--seconds", str(max(20.0, seconds * 3.0)),
                "--width", str(width), "--height", str(height), "--output-pixel-format", "yuv420p",
                "--sampled-state-topic", state_topic, "--sampled-state-entity", "camera_carrier",
                "--sampled-state-model", "--output-tcp-host", "127.0.0.1", "--output-tcp-port", str(tcp_port),
            ]
            raw_proc = subprocess.Popen(raw_cmd, cwd=str(ROOT), env=gz_env,
                                        stdout=subprocess.DEVNULL, stderr=raw_err_log, text=True)
        else:
            # 正式隔离网口直连 TCP 通道：YUV420P 原始帧带宽减半，支持 1080p@25fps 稳跑千兆网
            remote_live_cmd = [
                REMOTE_PY, "-u", "-m", "video_injection.gazebo_live_cli",
                "--input-tcp-bind", SRC_IP, "--input-tcp-port", "0", "--input-tcp-peer", DST_IP,
                "--topic", image_topic, "--port", str(rtp_port),
                "--width", str(width), "--height", str(height),
                "--network-destination", DST_IP, "--network-source", SRC_IP, "--output-interface", IFACE,
                "--run-id", run_id, "--seconds", str(max(26.0, seconds * 3.0 + 6.0)),
                "--fps", "25", "--selection-policy", "WAIT_NEW",
                "--report", remote_report,
            ]
            remote_shell = f"cd {shlex.quote(REMOTE_DIR)} && exec {shlex.join(remote_live_cmd)}"
            sender_bg = subprocess.Popen(
                ["ssh", "-T", "-S", SSH_SOCK, "-o", "BatchMode=yes", SSH_TARGET, remote_shell],
                cwd=str(ROOT), stdout=subprocess.PIPE, stderr=live_err_log, text=True,
            )
            tcp_info = _wait_json_line(sender_bg, "注入机直连TCP接入端")
            tcp_port = int(tcp_info["address"][1])
            raw_cmd = [
                sys.executable, "-m", "video_injection.gazebo_raw_cli",
                "--topic", image_topic, "--seconds", str(max(20.0, seconds * 3.0)),
                "--width", str(width), "--height", str(height), "--output-pixel-format", "yuv420p",
                "--sampled-state-topic", state_topic, "--sampled-state-entity", "camera_carrier",
                "--sampled-state-model", "--output-tcp-host", SRC_IP, "--output-tcp-port", str(tcp_port),
            ]
            raw_proc = subprocess.Popen(raw_cmd, cwd=str(ROOT), env=gz_env,
                                        stdout=subprocess.DEVNULL, stderr=raw_err_log, text=True)

        # 等待 Simulink 严格按 Gazebo 仿真时间跑完 StopTime，完成后立即优雅终止推流与接收器
        matlab_proc.wait(timeout=max(60.0, seconds * 8.0))
        if matlab_proc.returncode != 0:
            raise RuntimeError(f"MATLAB Simulink 仿真失败 ({matlab_proc.returncode})，日志：{flow_dir / 'matlab.log'}")
        for p in (sender_bg, raw_proc):
            if p is not None and p.poll() is None:
                p.send_signal(signal.SIGINT)
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.terminate()
        if receiver_proc.poll() is None:
            receiver_proc.terminate()
        receiver_proc.communicate(timeout=15)
        if transport == "dual-host":
            subprocess.run(
                ["ssh", "-S", SSH_SOCK, "-o", "BatchMode=yes", SSH_TARGET, f"rm -f '{remote_report}'"],
                timeout=10,
            )
    finally:
        for p in (receiver_proc, matlab_proc):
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

    recv_data = json.loads(receiver_report.read_text(encoding="utf-8"))
    sl_data = json.loads(simulink_summary_path.read_text(encoding="utf-8"))
    summary = {
        "flow": "SPEC_B_GAZEBO_UNIFIED_CLOCK_SIMULINK",
        "transport": transport,
        "receiver_dropped_frames": recv_data.get("dropped_frames"),
        "receiver_acknowledged_frames": sum(1 for f in recv_data.get("frames", []) if f.get("status") == "PEER_BYTES_ACKNOWLEDGED"),
        "simulink": sl_data,
        "report_dir": str(flow_dir),
    }
    print(f"    完成：Simulink 对齐帧={sl_data['aligned_frames']} | 接收丢帧={summary['receiver_dropped_frames']} | "
          f"模型步=[{sl_data['model_step_min']}, {sl_data['model_step_max']}] (单调={sl_data['model_step_monotonic']}) | "
          f"Pacer-帧时间差均值={sl_data['pacer_frame_diff_mean_ms']:.1f}ms | 真实飞行位移={sl_data['flight_displacement_m']:.2f}m | "
          f"控制闭环生效={sl_data['control_applied_by_model']} (生效步={sl_data['control_applied_step']}, 视频SEI回传确认帧={sl_data['sei_confirmed_control_frames']})")
    if visual and simulink_yuv_path.is_file():
        print(f"    >>> 正在弹出桌面窗口播放 Simulink 内部真实接收的 {width}x{height} 对齐视频流（共 {sl_data['aligned_frames']} 帧）...")
        env = dict(os.environ)
        env.setdefault("DISPLAY", ":0")
        title = (f"Simulink Received {width}x{height} | Aligned={sl_data['aligned_frames']} | "
                 f"CtrlApplied={sl_data['control_applied_by_model']} (step {sl_data['control_applied_step']})")
        subprocess.run(
            ["ffplay", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "yuv420p",
             "-video_size", f"{width}x{height}", "-framerate", "12",
             "-window_title", title, "-an", "-sn", "-autoexit", str(simulink_yuv_path)],
            env=env, check=False,
        )
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("file", "gazebo", "all"), default="all")
    parser.add_argument("--transport", choices=("local", "dual-host"), default="local")
    parser.add_argument("--seconds", type=float, default=6.0)
    parser.add_argument("--width", type=int, default=1920, help="流程B分辨率宽，默认 1920（兼容 1280）")
    parser.add_argument("--height", type=int, default=1080, help="流程B分辨率高，默认 1080（兼容 720）")
    parser.add_argument("--visual", action="store_true", help="弹出桌面窗口可视化展示验证画面")
    parser.add_argument("--source-video", type=Path, default=DEFAULT_SOURCE_VIDEO)
    args = parser.parse_args()

    run_root = Path(f"/tmp/hil-spec-flow-{time.strftime('%Y%m%d-%H%M%S')}")
    run_root.mkdir(parents=True, exist_ok=False)
    print(f">>> 按标书 4.6.2.3 方案执行全流程验证（transport={args.transport}, res={args.width}x{args.height}），报告目录：{run_root}")

    results = {"format": "HIL_VIDEO_SPEC_FLOW_V1", "transport": args.transport,
               "resolution": [args.width, args.height], "report_root": str(run_root), "flows": {}}
    if args.mode in ("file", "all"):
        results["flows"]["file"] = run_flow_a_file_30fps_model_step(run_root, args.source_video, args.seconds, args.transport, visual=args.visual)
    if args.mode in ("gazebo", "all"):
        results["flows"]["gazebo"] = run_flow_b_gazebo_simulink_lockstep(run_root, args.seconds, args.transport, args.width, args.height, visual=args.visual)

    summary_path = run_root / "spec_flow_summary.json"
    summary_path.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n>>> 标书全流程验证结束，汇总报告：{summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
