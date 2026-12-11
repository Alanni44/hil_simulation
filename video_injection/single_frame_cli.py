"""手动单帧本机联调；不连接模型或实体设备。"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sqlite3
import struct
import time

from .catalog import VideoCatalog
from .annotation_geometry import inspect_geometry
from .decode import decode_frame
from .encode import encode_h264_frame
from .rtp import H264RtpPacketizer, RtpSendError, RtpUdpSender
from .rtp_probe import rtp_packets_sha256
from .sei import frame_metadata, insert_metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="已有视频目录")
    parser.add_argument("--policy", required=True, help="已有手动触发策略 ID")
    parser.add_argument("--frame", type=int, required=True, help="源视频帧号，从 0 开始")
    parser.add_argument("--model-step", type=int, required=True, help="人工指定的模拟步号，不读取模型时钟")
    parser.add_argument("--port", type=int, required=True, help="本机 UDP 接收端口")
    parser.add_argument("--report", type=Path, required=True, help="新建 JSON 记录，不覆盖")
    args = parser.parse_args()
    if not args.db.is_file() or args.frame < 0 or args.model_step < 0 or not 1 <= args.port <= 65535:
        parser.error("目录、帧号、模拟步号或端口无效")
    try:
        with VideoCatalog(args.db) as catalog:
            policy = catalog.get_policy(args.policy)
            if policy["trigger_kind"] != "MANUAL":
                raise ValueError("单帧联调需要手动触发策略")
            asset = catalog.load_asset(policy["asset_id"])
            frame = decode_frame(asset, args.frame)
            annotations = catalog.policy_annotations(args.policy)
            annotation_source = "POLICY_SNAPSHOT"
            if annotations is None:
                annotations = catalog.annotations(asset.sha256)
                annotation_source = "LEGACY_RUN_CREATION"
            geometry = (inspect_geometry(asset) if any("bounding_box" in item["details"] and item["frame_index"] == args.frame
                                                       for item in annotations) else None)
        metadata = frame_metadata(asset, policy, frame_index=frame.frame_index, pts_us=frame.pts_us,
                                  pixels_sha256=frame.pixels_sha256, model_step=args.model_step,
                                  annotations=annotations, annotation_source=annotation_source, annotation_geometry=geometry)
        encoded, sei_sha256 = insert_metadata(encode_h264_frame(frame), metadata)
        packets = H264RtpPacketizer(ssrc=secrets.randbits(32)).packetize(encoded, model_step=args.model_step)
        report = {"format": "HIL_VIDEO_SINGLE_FRAME_V1", "created_utc": datetime.now(timezone.utc).isoformat(),
                  "policy": policy, "resource_sha256": asset.sha256, "frame_index": frame.frame_index,
                  "malware_scan": asset.malware_scan,
                  "malware_scan_details": asset.malware_scan_details,
                  "pts_us": frame.pts_us, "pixels_sha256": frame.pixels_sha256,
                  "sei_schema": metadata["schema"], "sei_json_sha256": sei_sha256,
                  "annotations": [item for item in annotations if item["frame_index"] == frame.frame_index],
                  "annotation_source": annotation_source, "model_step": args.model_step,
                  "model_time_source": "MANUALLY_SUPPLIED", "transmission_scope": "LOCAL_UDP_ONLY",
                  "rtp_ssrc": struct.unpack_from("!I", packets[0], 8)[0],
                  "rtp_timestamp": struct.unpack_from("!I", packets[0], 4)[0],
                  "destination": {"host": "127.0.0.1", "port": args.port},
                  "hardware_sync": "NOT_VERIFIED", "target_consumption": "NOT_VERIFIED"}
        with args.report.open("x", encoding="utf-8") as output:
            try:
                with RtpUdpSender(("127.0.0.1", args.port), bind=("127.0.0.1", 0)) as sender:
                    report["send_started_ns"] = time.monotonic_ns()
                    report["bytes_sent"] = sender.send(packets)
                    report["send_finished_ns"] = time.monotonic_ns()
                    report["rtp_datagrams_sha256"] = rtp_packets_sha256(packets)
                    report["packets_sent"] = len(packets)
                    report["first_sequence"] = struct.unpack_from("!H", packets[0], 2)[0]
                    report["last_sequence"] = struct.unpack_from("!H", packets[-1], 2)[0]
                    report["status"] = "LOCAL_UDP_SENT"
            except OSError as exc:
                report["status"] = "SEND_FAILED"
                report["error"] = str(exc)
                if isinstance(exc, RtpSendError):
                    report["packets_sent"] = exc.packets_sent
                    report["bytes_sent"] = exc.bytes_sent
                raise
            finally:
                json.dump(report, output, ensure_ascii=False, indent=2)
                output.write("\n")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, "单帧软件联调失败：{}\n".format(exc))
    print(json.dumps({"status": report["status"], "report": str(args.report),
                      "target_consumption": "NOT_VERIFIED"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
