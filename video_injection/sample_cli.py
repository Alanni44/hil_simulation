"""按需生成合成视频素材；不连接模型或实体设备。"""

import argparse
from pathlib import Path
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="新建 MP4 路径，不覆盖已有文件")
    parser.add_argument("--seconds", type=int, default=1, help="样例时长，1 至 60 秒，默认 1 秒")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".mp4":
        parser.error("输出路径必须以 .mp4 结尾")
    if not 1 <= args.seconds <= 60:
        parser.error("样例时长必须为 1 至 60 秒")
    try:
        result = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-n",
                                 "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
                                 "-t", str(args.seconds), "-an", "-c:v", "libx264", "-preset", "ultrafast",
                                 "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(args.output)),
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
    except OSError as exc:
        parser.exit(1, "无法启动样例生成程序：{}\n".format(exc))
    if result.returncode:
        parser.exit(1, "样例视频生成失败：{}\n".format(result.stderr.decode("utf-8", "replace").strip()))
    print("已生成合成样例视频：{}".format(args.output.resolve()))


if __name__ == "__main__":
    main()
