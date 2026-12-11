"""只读观察 Linux 网卡链路，不配置或发送网络数据。"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import socket


def _read(path):
    try:
        return path.read_text(encoding="ascii").strip()
    except OSError:
        return None


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def observe_interface(name):
    """读取指定接口的内核快照；速率仅为驱动报告的当前值。"""
    try:
        index = socket.if_nametoindex(name)
    except OSError as exc:
        raise ValueError("网络接口不存在：{}".format(name)) from exc
    directory = Path("/sys/class/net") / name
    kind = _number(_read(directory / "type"))
    carrier_value = _number(_read(directory / "carrier"))
    carrier = bool(carrier_value) if carrier_value in (0, 1) else None
    speed = _number(_read(directory / "speed"))
    if speed is not None and speed <= 0:
        speed = None
    try:
        driver = (directory / "device" / "driver").resolve(strict=True).name
    except OSError:
        driver = None
    if kind is None:
        assessment = "TYPE_UNKNOWN"
    elif kind != 1:
        assessment = "NOT_ETHERNET"
    elif carrier is False:
        assessment = "NO_CARRIER"
    elif carrier is None or speed is None:
        assessment = "SPEED_OR_CARRIER_UNKNOWN"
    elif speed < 1000:
        assessment = "REPORTED_BELOW_1GBPS"
    else:
        assessment = "REPORTED_AT_LEAST_1GBPS"
    return {"name": name, "ifindex": index, "linux_link_type": kind,
            "operstate": _read(directory / "operstate"), "carrier": carrier,
            "reported_speed_mbps": speed, "driver": driver, "assessment": assessment}


def observe_pair(primary, secondary):
    if primary == secondary:
        raise ValueError("两条网络接口必须不同")
    return {"format": "HIL_VIDEO_LINK_OBSERVATION_V1",
            "observed_utc": datetime.now(timezone.utc).isoformat(),
            "interfaces": {"primary": observe_interface(primary), "secondary": observe_interface(secondary)},
            "scope": "READ_ONLY_LINUX_LINK_OBSERVATION", "physical_interface": "NOT_VERIFIED",
            "target_consumption": "NOT_VERIFIED", "hardware_acceptance": "NOT_VERIFIED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--primary", required=True, help="显式指定主视频网卡名称")
    parser.add_argument("--secondary", required=True, help="显式指定第二网卡名称")
    args = parser.parse_args()
    try:
        result = observe_pair(args.primary, args.secondary)
    except ValueError as exc:
        parser.exit(1, "链路观察失败：{}\n".format(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
