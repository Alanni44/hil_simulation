"""结果通道使用真实 TCP 和接收方确认。"""

import socket
import threading
import unittest

from video_injection.result_channel import acknowledge_result, deliver_result, receive_result


class ResultChannelTests(unittest.TestCase):
    def test_rejects_acknowledgement_for_another_frame(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        record = {"format": "HIL_VIDEO_ALGORITHM_RESULT_V1", "run_id": "R1", "frame_index": 3,
                  "sei_json_sha256": "a" * 64, "processor_result": {"value": 1}}
        def respond():
            connection, _ = server.accept()
            with connection:
                received = receive_result(connection)
                received["frame_index"] += 1
                acknowledge_result(connection, received)
        thread = threading.Thread(target=respond, daemon=True)
        thread.start()
        try:
            with self.assertRaisesRegex(ValueError, "不匹配"):
                deliver_result(record, server.getsockname()[1])
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
