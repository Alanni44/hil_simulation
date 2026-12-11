"""验证 H.264 SEI 草案的编码边界，不替代实体接收端联调。"""

import unittest

from video_injection.sei import MAX_JSON_BYTES, _escape_rbsp, _unescape_rbsp, extract_metadata, insert_metadata


class VideoSeiTests(unittest.TestCase):
    def test_rbsp_emulation_prevention_and_extended_payload_size(self):
        raw = b"\x00\x00\x00\x00\x01\x00\x00\x02\x00\x00\x03\x00\x00\x04"
        escaped = _escape_rbsp(raw)
        self.assertNotIn(b"\x00\x00\x01", escaped)
        self.assertEqual(_unescape_rbsp(escaped), raw)
        original = b"\x00\x00\x00\x01\x65\x88\x80"
        metadata = {"schema": "HIL_VIDEO_SEI_V1", "label": "目标" * 200}
        encoded, digest = insert_metadata(original, metadata)
        self.assertEqual(extract_metadata(encoded), [{"metadata": metadata, "json_sha256": digest}])

    def test_oversize_and_missing_image_are_rejected(self):
        image = b"\x00\x00\x00\x01\x65\x88\x80"
        with self.assertRaisesRegex(ValueError, "超过 16 KiB"):
            insert_metadata(image, {"text": "x" * MAX_JSON_BYTES})
        with self.assertRaisesRegex(ValueError, "没有图像 NAL"):
            insert_metadata(b"\x00\x00\x00\x01\x67\x80", {"label": "目标"})


if __name__ == "__main__":
    unittest.main()
