"""检查本地 MP4 并输出资源和视频帧索引。"""

import argparse
from dataclasses import asdict
import json

from .resources import VideoResourceError, inspect_mp4
from .decode import decode_frame


def main():
    parser = argparse.ArgumentParser(description="检查视频资源并输出帧索引")
    parser.add_argument("video", help="本地 MP4 视频路径")
    parser.add_argument("--frame", type=int, help="解码指定帧并显示输出像素哈希")
    args = parser.parse_args()
    try:
        asset = inspect_mp4(args.video)
        decoded = decode_frame(asset, args.frame) if args.frame is not None else None
    except (VideoResourceError, OSError) as exc:
        parser.exit(1, "视频资源检查失败：{}\n".format(exc))
    value = asdict(asset)
    value["path"] = str(asset.path)
    if decoded is not None:
        value["decoded_frame"] = {"frame_index": decoded.frame_index, "pts_us": decoded.pts_us,
                                  "width": decoded.width, "height": decoded.height,
                                  "pixel_format": decoded.pixel_format,
                                  "pixels_sha256": decoded.pixels_sha256}
    print(json.dumps(value, ensure_ascii=False))


if __name__ == "__main__":
    main()
