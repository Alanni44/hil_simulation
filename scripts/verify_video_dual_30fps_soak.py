"""双机 30 fps 持续注入稳定性压测（注入机软件时钟 -> 千兆网 RTP -> 模型机 Simulink 接收）。"""

import argparse
import json
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]


def _stats_ms(frames, key):
    vals = sorted(frame[key] / 1e6 for frame in frames if key in frame)
    if not vals:
        return None
    return {
        "min_ms": round(vals[0], 2),
        "p50_ms": round(vals[len(vals) // 2], 2),
        "p95_ms": round(vals[int(len(vals) * 0.95)], 2),
        "p99_ms": round(vals[int(len(vals) * 0.99)], 2),
        "max_ms": round(vals[-1], 2),
        "avg_ms": round(sum(vals) / len(vals), 2),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-target", default="user@192.168.100.154")
    parser.add_argument("--control-socket", default="/tmp/hil-image-ssh-1000")
    parser.add_argument("--remote-dir", default="/home/user/hil-video-release-20261203-extstop")
    parser.add_argument("--remote-python", default="/home/user/hil-video-injection-20261126/runtime/python3.12/bin/python3")
    parser.add_argument("--source", default="192.168.100.154")
    parser.add_argument("--destination", default="192.168.100.181")
    parser.add_argument("--interface", default="eno1")
    parser.add_argument("--seconds", type=int, default=60, help="持续注入时长（秒），支持 5–1800")
    parser.add_argument("--sample-seconds", type=int, default=5, help="循环测试素材时长（秒）")
    parser.add_argument("--queue-frames", type=int, default=1)
    parser.add_argument("--output-dir", type=Path, help="可选：保存原始报告的目录")
    args = parser.parse_args()
    if not 5 <= args.seconds <= 1800 or not 1 <= args.sample_seconds <= 60:
        parser.error("压测时长须在 5–1800 秒，素材时长须在 1–60 秒")

    run_tag = "SOAK30-" + uuid.uuid4().hex[:8].upper()
    ssh_base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    scp_base = ["scp", "-o", "BatchMode=yes"]
    if args.control_socket:
        ssh_base += ["-S", args.control_socket]
        scp_base += ["-o", "ControlPath=" + args.control_socket]

    remote_tmp = "/tmp/hil-soak-" + uuid.uuid4().hex[:8]
    with tempfile.TemporaryDirectory(prefix="hil-soak-") as tmp_dir:
        out_dir = args.output_dir if args.output_dir is not None else Path(tmp_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            sink_port = s.getsockname()[1]

        ready = out_dir / "simulink.ready"
        sim_res = out_dir / "simulink.json"
        recv_rep = out_dir / "receiver.json"
        send_rep = out_dir / "sender.json"
        summary_file = out_dir / "summary.json"

        # 1. 在注入机准备临时素材、独立 SQLite 目录与循环 30fps 策略（不触碰正式数据库）。
        prep_cmd = (
            f"set -e; mkdir -p {remote_tmp}; cd {args.remote_dir}; "
            f"{args.remote_python} -m video_injection.sample_cli {remote_tmp}/sample.mp4 --seconds {args.sample_seconds} >/dev/null; "
            f"ASSET=$({args.remote_python} -m video_injection.catalog_cli --db {remote_tmp}/soak.sqlite register {remote_tmp}/sample.mp4 --operator soak "
            f"| {args.remote_python} -c 'import json,sys; print(json.load(sys.stdin)[\"asset_id\"])'); "
            f"{args.remote_python} -m video_injection.catalog_cli --db {remote_tmp}/soak.sqlite policy \"$ASSET\" "
            f"--run {run_tag} --model M_SOAK --scene S_SOAK --trigger MODEL_STEP --step 0 --loop --operator soak "
            f"| {args.remote_python} -c 'import json,sys; print(json.load(sys.stdin)[\"policy_id\"])'"
        )
        policy_id = subprocess.run(ssh_base + [args.ssh_target, prep_cmd],
                                   check=True, capture_output=True, text=True, timeout=60).stdout.strip().splitlines()[-1]

        matlab = receiver = None
        try:
            sim_seconds = args.seconds + 8
            mcmd = (f"try; addpath('{ROOT / 'matlab_scripts'}'); warning('off','all'); "
                    f"measure_hil_video_simulink_stream({sink_port},'{ready}','{sim_res}',{sim_seconds},'','{run_tag}'); "
                    f"catch e; disp(getReport(e,'extended')); exit(1); end; exit(0)")
            matlab = subprocess.Popen(["matlab", "-nodisplay", "-nosplash", "-nodesktop", "-r", mcmd],
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            dl = time.monotonic() + 90
            while not ready.exists():
                if matlab.poll() is not None:
                    raise RuntimeError("MATLAB 提前退出：" + matlab.communicate()[0][-2000:])
                if time.monotonic() > dl:
                    raise TimeoutError("MATLAB 启动超时")
                time.sleep(0.1)

            receiver = subprocess.Popen([
                sys.executable, "-u", "-m", "video_injection.target_receiver_cli",
                "--bind", args.destination, "--port", "0",
                "--sink-host", "127.0.0.1", "--sink-port", str(sink_port),
                "--run-id", run_tag, "--seconds", str(args.seconds + 30),
                "--decoder", "native57", "--simulink-warmup",
                "--queue-frames", str(args.queue_frames),
                "--report", str(recv_rep),
            ], cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if not select.select([receiver.stdout], [], [], 20)[0]:
                raise TimeoutError("接收端未就绪")
            ready_line = receiver.stdout.readline()
            if not ready_line.strip():
                raise RuntimeError("接收端提前退出：" + receiver.stderr.read()[-2000:])
            rtp_port = json.loads(ready_line)["bind"][1]

            # 2. 在注入机按 30 fps 持续发流 args.seconds 秒。
            run_cmd = (
                f"cd {args.remote_dir} && exec {args.remote_python} -m video_injection.software_cli "
                f"--db {remote_tmp}/soak.sqlite --policy {policy_id} "
                f"--port {rtp_port} --network-destination {args.destination} "
                f"--network-source {args.source} --output-interface {args.interface} "
                f"--report {remote_tmp}/sender.json --seconds {args.seconds}"
            )
            sender_res = subprocess.run(ssh_base + [args.ssh_target, run_cmd],
                                        capture_output=True, text=True, timeout=args.seconds + 60)
            if sender_res.returncode != 0:
                raise RuntimeError("注入机发送失败：" + sender_res.stderr[-2000:])

            mout, _ = matlab.communicate(timeout=60)
            if matlab.returncode != 0:
                raise RuntimeError("Simulink 失败：" + mout[-2000:])
            receiver.send_signal(signal.SIGTERM)
            _, rerr = receiver.communicate(timeout=15)
            if receiver.returncode != 0:
                raise RuntimeError("接收端失败：" + rerr[-2000:])

            subprocess.run(scp_base + [f"{args.ssh_target}:{remote_tmp}/sender.json", str(send_rep)],
                           check=True, capture_output=True, timeout=30)

            srep = json.loads(send_rep.read_text(encoding="utf-8"))
            rrep = json.loads(recv_rep.read_text(encoding="utf-8"))
            sres = json.loads(sim_res.read_text(encoding="utf-8"))
            frames = [f for f in rrep["frames"] if f.get("status") == "PEER_BYTES_ACKNOWLEDGED"]
            summary = {
                "run_id": run_tag,
                "seconds": args.seconds,
                "queue_frames": args.queue_frames,
                "sender_summary": srep["summary"],
                "simulink_received": sres["received_frames"],
                "receiver_acknowledged": len(frames),
                "receiver_dropped": rrep["dropped_frames"],
                "receiver_drop_reasons": rrep["drop_reasons"],
                "simulink_warmup": rrep.get("simulink_warmup"),
                "decode_ms": _stats_ms(frames, "decode_duration_ns"),
                "send_ms": _stats_ms(frames, "delivery_send_duration_ns"),
                "ack_wait_ms": _stats_ms(frames, "delivery_ack_wait_duration_ns"),
                "queue_wait_ms": _stats_ms(frames, "queue_wait_duration_ns"),
                "hardware_sync": "NOT_VERIFIED",
            }
            summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        finally:
            for p in (receiver, matlab):
                if p is not None and p.poll() is None:
                    p.terminate()
                    p.communicate(timeout=10)
            subprocess.run(ssh_base + [args.ssh_target, f"rm -rf {remote_tmp}"],
                           capture_output=True, timeout=15)


if __name__ == "__main__":
    main()
