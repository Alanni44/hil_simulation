"""真实编码和 UDP 回环验证；不作为实体接口或实时性证据。"""

import socket
import errno
import struct
import subprocess
import tempfile
from pathlib import Path
import unittest

from video_injection.encode import encode_h264_frame
from video_injection.continuous_encoder import ContinuousH264Encoder, VideoEncoderError
from video_injection.decode import DecodedFrame
from video_injection.playback import VideoPlayback
from video_injection.resources import inspect_mp4
from video_injection.rtp import H264RtpPacketizer, RtpSendError, RtpUdpSender
from video_injection.rtp_probe import RtpFrameTracker, received_completely, reassemble_h264, rtp_packets_sha256


class VideoRtpTests(unittest.TestCase):
    def test_udp_sender_binds_explicit_loopback_interface(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(2)
            with RtpUdpSender(receiver.getsockname(), bind=("127.0.0.1", 0), interface="lo") as sender:
                self.assertEqual(sender.interface, "lo")
                self.assertEqual(sender._socket.getsockopt(socket.IPPROTO_IP, 50, 4),
                                 struct.pack("!I", socket.if_nametoindex("lo")))
                self.assertEqual(sender.send((b"video-interface-test",)), 20)
                data, source = receiver.recvfrom(2048)
                self.assertEqual(data, b"video-interface-test")
                self.assertEqual(source, sender.local_address)
        with self.assertRaises(OSError):
            RtpUdpSender(("127.0.0.1", 12345), interface="no-such-video-interface")
        with self.assertRaises(ValueError):
            RtpUdpSender(("239.1.2.3", 12345), interface="lo")

    def test_high_texture_video_encodes_receives_and_decodes(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "textured.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=1280x720:rate=30", "-vf", "noise=alls=20:allf=t",
                            "-frames:v", "8", "-c:v", "libx264", "-preset", "ultrafast",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            received = []
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(5)
                with VideoPlayback(inspect_mp4(source)) as playback, ContinuousH264Encoder(intra_only=True) as encoder, \
                        RtpUdpSender(receiver.getsockname(), bind=("127.0.0.1", 0)) as sender:
                    playback.start(1000)
                    for index in range(8):
                        step = 1000 + (index * 1000 + 15) // 30
                        frame = playback.advance(step, wait_timeout=5)
                        packets = encoder.encode(frame.frame, model_step=step)
                        self.assertTrue(all(len(packet) <= 1200 for packet in packets))
                        sender.send(packets)
                        frame_packets = [receiver.recv(2048) for _ in packets]
                        self.assertEqual(frame_packets, list(packets))
                        received.extend(frame_packets)
            decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                      "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                     input=reassemble_h264(received), capture_output=True, check=True, timeout=30)
            self.assertEqual(len(decoded.stdout), 8 * 1280 * 720 * 3 // 2)

    def test_udp_batch_propagates_actual_datagram_error(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            with RtpUdpSender(receiver.getsockname(), bind=("127.0.0.1", 0)) as sender:
                self.assertEqual(sender.send(()), 0)
                with self.assertRaises(RtpSendError) as error:
                    sender.send((b"x" * 65508,))
                self.assertEqual(error.exception.errno, errno.EMSGSIZE)
                self.assertEqual((error.exception.packets_sent, error.exception.bytes_sent), (0, 0))
                receiver.settimeout(2)
                with self.assertRaises(RtpSendError) as partial:
                    sender.send((b"first", b"x" * 65508))
                self.assertEqual(partial.exception.errno, errno.EMSGSIZE)
                self.assertEqual((partial.exception.packets_sent, partial.exception.bytes_sent), (1, 5))
                self.assertEqual(receiver.recv(2048), b"first")

    def test_udp_batch_sends_mutable_and_immutable_buffers(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(2)
            packets = [bytearray(b"mutable"), b"immutable", bytearray(b"third")]
            with RtpUdpSender(receiver.getsockname(), bind=("127.0.0.1", 0)) as sender:
                self.assertEqual(sender.send(packets), sum(map(len, packets)))
            self.assertEqual([receiver.recv(2048) for _ in packets], [bytes(packet) for packet in packets])

    def test_actual_h264_udp_loopback_decodes_and_retains_model_time(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:size=64x64:rate=30", "-frames:v", "1", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            with VideoPlayback(inspect_mp4(source)) as playback:
                playback.start(1000)
                scheduled = playback.advance(1000, wait_timeout=5)
                self.assertEqual(scheduled.decision.due_step, 1000)
                self.assertEqual(scheduled.frame.frame_index, 0)
                access_unit = encode_h264_frame(scheduled.frame)
            packetizer = H264RtpPacketizer(ssrc=123, sequence=65534, max_datagram=300)
            packets = packetizer.packetize(access_unit, model_step=scheduled.decision.due_step)
            self.assertGreater(len(packets), 2)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(3)
                with RtpUdpSender(receiver.getsockname(), bind=("127.0.0.1", 0)) as sender:
                    self.assertEqual(sender.send(packets), sum(map(len, packets)))
                    received = [receiver.recv(2048) for _ in packets]
            self.assertEqual(received, list(packets))
            self.assertEqual([struct.unpack_from("!H", p, 2)[0] for p in received[:3]], [65534, 65535, 0])
            self.assertTrue(all(struct.unpack_from("!I", p, 4)[0] == 90000 for p in received))
            self.assertTrue(all(len(p) <= 300 for p in received))
            self.assertEqual([bool(p[1] & 0x80) for p in received], [False] * (len(received) - 1) + [True])

            sent = {"first_sequence": 65534, "last_sequence": (65534 + len(packets) - 1) & 0xffff,
                    "packets": len(packets)}
            for missing in (None, 0, len(packets) // 2, len(packets) - 1):
                tracker = RtpFrameTracker()
                selected = [packet for index, packet in enumerate(packets) if index != missing]
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind(("127.0.0.1", 0))
                    probe.settimeout(3)
                    with RtpUdpSender(probe.getsockname(), bind=("127.0.0.1", 0)) as sender:
                        sender.send(selected)
                        for _ in selected:
                            tracker.feed(probe.recv(2048), 1)
                tracker.finish()
                self.assertEqual(len(tracker.frames), 1)
                self.assertEqual(received_completely(sent, tracker.frames[0]), missing is None)

            changed = list(packets)
            changed[0] = changed[0][:-1] + bytes([changed[0][-1] ^ 1])
            tracker = RtpFrameTracker()
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", 0))
                probe.settimeout(3)
                with RtpUdpSender(probe.getsockname(), bind=("127.0.0.1", 0)) as sender:
                    sender.send(changed)
                    for _ in changed:
                        tracker.feed(probe.recv(2048), 1)
            tracker.finish()
            self.assertTrue(received_completely(sent, tracker.frames[0]))
            self.assertEqual(tracker.frames[0]["rtp_datagrams_sha256"], rtp_packets_sha256(changed))
            self.assertNotEqual(tracker.frames[0]["rtp_datagrams_sha256"], rtp_packets_sha256(packets))

            annex_b = reassemble_h264(received)
            decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                      "-frames:v", "1", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                     input=bytes(annex_b), capture_output=True, check=True, timeout=20)
            self.assertEqual(len(decoded.stdout), 1280 * 720 * 3 // 2)
            next_frame = packetizer.packetize(access_unit, model_step=1067)
            self.assertEqual(struct.unpack_from("!I", next_frame[0], 4)[0] - 90000, 6030)

    def test_invalid_access_unit_is_rejected_before_sequence_changes(self):
        packetizer = H264RtpPacketizer(ssrc=1, sequence=7)
        with self.assertRaises(ValueError):
            packetizer.packetize(b"bad", model_step=0)
        self.assertEqual(packetizer.sequence, 7)

    def test_failed_continuous_encoder_rejects_further_frames(self):
        pixels = bytes(1280 * 720 * 3 // 2)
        frame = DecodedFrame("", 0, 0, 1280, 720, "yuv420p", "", pixels)
        with ContinuousH264Encoder(ffmpeg=Path("/bin/false"), timeout=2) as encoder:
            with self.assertRaises(VideoEncoderError):
                encoder.encode(frame, model_step=0)
            with self.assertRaises(VideoEncoderError):
                encoder.encode(frame, model_step=1)

    def test_continuous_encoder_tracks_model_steps_and_produces_decodable_stream(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.mp4"
            subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc=size=64x64:rate=30", "-frames:v", "4", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", str(source)), check=True, capture_output=True)
            received = []
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
                receiver.bind(("127.0.0.1", 0))
                receiver.settimeout(3)
                with VideoPlayback(inspect_mp4(source)) as playback, ContinuousH264Encoder() as encoder, \
                        RtpUdpSender(receiver.getsockname(), bind=("127.0.0.1", 0)) as sender:
                    playback.start(1000)
                    for step in (1000, 1033, 1100):
                        selected = playback.advance(step, wait_timeout=5)
                        packets = encoder.encode(selected.frame, model_step=selected.decision.due_step)
                        sender.send(packets)
                        frame_packets = [receiver.recv(2048) for _ in packets]
                        self.assertEqual(frame_packets, list(packets))
                        self.assertTrue(all(struct.unpack_from("!I", p, 4)[0] == step * 90 for p in packets))
                        received.extend(frame_packets)
                    self.assertEqual(playback.scheduler.dropped_frames, 1)
                    with self.assertRaises(ValueError):
                        encoder.encode(selected.frame, model_step=1100)

            annex_b = reassemble_h264(received)
            decoded = subprocess.run(("/usr/bin/ffmpeg", "-v", "error", "-xerror", "-f", "h264", "-i", "pipe:0",
                                      "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"),
                                     input=bytes(annex_b), capture_output=True, check=True, timeout=20)
            self.assertEqual(len(decoded.stdout), 3 * 1280 * 720 * 3 // 2)


if __name__ == "__main__":
    unittest.main()
