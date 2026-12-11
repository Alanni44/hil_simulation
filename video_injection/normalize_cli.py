"""将本地视频离线转换为新资源，并记录输入输出的哈希。"""

import argparse
from fractions import Fraction
import json
from pathlib import Path
import subprocess

from .resources import VideoResourceError, assess_30fps_steps, inspect_mp4


def parse_fps(value):
    try:
        fps = Fraction(value)
    except (ValueError, ZeroDivisionError):
        raise ValueError("目标帧率须为整数或分数") from None
    if not 1 <= fps <= 120:
        raise ValueError("目标帧率须为 1 至 120 fps")
    return fps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="已有 MP4 视频")
    parser.add_argument("output", type=Path, help="新 MP4 文件，不覆盖已有文件")
    parser.add_argument("--manifest", type=Path, required=True, help="新建来源记录 JSON，不覆盖已有文件")
    parser.add_argument("--fps", default="30", help="目标帧率，1–120 的整数或分数，默认 30")
    parser.add_argument("--width", type=int, default=1280, help="预处理输出宽度，偶数像素，默认 1280")
    parser.add_argument("--height", type=int, default=720, help="预处理输出高度，偶数像素，默认 720")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".mp4" or args.manifest.suffix.lower() != ".json":
        parser.error("输出必须是 .mp4，来源记录必须是 .json")
    if args.output.exists() or args.manifest.exists():
        parser.error("输出或来源记录已存在，请选择新路径")
    if not all(2 <= value <= 8192 and value % 2 == 0 for value in (args.width, args.height)):
        parser.error("输出宽高须为 2 至 8192 的偶数")
    try:
        fps = parse_fps(args.fps)
        fps_text = "{}/{}".format(fps.numerator, fps.denominator)
        source = inspect_mp4(args.source)
        result = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-nostdin", "-n",
                                 "-i", str(source.path), "-map", "0:v:0", "-an", "-vf",
                                 "fps={},scale={}:{}:force_original_aspect_ratio=decrease,".format(fps_text, args.width, args.height)
                                 + "pad={}:{}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p".format(args.width, args.height),
                                 "-c:v", "libx264", "-preset", "ultrafast", "-movflags", "+faststart",
                                 str(args.output)), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False)
        if result.returncode:
            raise VideoResourceError("转换失败：" + result.stderr.decode("utf-8", "replace").strip())
        output = inspect_mp4(args.output)
        if (output.width, output.height) != (args.width, args.height):
            raise VideoResourceError("输出分辨率与所选分辨率不一致")
        check = assess_30fps_steps(output)
        for index, frame in enumerate(output.frames):
            numerator = index * 1_000_000 * fps.denominator
            expected_pts = (numerator * 2 + fps.numerator) // (2 * fps.numerator)
            if abs(frame.pts_us - expected_pts) > 1:
                raise VideoResourceError("转换后帧时间与目标帧率不一致")
        manifest = {"format": "HIL_VIDEO_NORMALIZATION_V1",
                    "source": {"path": str(source.path), "sha256": source.sha256, "frames": len(source.frames)},
                    "output": {"path": str(output.path), "sha256": output.sha256, "frames": len(output.frames),
                               "source_30fps_step_check": check},
                    "transform": ("FPS_30_SCALE_PAD_1280X720_YUV420P_H264" if fps == 30 and (args.width, args.height) == (1280, 720)
                                  else "FPS_ADJUST_SCALE_PAD_{}X{}_YUV420P_H264".format(args.width, args.height)),
                    "target_fps": fps_text,
                    "target_width": args.width, "target_height": args.height,
                    "frame_mapping": "NOT_RECORDED", "annotations": "NOT_COPIED",
                    "scope": "OFFLINE_PREPARATION_ONLY"}
        with args.manifest.open("x", encoding="utf-8") as file:
            json.dump(manifest, file, ensure_ascii=False, indent=2)
            file.write("\n")
    except (OSError, ValueError, VideoResourceError) as exc:
        parser.exit(1, "视频离线转换失败：{}\n".format(exc))
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
