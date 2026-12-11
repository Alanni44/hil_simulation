"""将裸 H.264/H.265 码流按显式帧率离线导入为可登记的视频。"""

import argparse
from dataclasses import replace
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import subprocess

from .malware import ClamAVScanner
from .resources import VideoResourceError, inspect_mp4, missing_video_error


def import_elementary(source, output, manifest_path, *, codec, fps, scanner=None):
    source, output, manifest_path = Path(source), Path(output), Path(manifest_path)
    if output.suffix.lower() != '.mp4' or manifest_path.suffix.lower() != '.json':
        raise ValueError('输出必须是 .mp4，来源记录必须是 .json')
    if output.exists() or manifest_path.exists():
        raise ValueError('输出或来源记录已存在，请选择新路径')
    if codec not in ('h264', 'hevc'):
        raise ValueError('裸码流编码必须为 h264 或 hevc')
    try:
        fps = Fraction(fps)
    except (ValueError, ZeroDivisionError):
        raise ValueError('帧率须为整数或分数') from None
    if not 1 <= fps <= 120:
        raise ValueError('帧率须为 1 至 120 fps')
    try:
        source = source.resolve(strict=True)
    except FileNotFoundError as exc:
        raise missing_video_error(source) from exc
    if not source.is_file():
        raise VideoResourceError('裸码流资源必须是文件')
    source_scan = None if scanner is None else scanner.scan(source)
    digest = hashlib.sha256()
    with source.open('rb') as file:
        for block in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(block)
    probe = subprocess.run(('/usr/bin/ffprobe', '-v', 'error', '-f', codec, '-count_frames', '-select_streams', 'v:0',
                            '-show_entries', 'stream=codec_name,nb_read_frames', '-of', 'json', str(source)),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    try:
        stream = json.loads(probe.stdout)['streams'][0]
        source_frames = int(stream['nb_read_frames'])
        if probe.returncode or stream['codec_name'] != codec or source_frames < 1:
            raise ValueError
    except (KeyError, IndexError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise VideoResourceError('无法读取声明编码的裸码流或码流没有有效帧') from exc
    fps_text = '{}/{}'.format(fps.numerator, fps.denominator)
    result = subprocess.run(('/usr/bin/ffmpeg', '-v', 'error', '-xerror', '-nostdin', '-n', '-f', codec,
                             '-r', fps_text, '-i', str(source), '-map', '0:v:0', '-an', '-vsync', '0',
                             '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '18', '-pix_fmt', 'yuv420p',
                             '-movflags', '+faststart', str(output)), stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise VideoResourceError('裸码流导入失败：' + result.stderr.decode('utf-8', 'replace').strip())
    output_scan = None if scanner is None else scanner.scan(output.resolve(strict=True))
    asset = inspect_mp4(output)
    if output_scan is not None:
        asset = replace(asset, malware_scan='NO_THREAT_FOUND_BY_CLAMAV', malware_scan_details=output_scan)
    if len(asset.frames) != source_frames:
        raise VideoResourceError('输出帧数与源码流解码帧数不一致')
    for frame in asset.frames:
        expected = (frame.index * 1_000_000 * fps.denominator * 2 + fps.numerator) // (2 * fps.numerator)
        if abs(frame.pts_us - expected) > 1:
            raise VideoResourceError('输出时间与声明帧率不一致')
    manifest = {'format': 'HIL_VIDEO_ELEMENTARY_IMPORT_V1',
                'source': {'path': str(source), 'sha256': digest.hexdigest(), 'size_bytes': source.stat().st_size,
                           'codec': codec, 'declared_fps': fps_text, 'frames': source_frames,
                           'malware_scan_details': source_scan},
                'output': {'path': str(asset.path), 'sha256': asset.sha256, 'frames': len(asset.frames),
                           'malware_scan_details': output_scan},
                'transform': 'DECODE_TO_H264_MP4_YUV420P_CRF18', 'lossy': True,
                'timing': 'USER_DECLARED_CONSTANT_FPS_NOT_SOURCE_TIMESTAMPS',
                'annotations': 'NOT_COPIED', 'scope': 'OFFLINE_PREPARATION_ONLY'}
    with manifest_path.open('x', encoding='utf-8') as file:
        json.dump(manifest, file, ensure_ascii=False, indent=2)
        file.write('\n')
    return manifest, asset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--codec', choices=('h264', 'hevc'), required=True)
    parser.add_argument('--fps', required=True)
    parser.add_argument('--clamav-executable')
    parser.add_argument('--clamav-db')
    args = parser.parse_args()
    if bool(args.clamav_executable) != bool(args.clamav_db):
        parser.error('必须同时指定 ClamAV 程序与病毒库')
    try:
        scanner = ClamAVScanner(args.clamav_executable, args.clamav_db) if args.clamav_executable else None
        _, asset = import_elementary(args.source, args.output, args.manifest, codec=args.codec, fps=args.fps, scanner=scanner)
    except (OSError, ValueError) as exc:
        parser.exit(1, '裸码流导入失败：{}\n'.format(exc))
    print(json.dumps({'output': str(asset.path), 'asset_sha256': asset.sha256,
                      'frames': len(asset.frames), 'manifest': str(args.manifest.resolve())}, ensure_ascii=False))


if __name__ == '__main__':
    main()
