"""离线确定原视频目标框到注入图像的坐标映射。"""

import json
import re
import subprocess


def inspect_geometry(asset):
    """探测实际 FFmpeg 缩放/补边；不支持旋转或中途改变尺寸的视频。"""
    try:
        return _inspect_geometry(asset)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        return {"status": "UNAVAILABLE_PROBE"}


def _inspect_geometry(asset):
    probe = subprocess.run(("/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams",
                            "-of", "json", str(asset.path)), capture_output=True, check=True, timeout=120)
    stream = json.loads(probe.stdout)["streams"][0]
    rotations = [stream.get("tags", {}).get("rotate", 0)] + [entry.get("rotation", 0)
                    for entry in stream.get("side_data_list", [])]
    if any(float(value) % 360 != 0 for value in rotations):
        return {"status": "UNAVAILABLE_ROTATION"}
    probe = subprocess.run(("/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
                            "-show_entries", "frame=width,height", "-of", "json", str(asset.path)),
                           capture_output=True, check=True, timeout=120)
    frames = json.loads(probe.stdout)["frames"]
    if len(frames) != len(asset.frames) or any((frame.get("width"), frame.get("height")) != (asset.width, asset.height)
                                                for frame in frames):
        return {"status": "UNAVAILABLE_VARIABLE_DIMENSIONS"}
    result = subprocess.run(("/usr/bin/ffmpeg", "-hide_banner", "-v", "verbose", "-nostdin", "-i", str(asset.path),
                             "-map", "0:v:0", "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,"
                             "pad=1280:720:(ow-iw)/2:(oh-ih)/2,format=yuv420p", "-frames:v", "1",
                             "-f", "null", "-"), capture_output=True, check=True, timeout=120)
    log = result.stderr.decode("utf-8", "replace")
    scale = re.search(r"\[Parsed_scale_\d+ @ [^]]+\] w:(\d+) h:(\d+) [^\n]*? -> w:(\d+) h:(\d+)", log)
    pad = re.search(r"\[Parsed_pad_\d+ @ [^]]+\] w:(\d+) h:(\d+) -> w:1280 h:720 x:(\d+) y:(\d+)", log)
    if not scale or not pad:
        return {"status": "UNAVAILABLE_FILTER_GEOMETRY"}
    input_width, input_height, scaled_width, scaled_height = map(int, scale.groups())
    pad_width, pad_height, offset_x, offset_y = map(int, pad.groups())
    if ((input_width, input_height) != (asset.width, asset.height)
            or (pad_width, pad_height) != (scaled_width, scaled_height)):
        return {"status": "UNAVAILABLE_FILTER_GEOMETRY"}
    return {"status": "MAPPED", "source_width": input_width, "source_height": input_height,
            "scaled_width": scaled_width, "scaled_height": scaled_height, "offset_x": offset_x, "offset_y": offset_y,
            "output_width": 1280, "output_height": 720}


def output_box(box, geometry):
    """输出包住原框的整数像素矩形；边界使用下取整/上取整。"""
    width, height = geometry["source_width"], geometry["source_height"]
    sx, sy = geometry["scaled_width"], geometry["scaled_height"]
    left = geometry["offset_x"] + box["x"] * sx // width
    top = geometry["offset_y"] + box["y"] * sy // height
    right = geometry["offset_x"] + ((box["x"] + box["width"]) * sx + width - 1) // width
    bottom = geometry["offset_y"] + ((box["y"] + box["height"]) * sy + height - 1) // height
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}
