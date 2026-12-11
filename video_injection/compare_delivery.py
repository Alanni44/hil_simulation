"""对照发送事件与目标接收字节确认，不推断算法或模型是否使用图像。"""

from collections import Counter
from .playback_completeness import recorded_file_playback


def live_frame_accounting(events):
    """汇总已记录的选帧事件；不能由此推断源头或尾部的完整性。"""
    reasons = Counter(event.get("reason", "UNKNOWN") for event in events if event["kind"] == "FRAME_DROPPED")
    sent = [event for event in events if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    return {"selection_drop_reasons": dict(reasons),
            "gated_frames": sum(event["kind"] == "LIVE_FRAME_GATED" for event in events),
            "recorded_skipped_target_slots": (sum(event["skipped_slots"] for event in sent)
                                               if sent and all("skipped_slots" in event for event in sent) else None),
            "scope": "RECORDED_EVENTS_ONLY"}


def compare_delivery(sender, receiver):
    source_format = sender.get("format")
    if source_format not in ("HIL_VIDEO_SOFTWARE_RUN_V1", "HIL_VIDEO_LIVE_SOFTWARE_RUN_V1"):
        raise ValueError("不支持的发送报告格式")
    if receiver.get("format") != "HIL_VIDEO_TARGET_RECEIVER_V1":
        raise ValueError("需要目标接收报告")
    is_file = source_format == "HIL_VIDEO_SOFTWARE_RUN_V1"
    run_id = sender["policy"]["run_id"] if is_file else sender["run_id"]
    if receiver["run_id"] != run_id:
        raise ValueError("发送和接收报告的试验 ID 不一致")
    events = [event for event in sender["events"] if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    sent = Counter((event["sei_json_sha256"], event["frame_index"],
                    (event["due_step"] * 90) & 0xffffffff if is_file else event["rtp_timestamp"])
                   for event in events)
    acknowledged = Counter((frame["sei_json_sha256"], frame["frame_index"], frame["rtp_timestamp"])
                           for frame in receiver["frames"] if frame["status"] == "PEER_BYTES_ACKNOWLEDGED")
    failures = sum(frame["status"] != "PEER_BYTES_ACKNOWLEDGED" for frame in receiver["frames"])
    partial = sum(event["kind"] in ("LOCAL_UDP_PARTIAL_SEND", "NETWORK_UDP_PARTIAL_SEND") for event in sender["events"])
    misses = (sender["summary"]["frames_late_dropped"] + sender["summary"]["frames_not_ready"] +
              sender["summary"].get("frames_suppressed_at_fault", 0)) if is_file else 0
    source_dropped = sum(event["kind"] == "FRAME_DROPPED" for event in sender["events"]) if not is_file else 0
    source = receiver["rtp_source"]
    ssrc_match = bool(events and source and all(event["rtp_ssrc"] == source["ssrc"] for event in events))
    matched = (bool(events) and sent == acknowledged and ssrc_match and not failures and not partial and not misses
               and receiver["dropped_frames"] == 0 and sender["state"] != "FAULT")
    return {"format": "HIL_VIDEO_DELIVERY_COMPARISON_V1", "run_id": run_id,
            "sent": len(events), "receiver_acknowledged": sum(acknowledged.values()),
            "matched": sum((sent & acknowledged).values()), "sender_unmatched": sum((sent - acknowledged).values()),
            "receiver_unmatched": sum((acknowledged - sent).values()), "ssrc_match": ssrc_match,
            "sender_late_or_not_ready": misses, "sender_partial_sends": partial,
            "source_frames_dropped": source_dropped,
            "live_frame_accounting": None if is_file else live_frame_accounting(sender["events"]),
            "receiver_dropped_frames": receiver["dropped_frames"], "receiver_delivery_failures": failures,
            "status": "OBSERVED_DELIVERY_RECORDS_MATCH" if matched else "INCOMPLETE_OR_MISMATCH",
            "source_playback_completeness": recorded_file_playback(sender) if is_file else "NOT_VERIFIED", "algorithm_consumption": "NOT_VERIFIED",
            "model_application": "NOT_VERIFIED", "time_synchronization": "NOT_VERIFIED",
            "hardware_sync": "NOT_VERIFIED", "report_authenticity": "NOT_VERIFIED"}
