#!/usr/bin/env python3
"""只读采集图像注入机软件环境；不操作设备，不代表硬件验收。"""

import ctypes
import json
import os
import platform
import re
import shutil
import subprocess
import sys


def command(arguments):
    try:
        result = subprocess.run(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=10)
        return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr.strip()}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"exit_code": None, "stdout": "", "stderr": str(exc)}


def library_available(name):
    try:
        ctypes.CDLL(name)
        return True
    except OSError:
        return False


def read_sysfs(path):
    try:
        with open(path, encoding="utf-8") as source:
            return source.read().strip()
    except (OSError, UnicodeError):
        return None


def interface_details(names):
    result = []
    for name in names:
        directory = os.path.join("/sys/class/net", name)
        result.append({"name": name, "operstate": read_sysfs(os.path.join(directory, "operstate")),
                       "carrier": read_sysfs(os.path.join(directory, "carrier")),
                       "speed_mbps": read_sysfs(os.path.join(directory, "speed")),
                       "duplex": read_sysfs(os.path.join(directory, "duplex")),
                       "mtu": read_sysfs(os.path.join(directory, "mtu"))})
    return result


def pnp_serial_candidates():
    root = "/sys/bus/pnp/devices"
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    result = []
    for name in names:
        directory = os.path.join(root, name)
        ids = (read_sysfs(os.path.join(directory, "id")) or "").splitlines()
        if not any(item in ("PNP0500", "PNP0501") for item in ids):
            continue
        try:
            ttys = sorted(os.listdir(os.path.join(directory, "tty")))
        except OSError:
            ttys = []
        driver_path = os.path.join(directory, "driver")
        result.append({"pnp_device": name, "ids": ids, "tty_devices": ["/dev/" + tty for tty in ttys],
                       "driver": os.path.basename(os.path.realpath(driver_path)) if os.path.islink(driver_path) else None,
                       "resources": read_sysfs(os.path.join(directory, "resources"))})
    return result


def main():
    release = {}
    try:
        with open("/etc/os-release", encoding="utf-8") as source:
            for line in source:
                key, sep, value = line.strip().partition("=")
                if sep and key in ("ID", "VERSION_ID", "PRETTY_NAME"):
                    release[key] = value.strip("\"'")
    except OSError:
        pass
    try:
        import sqlite3
        sqlite = sqlite3.sqlite_version
    except ImportError:
        sqlite = None
    try:
        sendmmsg = hasattr(ctypes.CDLL(None), "sendmmsg")
    except OSError:
        sendmmsg = False
    ffmpeg = command(["/usr/bin/ffmpeg", "-version"])
    ffprobe = command(["/usr/bin/ffprobe", "-version"])
    encoders = command(["/usr/bin/ffmpeg", "-hide_banner", "-encoders"])
    libx264 = encoders["exit_code"] == 0 and bool(re.search(r"^\s*V\S*\s+libx264\s", encoders["stdout"], re.M))
    try:
        interfaces = sorted(os.listdir("/sys/class/net"))
    except OSError:
        interfaces = []
    lspci = shutil.which("lspci")
    pci = command([lspci, "-nn"]) if lspci else {"exit_code": None, "stdout": "", "stderr": "未安装 lspci"}
    requirements = {"linux": sys.platform.startswith("linux"), "python_3_10_or_newer": sys.version_info >= (3, 10),
                    "sqlite3": sqlite is not None, "ffmpeg_fixed_path": ffmpeg["exit_code"] == 0,
                    "ffprobe_fixed_path": ffprobe["exit_code"] == 0, "libx264_encoder": libx264,
                    "sendmmsg": sendmmsg}
    report = {"format": "HIL_VIDEO_TARGET_PREFLIGHT_V1", "machine": platform.machine(),
              "os_release": release, "kernel": platform.release(),
              "python": {"version": platform.python_version(), "executable": sys.executable},
              "sqlite_version": sqlite,
              "ffmpeg_version": ffmpeg["stdout"].splitlines()[0] if ffmpeg["stdout"] else None,
              "ffprobe_version": ffprobe["stdout"].splitlines()[0] if ffprobe["stdout"] else None,
              "libx264": libx264, "sendmmsg": sendmmsg,
              "optional_native_decoder_libraries_loadable": {
                  "libavcodec.so.57": library_available("libavcodec.so.57"),
                  "libavutil.so.55": library_available("libavutil.so.55")},
              "network_interfaces": interfaces, "pci_devices": pci["stdout"].splitlines(),
              "network_interface_details": interface_details(interfaces), "pnp_serial_candidates": pnp_serial_candidates(),
              "pci_error": pci["stderr"] if pci["exit_code"] != 0 else None,
              "basic_requirements": requirements,
              "basic_status": "CHECKS_PASSED" if all(requirements.values()) else "REQUIRES_ATTENTION",
              "limits": ["只检查执行本脚本的 Python；机器上可能还有其他版本。",
                         "未验证程序和依赖的目标架构、版本兼容性或端到端运行。",
                         "未打开同步板卡、串口或网口，未检查同步板卡驱动与编程接口。",
                         "PnP 串口节点及链路协商信息不能证明物理接线、电气标准、同步模式或实际吞吐。",
                         "未发送数据，未验证双网口、同步精度、实时性或目标算法消费。"]}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
