"""通过 SSH 将 Gazebo 原始帧交给注入机编码；仅供非同步联调。"""

import argparse
import ipaddress
from pathlib import PurePosixPath
import re
import shlex
import signal
import subprocess
import sys
import time


def _interrupt_on_sigterm(_signum, _frame):
    """服务停止时走与 Ctrl+C 相同的子进程清理流程。"""
    raise KeyboardInterrupt


def run_pipeline(source_command, receiver_command, *, timeout, allow_receiver_early_stop=False):
    """转发真实帧流，两端均须正常退出；启用外部控制时允许远端先以 0 退出并收敛源进程。"""
    source = receiver = None
    deadline = time.monotonic() + timeout
    try:
        source = subprocess.Popen(source_command, stdout=subprocess.PIPE)
        try:
            receiver = subprocess.Popen(receiver_command, stdin=source.stdout)
        finally:
            source.stdout.close()
        while True:
            source_code = source.poll()
            receiver_code = receiver.poll()
            if receiver_code is not None:
                if receiver_code == 0 and allow_receiver_early_stop:
                    if source_code is None:
                        source.send_signal(signal.SIGINT)
                        try:
                            source.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            source.kill()
                            source.wait()
                    return
                if source_code is None:
                    source.send_signal(signal.SIGINT)
                    try:
                        source_code = source.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        source.kill()
                        source_code = source.wait()
                if source_code or receiver_code:
                    raise RuntimeError("原始帧源退出码 {}，远端接收端退出码 {}".format(source_code, receiver_code))
                return
            if source_code is not None:
                receiver_code = receiver.wait(timeout=max(0.01, deadline - time.monotonic()))
                if source_code or receiver_code:
                    raise RuntimeError("原始帧源退出码 {}，远端接收端退出码 {}".format(source_code, receiver_code))
                return
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(receiver_command, timeout)
            time.sleep(0.05)
    finally:
        for process in (source, receiver):
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGINT if process is source else signal.SIGTERM)
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def remote_command(args):
    """SSH 远端由 shell 解释命令，每个参数单独引用。"""
    command = [args.remote_python, "-u", "-m", "video_injection.gazebo_live_cli"]
    if getattr(args, "direct_tcp", False):
        command.extend(("--input-tcp-bind", args.source, "--input-tcp-port", "0", "--input-tcp-peer", args.destination))
    else:
        command.append("--input-stdin")
    command.extend(("--topic", args.topic, "--port", str(args.port), "--run-id", args.run_id,
                    "--seconds", str(args.seconds + 20), "--fps", str(args.fps), "--report", args.remote_report,
                    "--width", str(getattr(args, "width", 1280)), "--height", str(getattr(args, "height", 720)),
                    "--network-destination", args.destination, "--network-source", args.source,
                    "--output-interface", args.interface))
    if getattr(args, "selection_policy", "STRICT_SLOT") == "WAIT_NEW":
        command.extend(("--selection-policy", "WAIT_NEW"))
    if getattr(args, "trigger_bind", None) is not None:
        for key in ("trigger_bind", "trigger_port", "trigger_key", "trigger_client", "trigger_kind", "trigger_transport"):
            command.extend(("--" + key.replace("_", "-"), str(getattr(args, key))))
        if args.trigger_value is not None:
            command.extend(("--trigger-value", args.trigger_value))
        if getattr(args, "enable_external_control", False):
            command.append("--enable-external-control")
        if getattr(args, "single_frame_per_trigger", False):
            command.append("--single-frame-per-trigger")
    return "cd {} && exec {}".format(shlex.quote(args.remote_dir), shlex.join(command))


