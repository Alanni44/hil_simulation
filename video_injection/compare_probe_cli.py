"""离线比较软件发送记录与 RTP 接收探针，不证明目标端消费。"""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from .rtp_probe import received_completely


def compare(sender, receiver):
    if receiver.get("format") != "HIL_VIDEO_RTP_RECEIVER_PROBE_V1":
        raise ValueError("不支持的接收报告格式")
    if sender.get("format") == "HIL_VIDEO_SINGLE_FRAME_V1":
        sent = [] if sender.get("status") != "LOCAL_UDP_SENT" else [{
            "frame_index": sender["frame_index"], "cycle": 0, "due_step": sender["model_step"],
            "pixels_sha256": sender.get("pixels_sha256"),
            "sei_json_sha256": sender.get("sei_json_sha256"),
            "rtp_datagrams_sha256": sender.get("rtp_datagrams_sha256"),
            "rtp_ssrc": sender.get("rtp_ssrc"), "first_sequence": sender.get("first_sequence"),
            "last_sequence": sender.get("last_sequence"), "packets": sender.get("packets_sent")}]
    elif sender.get("format") in ("HIL_VIDEO_SOFTWARE_RUN_V1", "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1"):
        sent = [event for event in sender["events"] if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    else:
        raise ValueError("不支持的发送报告格式")
    frames = defaultdict(list)
    for frame in receiver["frames"]:
        frames[frame["rtp_timestamp"]].append(frame)
    source = receiver.get("source")
    decode = receiver.get("decode")
    sei = receiver.get("sei")
    results = []
    for event in sent:
        timestamp = (event["rtp_timestamp"] if sender["format"] == "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1"
                     else (event["due_step"] * 90) & 0xffffffff)
        matches = frames[timestamp]
        if any(event.get(key) is None for key in ("rtp_ssrc", "first_sequence", "last_sequence", "packets")):
            status = "SENDER_METADATA_MISSING"
        elif source is None:
            status = "NOT_OBSERVED"
        elif event["rtp_ssrc"] != source["ssrc"]:
            status = "SSRC_MISMATCH"
        elif not matches:
            status = "NOT_OBSERVED"
        elif len(matches) != 1:
            status = "AMBIGUOUS_TIMESTAMP"
        else:
            status = "PACKET_BOUNDARIES_MATCH" if received_completely(event, matches[0]) else "PACKET_BOUNDARIES_DIFFER"
        item = {"frame_index": event["frame_index"], "cycle": event.get("cycle", 0),
                "due_step": event.get("due_step"), "rtp_timestamp": timestamp, "status": status,
                "source_pixels_sha256": event.get("pixels_sha256"), "observed_candidates": len(matches)}
        if sender["format"] == "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1":
            item["frame_sim_time_ns"] = event["frame_sim_time_ns"]
        if status == "PACKET_BOUNDARIES_MATCH" and event.get("rtp_datagrams_sha256") and matches[0].get("rtp_datagrams_sha256"):
            item["rtp_content"] = ("MATCH" if event["rtp_datagrams_sha256"] == matches[0]["rtp_datagrams_sha256"]
                                   else "DIFFERENT")
        else:
            item["rtp_content"] = "NOT_VERIFIED"
        item["probe_sei"] = "NOT_VERIFIED"
        frame_sei = matches[0].get("sei") if len(matches) == 1 else None
        if frame_sei is None and isinstance(sei, dict) and sei.get("rtp_timestamp") == timestamp:
            frame_sei = sei
        if item["rtp_content"] == "MATCH" and isinstance(frame_sei, dict) and event.get("sei_json_sha256"):
            if frame_sei.get("status") == "FOUND":
                item["probe_sei"] = ("MATCH" if any(entry["json_sha256"] == event["sei_json_sha256"]
                                                    for entry in frame_sei["items"]) else "DIFFERENT")
            elif frame_sei.get("status") in ("NOT_FOUND", "INVALID"):
                item["probe_sei"] = frame_sei["status"]
        if (status == "PACKET_BOUNDARIES_MATCH" and isinstance(decode, dict)
                and item["rtp_content"] == "MATCH" and decode.get("status") == "PROBE_DECODED"
                and decode.get("rtp_timestamp") == timestamp):
            item["probe_decoded_pixels_sha256"] = decode["decoded_pixels_sha256"]
            item["probe_decode_scope"] = "FIRST_FRAME_AT_PROBE_ONLY"
        results.append(item)
    return {"format": "HIL_VIDEO_PROBE_COMPARISON_V1", "frames": results,
            "counts": dict(Counter(item["status"] for item in results)),
            "resource_sha256": sender.get("resource_sha256"), "policy": sender.get("policy"),
            "scope": "RTP_BOUNDARIES_AND_OPTIONAL_PROBE_FIRST_DECODE", "target_decode": "NOT_VERIFIED",
            "target_consumption": "NOT_VERIFIED", "hardware_sync": "NOT_VERIFIED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender", type=Path, required=True, help="软件发送报告")
    parser.add_argument("--receiver", type=Path, required=True, help="RTP 接收探针报告")
    parser.add_argument("--output", type=Path, required=True, help="新建对照报告，不覆盖")
    args = parser.parse_args()
    try:
        sender_bytes, receiver_bytes = args.sender.read_bytes(), args.receiver.read_bytes()
        report = compare(json.loads(sender_bytes), json.loads(receiver_bytes))
        report["sender_report_sha256"] = hashlib.sha256(sender_bytes).hexdigest()
        report["receiver_report_sha256"] = hashlib.sha256(receiver_bytes).hexdigest()
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, "收发记录对照失败：{}\n".format(exc))
    print(json.dumps({"report": str(args.output), "counts": report["counts"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
