"""根据文件源发送报告判断记录中的回放完整性。"""


def recorded_file_playback(sender):
    """仅判断发送方自报的文件帧覆盖，不认证报告或目标消费。"""
    count = sender.get("source_frame_count")
    policy = sender.get("policy", {})
    if type(count) is not int or count <= 0 or policy.get("loop") is not False:
        return "NOT_VERIFIED"
    events = sender["events"]
    sent = [event for event in events if event["kind"] in ("LOCAL_UDP_SENT", "NETWORK_UDP_SENT")]
    summary = sender["summary"]
    complete = (sender["state"] == "COMPLETED" and len(sent) == count
                and summary["frames_sent"] == count and not summary["frames_late_dropped"]
                and not summary["frames_not_ready"] and not summary.get("frames_suppressed_at_fault", 0)
                and not any(event["kind"] in ("LOCAL_UDP_PARTIAL_SEND", "NETWORK_UDP_PARTIAL_SEND")
                            for event in events)
                and all(event["frame_index"] == index and event["cycle"] == 0
                        for index, event in enumerate(sent)))
    return "RECORDED_COMPLETE" if complete else "RECORDED_INCOMPLETE"
