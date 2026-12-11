"""使用实际 H.264/H.265 编码与解码检查离线导入。"""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from video_injection.elementary_import_cli import import_elementary


class ElementaryImportTests(unittest.TestCase):
    def test_real_h264_and_h265_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for codec, encoder in (('h264', 'libx264'), ('hevc', 'libx265')):
                with self.subTest(codec=codec):
                    source, output, manifest = root / (codec + '.bin'), root / (codec + '.mp4'), root / (codec + '.json')
                    command = ['/usr/bin/ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                               'testsrc2=size=128x96:rate=25', '-frames:v', '4', '-c:v', encoder]
                    if codec == 'hevc':
                        command += ['-x265-params', 'pools=1:frame-threads=1:log-level=error']
                    command += ['-f', codec, str(source)]
                    subprocess.run(command, capture_output=True, check=True, timeout=20)
                    original = source.read_bytes()
                    record, asset = import_elementary(source, output, manifest, codec=codec, fps='25')
                    self.assertEqual(source.read_bytes(), original)
                    self.assertEqual(len(asset.frames), 4)
                    self.assertEqual([frame.pts_us for frame in asset.frames], [0, 40000, 80000, 120000])
                    self.assertEqual(record['source']['codec'], codec)
                    self.assertEqual(json.loads(manifest.read_text())['timing'], 'USER_DECLARED_CONSTANT_FPS_NOT_SOURCE_TIMESTAMPS')
                    with self.assertRaisesRegex(ValueError, '已存在'):
                        import_elementary(source, output, manifest, codec=codec, fps='25')


if __name__ == '__main__':
    unittest.main()
