"""离线对照文件或实时视频发送、目标接收和算法调用记录。"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from .sei import encode_metadata
from .playback_completeness import recorded_file_playback
from .compare_delivery import live_frame_accounting


def compare(sender, receiver, records):
    if sender.get("format") == "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1":
        return compare_live(sender, receiver, records)
    if (sender.get("format") != "HIL_VIDEO_SOFTWARE_RUN_V1"
            or receiver.get("format") != "HIL_VIDEO_TARGET_RECEIVER_V1"):
        raise ValueError("只支持文件软件发送报告和目标接收报告")
    policy = sender["policy"]
    run_id = policy["run_id"]
    ssh_observation = sender.get("model_time_source") == "SSH_CCORE_STATUS_UNQUALIFIED"
    if receiver["run_id"] != run_id:
        raise ValueError("发送和接收报告的试验 ID 不一致")
    events = [event for event in sender["events"] if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    sent = Counter((event["sei_json_sha256"], event["frame_index"], event["due_step"], event["cycle"],
                    event["pixels_sha256"]) for event in events)
    delivered = Counter((item["sei_json_sha256"], item["frame_index"], item["rtp_timestamp"],
                         item["decoded_pixels_sha256"]) for item in receiver["frames"]
                        if item["status"] == "PEER_BYTES_ACKNOWLEDGED")
    processed, consumed = Counter(), Counter()
    frames = []
    ssh_state_frames = []
    for line_number, record in enumerate(records, 1):
        metadata = record["metadata"]
        if (record["format"] != "HIL_VIDEO_ALGORITHM_RESULT_V1" or record["run_id"] != run_id
                or metadata["run_id"] != run_id or metadata["policy_id"] != policy["policy_id"]
                or metadata["resource_sha256"] != sender["resource_sha256"]
                or metadata["frame_index"] != record["frame_index"]
                or metadata["schema"] != "HIL_VIDEO_SEI_V1"):
            raise ValueError("算法报告第 {} 行的试验、策略、资源或帧标识不匹配".format(line_number))
        if ssh_observation and (metadata.get("model_time_source") != "SSH_CCORE_STATUS_UNQUALIFIED"
                                or metadata.get("synchronization_qualified") is not False):
            raise ValueError("算法报告第 {} 行缺少非同步模型观察标识".format(line_number))
        _, digest = encode_metadata(metadata)
        if digest != record["sei_json_sha256"] or record["rtp_timestamp"] != (metadata["model_step"] * 90) & 0xffffffff:
            raise ValueError("算法报告第 {} 行的 SEI 或时间戳不匹配".format(line_number))
        key = (digest, metadata["frame_index"], metadata["model_step"], metadata["cycle"], metadata["pixels_sha256"])
        processed[key] += 1
        consumed[(digest, record["frame_index"], record["rtp_timestamp"], record["decoded_pixels_sha256"])] += 1
        frames.append({"algorithm_line": line_number, "sei_json_sha256": digest,
                       "frame_index": metadata["frame_index"], "cycle": metadata["cycle"],
                       "model_step": metadata["model_step"], "pts_us": metadata["pts_us"],
                       "resource_sha256": metadata["resource_sha256"],
                       "annotation_snapshot_sha256": metadata["annotation_snapshot_sha256"]})
        if ssh_observation and "ssh_model_observation" in metadata:
            ssh_state_frames.append((metadata, digest))
    sender_matched = sum((sent & processed).values())
    receiver_matched = sum((delivered & consumed).values())
    source = receiver["rtp_source"]
    ssrc_match = bool(events and source and all(event["rtp_ssrc"] == source["ssrc"] for event in events))
    misses = sender["summary"]["frames_late_dropped"] + sender["summary"]["frames_not_ready"]
    suppressed = sender["summary"].get("frames_suppressed_at_fault", 0)
    partial_sends = sum(event["kind"] in ("LOCAL_UDP_PARTIAL_SEND", "NETWORK_UDP_PARTIAL_SEND")
                        for event in sender["events"])
    delivery_failures = sum(item["status"] != "PEER_BYTES_ACKNOWLEDGED" for item in receiver["frames"])
    observation_unmatched = 0
    state_observation_unmatched = 0
    if ssh_observation:
        observations = {}
        sent_observations = {(event['sei_json_sha256'], event.get('model_receipt_sha256')) for event in events}
        for observation in (event for event in sender["events"] if event["kind"] == "MODEL_STATUS_OBSERVED"):
            raw = observation["receipt_utf8"].encode("utf-8")
            receipt = json.loads(raw)
            if (hashlib.sha256(raw).hexdigest() != observation["receipt_sha256"]
                    or receipt["accepted"] is not True or receipt["fields"]["sequence"] != observation["model_step"]
                    or observation["synchronization_qualified"] is not False):
                raise ValueError("模型观察回执摘要或步号不一致")
            observations[observation["receipt_sha256"]] = receipt["fields"]
        observation_unmatched = sum((observations.get(event.get("model_receipt_sha256")) or {}).get("sequence") != event["model_step"]
                                    for event in events)
        for metadata, sei_digest in ssh_state_frames:
            state = metadata["ssh_model_observation"]
            receipt = observations.get(state.get("receipt_sha256")) if type(state) is dict else None
            matching_event = ((sei_digest, state.get("receipt_sha256")) in sent_observations) if type(state) is dict else False
            if (not receipt or not matching_event or state.get("source") != "SSH_CCORE_STATUS_UNQUALIFIED"
                    or state.get("synchronization_qualified") is not False
                    or state.get("planned_model_step") != metadata["model_step"]
                    or state.get("model_step") != receipt.get("sequence")
                    or state.get("model_revision") != receipt.get("model_revision")
                    or state.get("state") != receipt.get("model_state")
                    or state.get("model_step") < state.get("planned_model_step")):
                state_observation_unmatched += 1
    matched = (bool(events) and sent == processed and delivered == consumed and ssrc_match
               and receiver["dropped_frames"] == 0 and not misses and not suppressed and not partial_sends
               and not delivery_failures and not observation_unmatched and not state_observation_unmatched
               and sender["state"] != "FAULT")
    return {"format": "HIL_VIDEO_ALGORITHM_COMPARISON_V1", "run_id": run_id,
            "policy_id": policy["policy_id"], "resource_sha256": sender["resource_sha256"],
            "sent": len(events), "receiver_acknowledged": sum(delivered.values()), "processed": len(records),
            "sender_algorithm_matched": sender_matched, "receiver_algorithm_matched": receiver_matched,
            "sender_unmatched": sum((sent - processed).values()), "algorithm_without_sender": sum((processed - sent).values()),
            "receiver_unmatched": sum((delivered - consumed).values()), "algorithm_without_receiver": sum((consumed - delivered).values()),
            "ssrc_match": ssrc_match, "sender_late_or_not_ready": misses,
            "sender_suppressed_at_fault": suppressed, "sender_partial_sends": partial_sends,
            "receiver_dropped_frames": receiver["dropped_frames"], "receiver_delivery_failures": delivery_failures,
            "model_observation_unmatched": observation_unmatched if ssh_observation else None,
            "ssh_state_observations_checked": len(ssh_state_frames) if ssh_observation else None,
            "ssh_state_observation_unmatched": state_observation_unmatched if ssh_observation else None,
            "frames": frames,
            "status": "OBSERVED_RECORDS_MATCH" if matched else "INCOMPLETE_OR_MISMATCH",
            "source_playback_completeness": recorded_file_playback(sender), "time_synchronization": "NOT_VERIFIED", "hardware_sync": "NOT_VERIFIED",
            "algorithm_correctness": "NOT_VERIFIED", "model_application": "NOT_VERIFIED",
            "report_authenticity": "NOT_VERIFIED"}


def compare_live(sender, receiver, records):
    """对照实时源已记录的帧；不将 Gazebo 时间当作模型时间。"""
    if (sender.get("format") != "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1"
            or receiver.get("format") != "HIL_VIDEO_TARGET_RECEIVER_V1"):
        raise ValueError("需要实时源发送报告和目标接收报告")
    run_id = sender["run_id"]
    if receiver["run_id"] != run_id:
        raise ValueError("发送和接收报告的试验 ID 不一致")
    events = [event for event in sender["events"] if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    sent = Counter((e["sei_json_sha256"], e["frame_index"], e["rtp_timestamp"], e["pixels_sha256"],
                    e.get("model_receipt_sha256"), e.get("observed_model_step")) for e in events)
    delivered = Counter((f["sei_json_sha256"], f["frame_index"], f["rtp_timestamp"], f["decoded_pixels_sha256"])
                        for f in receiver["frames"] if f["status"] == "PEER_BYTES_ACKNOWLEDGED")
    processed, consumed = Counter(), Counter()
    frames = []
    for line_number, record in enumerate(records, 1):
        metadata = record["metadata"]
        if (record["format"] != "HIL_VIDEO_ALGORITHM_RESULT_V1" or record["run_id"] != run_id
                or metadata["schema"] != "HIL_VIDEO_LIVE_SEI_V1" or metadata["run_id"] != run_id
                or metadata["source_id"] != sender["source_id"]
                or metadata["source_descriptor_sha256"] != sender["source_descriptor_sha256"]
                or metadata["frame_index"] != record["frame_index"]):
            raise ValueError("算法报告第 {} 行的试验、源或帧标识不匹配".format(line_number))
        digest = encode_metadata(metadata)[1]
        timestamp = ((metadata["frame_sim_time_ns"] * 90_000 + 500_000_000) // 1_000_000_000) & 0xffffffff
        if digest != record["sei_json_sha256"] or timestamp != record["rtp_timestamp"]:
            raise ValueError("算法报告第 {} 行的 SEI 或时间戳不匹配".format(line_number))
        observation = metadata.get("model_observation")
        receipt_hash = None
        model_step = None
        if observation is not None:
            receipt_hash = hashlib.sha256(observation["receipt_utf8"].encode("utf-8")).hexdigest()
            model_step = observation["model_step"]
            receipt = json.loads(observation["receipt_utf8"])
            if (receipt_hash != observation["receipt_sha256"] or receipt["effective_sequence"] != model_step
                    or observation["frame_gazebo_time_ns"] != metadata["frame_sim_time_ns"]):
                raise ValueError("算法报告第 {} 行的模型观察回执或帧标识不匹配".format(line_number))
        processed[(digest, record["frame_index"], timestamp, metadata["pixels_sha256"], receipt_hash, model_step)] += 1
        consumed[(digest, record["frame_index"], timestamp, record["decoded_pixels_sha256"])] += 1
        frames.append({"algorithm_line": line_number, "frame_index": record["frame_index"],
                       "sei_json_sha256": digest, "rtp_timestamp": timestamp,
                       "frame_sim_time_ns": metadata["frame_sim_time_ns"],
                       "model_receipt_sha256": receipt_hash, "observed_model_step": model_step})
    source = receiver["rtp_source"]
    ssrc_match = bool(events and source and all(event["rtp_ssrc"] == source["ssrc"] for event in events))
    failures = sum(f["status"] != "PEER_BYTES_ACKNOWLEDGED" for f in receiver["frames"])
    partial = sum(e["kind"] in ("LOCAL_UDP_PARTIAL_SEND", "NETWORK_UDP_PARTIAL_SEND") for e in sender["events"])
    dropped = sum(e["kind"] == "FRAME_DROPPED" for e in sender["events"])
    matched = (bool(events) and sent == processed and delivered == consumed and ssrc_match
               and receiver["dropped_frames"] == 0 and not failures and not partial and sender["state"] != "FAULT")
    return {"format": "HIL_VIDEO_LIVE_ALGORITHM_COMPARISON_V1", "run_id": run_id, "source_id": sender["source_id"],
            "sent": len(events), "receiver_acknowledged": sum(delivered.values()), "processed": len(records),
            "sender_algorithm_matched": sum((sent & processed).values()),
            "receiver_algorithm_matched": sum((delivered & consumed).values()),
            "sender_unmatched": sum((sent - processed).values()), "algorithm_without_sender": sum((processed - sent).values()),
            "receiver_unmatched": sum((delivered - consumed).values()), "algorithm_without_receiver": sum((consumed - delivered).values()),
            "ssrc_match": ssrc_match, "source_frames_dropped": dropped, "sender_partial_sends": partial,
            "live_frame_accounting": live_frame_accounting(sender["events"]),
            "receiver_dropped_frames": receiver["dropped_frames"], "receiver_delivery_failures": failures,
            "frames": frames, "status": "OBSERVED_RECORDS_MATCH" if matched else "INCOMPLETE_OR_MISMATCH",
            "source_completeness": "NOT_VERIFIED", "time_synchronization": "NOT_VERIFIED",
            "algorithm_correctness": "NOT_VERIFIED", "model_application": "NOT_VERIFIED", "report_authenticity": "NOT_VERIFIED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sender", type=Path, required=True, help="文件或实时源软件发送报告")
    parser.add_argument("--receiver", type=Path, required=True, help="目标接收报告")
    parser.add_argument("--algorithm", type=Path, required=True, help="逐帧算法 JSONL 报告")
    parser.add_argument("--output", type=Path, required=True, help="新建对照报告")
    args = parser.parse_args()
    try:
        sender, receiver, algorithm = (path.read_bytes() for path in (args.sender, args.receiver, args.algorithm))
        report = compare(json.loads(sender), json.loads(receiver), [json.loads(line) for line in algorithm.splitlines()])
        report["input_sha256"] = {"sender": hashlib.sha256(sender).hexdigest(),
                                  "receiver": hashlib.sha256(receiver).hexdigest(),
                                  "algorithm": hashlib.sha256(algorithm).hexdigest()}
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, "算法记录对照失败：{}\n".format(exc))
    print(json.dumps({"status": report["status"], "sent": report["sent"], "processed": report["processed"],
                      "report": str(args.output)}, ensure_ascii=False))
    return 0 if report["status"] == "OBSERVED_RECORDS_MATCH" else 1


if __name__ == "__main__":
    raise SystemExit(main())
