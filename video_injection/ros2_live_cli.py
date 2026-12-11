"""ROS 2 虚拟摄像机视频联调；不认证模型时钟或实体同步。"""

import argparse
import json
from pathlib import Path
import sys

from .live_software_run import SoftwareLiveVideoRun
from .live_worker import LiveVideoWorker
from .external_trigger import ExternalTriggerServer
from .live_odometry import OdometryCache, OdometryObservation


def _time_ns(stamp):
    if not 0 <= stamp.nanosec < 1_000_000_000 or stamp.sec < 0:
        raise ValueError("ROS 仿真时间无效")
    return stamp.sec * 1_000_000_000 + stamp.nanosec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-topic", required=True, help="sensor_msgs/Image 图像话题")
    parser.add_argument("--clock-topic", default="/clock", help="rosgraph_msgs/Clock 仿真时钟话题")
    parser.add_argument("--state-topic", required=True, help="std_msgs/String 模型代次和运行状态 JSON 话题")
    parser.add_argument("--odometry-topic", help="可选 nav_msgs/Odometry 状态话题")
    parser.add_argument("--odometry-max-age-ms", type=int, default=0, help="图像前状态允许的最大年龄，默认 0 只匹配同时间")
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--fps", type=int, default=30, help="目标帧率，1–120 的整数，默认 30")
    parser.add_argument("--port", required=True, type=int, help="RTP 接收端口")
    parser.add_argument("--network-destination", help="现场联调目标 IPv4")
    parser.add_argument("--network-source", help="现场联调本机源 IPv4")
    parser.add_argument("--output-interface", help="现场联调出口网卡")
    parser.add_argument("--backup-destination", help="备用视频目标 IPv4")
    parser.add_argument("--backup-port", type=int, help="备用视频目标 UDP 端口")
    parser.add_argument("--backup-source", help="备用网卡本机源 IPv4")
    parser.add_argument("--backup-interface", help="备用视频出口网卡")
    parser.add_argument("--report", required=True, type=Path, help="新建报告文件，不覆盖")
    parser.add_argument("--trigger-bind", help="显式启用实时源外部触发的 IPv4 监听地址")
    parser.add_argument("--trigger-port", type=int, help="触发端口；0 表示自动选择")
    parser.add_argument("--trigger-key", type=Path, help="至少 32 字节的共享密钥文件")
    parser.add_argument("--trigger-client", help="允许的客户端身份")
    parser.add_argument("--trigger-kind", choices=("MANUAL", "EVENT"), help="实时源外部触发类型")
    parser.add_argument("--trigger-value", help="EVENT 类型所需的事件名称")
    parser.add_argument("--trigger-transport", choices=("udp", "tcp"), default="udp")
    args = parser.parse_args()
    if not 1 <= args.fps <= 120:
        parser.error("目标帧率须为 1–120 的整数")
    network_options = (args.network_destination, args.network_source, args.output_interface)
    if any(value is not None for value in network_options) and any(value is None for value in network_options):
        parser.error("现场联调须同时指定目标地址、源地址和出口网卡")
    backup_options = (args.backup_destination, args.backup_port, args.backup_source, args.backup_interface)
    if any(value is not None for value in backup_options) and (any(value is None for value in backup_options)
                                                                or args.network_destination is None):
        parser.error("主备联调须完整指定两路地址、端口和网卡")
    if args.report.exists():
        parser.error("报告已存在，请指定新路径")
    if not 0 <= args.odometry_max_age_ms <= 1000 or (args.odometry_topic is None and args.odometry_max_age_ms):
        parser.error("里程计最大年龄须为 0–1000 毫秒且配置状态话题")
    trigger_options = (args.trigger_bind, args.trigger_port, args.trigger_key, args.trigger_client, args.trigger_kind)
    if any(value is not None for value in trigger_options) and any(value is None for value in trigger_options):
        parser.error("外部触发需要监听地址、端口、密钥、客户端和触发类型")
    if args.trigger_port is not None and not 0 <= args.trigger_port <= 65535:
        parser.error("外部触发端口无效")
    if ((args.trigger_kind == "EVENT" and (args.trigger_value is None or not args.trigger_value.strip()))
            or (args.trigger_kind != "EVENT" and args.trigger_value is not None)):
        parser.error("仅 EVENT 触发需要事件名称")
    try:
        import cv2
        from cv_bridge import CvBridge
        import rclpy
        from rclpy.node import Node
        from rclpy.qos import qos_profile_sensor_data
        from rosgraph_msgs.msg import Clock
        from sensor_msgs.msg import Image
        from std_msgs.msg import String
        if args.odometry_topic is not None:
            from nav_msgs.msg import Odometry
    except ImportError as exc:
        parser.exit(1, "ROS 2 适配依赖未就绪：{}；需要 rclpy、消息包、cv_bridge 和 OpenCV\n".format(exc))

    class CameraNode(Node):
        def __init__(self, worker):
            super().__init__("hil_video_ros2_source")
            self.worker = worker
            self.clock_ns = None
            self.epoch = None
            self.model_state = None
            self.frame_index = 0
            self.failure = None
            self.odometry = (OdometryCache(max_age_ns=args.odometry_max_age_ms * 1_000_000)
                             if args.odometry_topic is not None else None)
            self.create_subscription(Clock, args.clock_topic, self.on_clock, qos_profile_sensor_data)
            self.create_subscription(Image, args.image_topic, self.on_image, qos_profile_sensor_data)
            self.create_subscription(String, args.state_topic, self.on_state, 10)
            if self.odometry is not None:
                self.create_subscription(Odometry, args.odometry_topic, self.on_odometry, qos_profile_sensor_data)

        def fail(self, exc):
            self.failure = str(exc)
            self.worker.abort("ROS 2 输入失败：" + self.failure)
            self.get_logger().error(self.failure)

        def on_clock(self, message):
            try:
                self.clock_ns = _time_ns(message.clock)
                if self.model_state is not None:
                    self.worker.clock(self.epoch, self.clock_ns, self.model_state)
            except (ValueError, RuntimeError) as exc:
                self.fail(exc)

        def on_state(self, message):
            try:
                value = json.loads(message.data)
                if (type(value) is not dict or set(value) != {"epoch", "state"}
                        or type(value["epoch"]) is not int or value["epoch"] < 0
                        or value["state"] not in ("RUNNING", "PAUSED", "STOPPED")):
                    raise ValueError("模型状态需要非负整数 epoch 和 RUNNING/PAUSED/STOPPED")
                if self.epoch is not None and value["epoch"] < self.epoch:
                    raise ValueError("模型代次回退，须重新建立实时源")
                if self.epoch is not None and value["epoch"] > self.epoch:
                    self.worker.invalidate_clock()
                    self.clock_ns = None
                    self.frame_index = 0
                    if self.odometry is not None:
                        self.odometry = OdometryCache(max_age_ns=args.odometry_max_age_ms * 1_000_000)
                self.epoch, self.model_state = value["epoch"], value["state"]
                if self.model_state == "STOPPED" and self.clock_ns is None:
                    self.worker.request_stop()
                elif self.clock_ns is not None:
                    self.worker.clock(self.epoch, self.clock_ns, self.model_state)
            except (ValueError, RuntimeError) as exc:
                self.fail(exc)

        def on_image(self, message):
            if self.model_state != "RUNNING" or self.clock_ns is None:
                return
            try:
                frame_ns = _time_ns(message.header.stamp)
                if (message.width, message.height) != (1280, 720):
                    raise ValueError("ROS 摄像机图像必须为 1280×720")
                odometry = self.odometry.match(self.epoch, frame_ns) if self.odometry is not None else None
                status = ("NOT_CONFIGURED" if self.odometry is None else "MATCHED" if odometry else "NOT_MATCHED")
                self.worker.frame(self.epoch, self.frame_index, frame_ns, message,
                                  odometry=odometry, odometry_status=status)
                self.frame_index += 1
            except (ValueError, RuntimeError) as exc:
                self.fail(exc)

        def on_odometry(self, message):
            if self.epoch is None or self.model_state != "RUNNING":
                return
            try:
                pose, twist = message.pose.pose, message.twist.twist
                observation = OdometryObservation(
                    self.epoch, _time_ns(message.header.stamp), args.odometry_topic,
                    message.header.frame_id, message.child_frame_id,
                    (pose.position.x, pose.position.y, pose.position.z),
                    (pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w),
                    (twist.linear.x, twist.linear.y, twist.linear.z),
                    (twist.angular.x, twist.angular.y, twist.angular.z))
                self.odometry.add(observation)
            except (ValueError, RuntimeError) as exc:
                self.fail(exc)

    rclpy.init(args=None)
    node = None
    run = None
    worker = None
    trigger_server = None
    return_code = 0
    try:
        run = SoftwareLiveVideoRun((args.network_destination or "127.0.0.1", args.port),
                                   source_id=args.source_id, run_id=args.run_id, fps=args.fps,
                                   network_source=args.network_source, output_interface=args.output_interface,
                                   backup_destination=None if args.backup_destination is None else
                                   (args.backup_destination, args.backup_port),
                                   backup_source=args.backup_source, backup_interface=args.backup_interface)
        bridge = CvBridge()
        def convert(message):
            rgb = bridge.imgmsg_to_cv2(message, desired_encoding="rgb8")
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2YUV_I420).tobytes()
        if args.trigger_bind is not None:
            trigger_server = ExternalTriggerServer((args.trigger_bind, args.trigger_port), key=args.trigger_key.read_bytes(),
                                                   client_id=args.trigger_client, run_id=args.run_id,
                                                   transport=args.trigger_transport)
        worker = LiveVideoWorker(run, convert, trigger_server=trigger_server,
                                 trigger_kind=args.trigger_kind, trigger_value=args.trigger_value)
        node = CameraNode(worker)
        if trigger_server is not None:
            print(json.dumps({"external_trigger": "LISTENING", "address": trigger_server.address,
                              "transport": args.trigger_transport}), flush=True)
        while rclpy.ok() and node.failure is None and worker.is_alive:
            rclpy.spin_once(node, timeout_sec=0.1)
        if node.failure:
            raise RuntimeError(node.failure)
        if worker.failure:
            raise RuntimeError(worker.failure)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        print("ROS 2 实时视频运行失败：{}".format(exc), file=sys.stderr)
        return_code = 1
    else:
        return_code = 0
    finally:
        if node is not None:
            node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
        if run is not None:
            if worker is not None:
                worker.close()
                if worker.failure and return_code == 0:
                    print("ROS 2 实时视频运行失败：{}".format(worker.failure), file=sys.stderr)
                    return_code = 1
            else:
                run.close()
            if trigger_server is not None:
                trigger_server.close()
            try:
                run.export_report(args.report)
            except OSError as exc:
                print("报告保存失败：{}".format(exc), file=sys.stderr)
                return_code = 1
    return return_code


if __name__ == "__main__":
    sys.exit(main())