def check_annotation_support(ssh_prefix, target, remote_dir, remote_python):
    """使用只读导入检查远端是否具备标注帧接口。"""
    probe = ("from video_injection.gazebo_camera import FRAME_ANNOTATIONS; "
             "from video_injection.live_source import LiveFrame; "
             "assert 'annotations' in LiveFrame.__dataclass_fields__")
    remote = "cd {} && exec {}".format(shlex.quote(remote_dir), shlex.join([remote_python, "-c", probe]))
    result = subprocess.run(ssh_prefix + [target, remote], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError("注入机候选不支持实时标注或无法访问：{}".format(result.stderr.strip()[-1000:]))


def check_geometry_support(ssh_prefix, target, remote_dir, remote_python):
    """扩展帧发送前确认远端可解码，避免向旧版本发送未知帧。"""
    probe = ("from video_injection.gazebo_camera import CAMERA_GEOMETRY; "
             "from video_injection.live_source import LiveFrame; "
             "assert 'camera_geometry' in LiveFrame.__dataclass_fields__")
    remote = "cd {} && exec {}".format(shlex.quote(remote_dir), shlex.join([remote_python, "-c", probe]))
    result = subprocess.run(ssh_prefix + [target, remote], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError("注入机候选不支持相机几何扩展或无法访问：{}".format(result.stderr.strip()[-1000:]))


def check_trigger_support(ssh_prefix, target, remote_dir, remote_python, *, control=False, single_frame=False):
    probe = "from video_injection.gazebo_live_cli import GazeboLiveTriggerGate"
    if control:
        probe += "; assert hasattr(GazeboLiveTriggerGate, 'control')"
    if single_frame:
        probe += "; from video_injection.gazebo_live_cli import GAZEBO_SINGLE_TRIGGER_SUPPORTED; assert GAZEBO_SINGLE_TRIGGER_SUPPORTED"
    remote = "cd {} && exec {}".format(shlex.quote(remote_dir), shlex.join([remote_python, "-c", probe]))
    result = subprocess.run(ssh_prefix + [target, remote], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError("注入机候选不支持 Gazebo 实时外部触发或无法访问：{}".format(result.stderr.strip()[-1000:]))


def check_wait_new_support(ssh_prefix, target, remote_dir, remote_python):
    probe = "from video_injection.gazebo_live_cli import GAZEBO_WAIT_NEW_SUPPORTED; assert GAZEBO_WAIT_NEW_SUPPORTED"
    remote = "cd {} && exec {}".format(shlex.quote(remote_dir), shlex.join([remote_python, "-c", probe]))
    result = subprocess.run(ssh_prefix + [target, remote], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError("注入机不支持等待新帧策略或无法访问：{}".format(result.stderr.strip()[-1000:]))


def check_sampled_state_support(ssh_prefix, target, remote_dir, remote_python, *, model=False, paired=False):
    probe = ("from video_injection.gazebo_camera import GAZEBO_SAMPLED_STATE; "
             "from video_injection.live_source import LiveFrame; "
             "from video_injection.live_software_run import SoftwareLiveVideoRun; import inspect; "
             "assert 'gazebo_sampled_state' in LiveFrame.__dataclass_fields__; "
             "assert 'gazebo_sampled_state' in inspect.signature(SoftwareLiveVideoRun._metadata).parameters")
    if model:
        probe += ("; from video_injection.gazebo_camera import GAZEBO_SAMPLED_MODEL_SUPPORTED, "
                  "GAZEBO_SAMPLED_MODEL_INPUT_SUPPORTED, GAZEBO_SAMPLED_MODEL_INPUT_STEP_SUPPORTED; "
                  "assert GAZEBO_SAMPLED_MODEL_SUPPORTED and GAZEBO_SAMPLED_MODEL_INPUT_SUPPORTED and GAZEBO_SAMPLED_MODEL_INPUT_STEP_SUPPORTED")
    if paired:
        probe += "; from video_injection.gazebo_camera import GAZEBO_SAMPLED_EPOCH_SUPPORTED; assert GAZEBO_SAMPLED_EPOCH_SUPPORTED"
    remote = "cd {} && exec {}".format(shlex.quote(remote_dir), shlex.join([remote_python, "-c", probe]))
    result = subprocess.run(ssh_prefix + [target, remote], capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError("注入机不支持 Gazebo 采样状态或无法访问：{}".format(result.stderr.strip()[-1000:]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-target", required=True, help="注入机 SSH 用户名@主机")
    parser.add_argument("--control-socket", help="可选：已有 SSH 主连接的控制套接字")
    parser.add_argument("--remote-dir", required=True, help="注入机已部署的软件目录绝对路径")
    parser.add_argument("--remote-python", required=True, help="注入机 Python 解释器绝对路径")
    parser.add_argument("--remote-report", required=True, help="注入机上不存在的报告绝对路径")
    parser.add_argument("--destination", required=True, help="接收端 IPv4，RTP 不加密")
    parser.add_argument("--source", required=True, help="注入机源 IPv4")
    parser.add_argument("--interface", required=True, help="注入机出口网卡")
    parser.add_argument("--port", type=int, required=True, help="接收端 RTP 端口")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--model-port", type=int, help="可选：本机 C 模型状态端口")
    parser.add_argument("--model-contract", help="可选：模型机契约 JSON 绝对路径")
    parser.add_argument("--require-model-contract-digest", action="store_true", help="要求模型报告匹配的构建契约摘要")
    parser.add_argument("--expected-model-contract-sha256", help="可选：位姿桥启动时的契约 SHA-256")
    parser.add_argument("--annotation-provider", help="可选可信标注函数，模块:函数，在模型机执行")
    parser.add_argument("--camera-geometry", action="store_true", help="启用逐帧相机缩放信息，先检查注入机版本")
    parser.add_argument("--sampled-state-topic", help="可选：模型机 Gazebo 诊断状态话题")
    parser.add_argument("--sampled-state-entity", help="Gazebo 诊断状态实体")
    parser.add_argument("--paired-state-topic", help="可选：模型机成对图像与状态话题")
    parser.add_argument("--sampled-state-model", action="store_true", help="同时携带隔离仿真步模型状态")
    parser.add_argument("--trigger-bind", help="注入机触发监听 IPv4")
    parser.add_argument("--trigger-port", type=int, help="注入机触发端口，0 自动分配")
    parser.add_argument("--trigger-key", help="注入机上共享密钥文件绝对路径")
    parser.add_argument("--trigger-client", help="允许的客户端 ID")
    parser.add_argument("--trigger-kind", choices=("MANUAL", "EVENT"))
    parser.add_argument("--trigger-value", help="事件名称")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    parser.add_argument("--enable-external-control", action="store_true", help="允许暂停、恢复和停止视频发送")
    parser.add_argument("--single-frame-per-trigger", action="store_true", help="每次手动触发发送一帧")
    parser.add_argument("--topic", default="/gazebo/hil_city/camera_carrier/camera_mount/forward_camera/image")
    parser.add_argument("--seconds", type=float, default=10)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--direct-tcp", action="store_true", help="使用隔离网口直连 TCP 传输 YUV420P 原始帧（不走 SSH 管道）")
    parser.add_argument("--selection-policy", choices=("STRICT_SLOT", "WAIT_NEW"), default="STRICT_SLOT")
    args = parser.parse_args()
    if (args.model_contract and (args.model_port is None or not PurePosixPath(args.model_contract).is_absolute())
            or (args.require_model_contract_digest or args.expected_model_contract_sha256) and not args.model_contract
            or args.expected_model_contract_sha256 and not re.fullmatch(r"[0-9a-f]{64}", args.expected_model_contract_sha256)):
        parser.error("模型契约需为本机绝对路径并配合模型端口；严格摘要检查需要契约")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", args.ssh_target):
        parser.error("SSH 目标需为用户名@主机")
    if not all(PurePosixPath(value).is_absolute() for value in
               (args.remote_dir, args.remote_python, args.remote_report)):
        parser.error("远端目录、解释器和报告均须使用绝对路径")
    trigger = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client, args.trigger_kind)
    if any(value is not None for value in trigger) and any(value is None for value in trigger):
        parser.error("外部触发须同时指定监听地址、端口、密钥、客户端和类型")
    if args.trigger_port is not None and not 0 <= args.trigger_port <= 65535:
        parser.error("外部触发端口无效")
    if args.trigger_key is not None and not PurePosixPath(args.trigger_key).is_absolute():
        parser.error("远端触发密钥路径必须是绝对路径")
    if ((args.trigger_kind == "EVENT" and (args.trigger_value is None or not args.trigger_value.strip()))
            or (args.trigger_kind != "EVENT" and args.trigger_value is not None)):
        parser.error("仅事件触发需要事件名称")
    if args.enable_external_control and args.trigger_bind is None:
        parser.error("外部控制需要触发监听")
    if args.single_frame_per_trigger and args.trigger_kind != "MANUAL":
        parser.error("逐帧触发需要配置手动触发监听")
    if args.sampled_state_topic and args.paired_state_topic:
        parser.error("成对话题与分离状态话题不能同时使用")
    has_state = args.sampled_state_topic is not None or args.paired_state_topic is not None
    if has_state != (args.sampled_state_entity is not None):
        parser.error("相机状态话题与实体须同时提供")
    if args.sampled_state_model and not has_state:
        parser.error("模型状态需要相机状态话题")
    try:
        if any(ipaddress.ip_address(value).version != 4 for value in (args.destination, args.source)):
            raise ValueError
    except ValueError:
        parser.error("视频源地址和目标地址必须是 IPv4")
    if (not 1 <= args.port <= 65535 or not 1 <= args.fps <= 120 or not 0 < args.seconds <= 3580
            or (args.model_port is not None and not 1 <= args.model_port <= 65535)
            or not args.run_id.strip() or not args.interface.strip()):
        parser.error("端口、试验 ID、网卡、帧率或时长无效")
    source = [sys.executable, "-m", "video_injection.gazebo_raw_cli", "--topic", args.topic,
              "--seconds", str(args.seconds), "--width", str(args.width), "--height", str(args.height)]
    if args.direct_tcp:
        source += ["--output-pixel-format", "yuv420p"]
    if args.model_port is not None:
        source += ["--model-port", str(args.model_port)]
    if args.model_contract:
        source += ["--model-contract", args.model_contract]
    if args.require_model_contract_digest:
        source.append("--require-model-contract-digest")
    if args.expected_model_contract_sha256:
        source += ["--expected-model-contract-sha256", args.expected_model_contract_sha256]
    if args.annotation_provider is not None:
        source += ["--annotation-provider", args.annotation_provider]
    if args.camera_geometry:
        source.append("--camera-geometry")
    if has_state:
        source += (["--paired-state-topic", args.paired_state_topic] if args.paired_state_topic else
                   ["--sampled-state-topic", args.sampled_state_topic])
        source += ["--sampled-state-entity", args.sampled_state_entity]
        if args.sampled_state_model:
            source.append("--sampled-state-model")
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
           "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2"]
    if args.control_socket:
        ssh += ["-S", args.control_socket]
    receiver = ssh + [args.ssh_target, remote_command(args)]
    print(("非同步软件联调：原始帧经隔离网口直连 TCP (YUV420P)，RTP 未加密；远端报告：{}"
           if args.direct_tcp else "非同步软件联调：原始帧经 SSH，RTP 未加密；远端报告：{}").format(args.remote_report),
          file=sys.stderr, flush=True)
    previous_sigterm = signal.signal(signal.SIGTERM, _interrupt_on_sigterm)
    try:
        if args.selection_policy == "WAIT_NEW":
            check_wait_new_support(ssh, args.ssh_target, args.remote_dir, args.remote_python)
        if args.annotation_provider is not None:
            check_annotation_support(ssh, args.ssh_target, args.remote_dir, args.remote_python)
        if args.camera_geometry:
            check_geometry_support(ssh, args.ssh_target, args.remote_dir, args.remote_python)
        if has_state:
            check_sampled_state_support(ssh, args.ssh_target, args.remote_dir, args.remote_python,
                                        model=args.sampled_state_model, paired=True)
        if args.trigger_bind is not None:
            check_trigger_support(ssh, args.ssh_target, args.remote_dir, args.remote_python,
                                  control=args.enable_external_control, single_frame=args.single_frame_per_trigger)
        if args.direct_tcp:
            import json as _json, select as _select
            receiver_proc = subprocess.Popen(receiver, stdout=subprocess.PIPE, text=True)
            source_proc = None
            try:
                if not _select.select([receiver_proc.stdout], [], [], 20)[0]:
                    raise RuntimeError("注入机直连 TCP 接入端启动超时")
                tcp_line = receiver_proc.stdout.readline().strip()
                if not tcp_line:
                    raise RuntimeError("注入机直连 TCP 接入端启动失败")
                tcp_info = _json.loads(tcp_line)
                tcp_port = int(tcp_info["address"][1])
                source_proc = subprocess.Popen(source + ["--output-tcp-host", args.source, "--output-tcp-port", str(tcp_port)])
                deadline = time.monotonic() + args.seconds + 35
                while True:
                    sc, rc = source_proc.poll(), receiver_proc.poll()
                    if rc is not None:
                        if rc == 0 and args.enable_external_control and sc is None:
                            source_proc.send_signal(signal.SIGINT)
                            source_proc.wait(timeout=5)
                            break
                        if sc is None:
                            source_proc.send_signal(signal.SIGINT)
                            sc = source_proc.wait(timeout=5)
                        if sc or rc:
                            raise RuntimeError("直连原始帧源退出码 {}，远端编码端退出码 {}".format(sc, rc))
                        break
                    if sc is not None:
                        rc = receiver_proc.wait(timeout=max(1.0, deadline - time.monotonic()))
                        if sc or rc:
                            raise RuntimeError("直连原始帧源退出码 {}，远端编码端退出码 {}".format(sc, rc))
                        break
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(receiver, args.seconds + 35)
                    time.sleep(0.05)
            finally:
                for p in (source_proc, receiver_proc):
                    if p is not None and p.poll() is None:
                        p.send_signal(signal.SIGINT if p is source_proc else signal.SIGTERM)
                        try:
                            p.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            p.kill()
                            p.wait()
        else:
            run_pipeline(source, receiver, timeout=args.seconds + 35, allow_receiver_early_stop=args.enable_external_control)
    except KeyboardInterrupt:
        print("联调已中断；远端报告及进程状态须核查", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print("跨机联调失败：{}".format(exc), file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
    print("两端程序正常退出；未证明目标消费、硬件同步或实时性。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
