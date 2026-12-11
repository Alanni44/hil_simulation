// 通过 Gazebo Classic 原生传输读取摄像机；二进制帧写入调用方提供的文件描述符。
#include <arpa/inet.h>
#include <unistd.h>

#include <cstdlib>
#include <condition_variable>
#include <iostream>
#include <mutex>
#include <string>
#include <vector>

#include <boost/shared_ptr.hpp>
#include <gazebo/msgs/image_stamped.pb.h>
#include <gazebo/transport/transport.hh>

namespace {
int output_fd = -1;
std::mutex frame_mutex;
std::condition_variable frame_ready;
boost::shared_ptr<const gazebo::msgs::ImageStamped> latest_frame;

bool write_all(const void *data, size_t length) {
  const char *bytes = static_cast<const char *>(data);
  while (length) {
    ssize_t written = write(output_fd, bytes, length);
    if (written <= 0) return false;
    bytes += written;
    length -= static_cast<size_t>(written);
  }
  return true;
}

void on_frame(const boost::shared_ptr<const gazebo::msgs::ImageStamped> &message) {
  {
    std::lock_guard<std::mutex> lock(frame_mutex);
    latest_frame = message;
  }
  frame_ready.notify_one();
}

bool send_frame(const boost::shared_ptr<const gazebo::msgs::ImageStamped> &message) {
  const auto &image = message->image();
  const auto &stamp = message->time();
  // V1: 秒、纳秒、宽、高、行步长、像素格式、数据长度，均为网络字节序 uint32。
  uint32_t header[] = {htonl(stamp.sec()), htonl(stamp.nsec()), htonl(image.width()),
                       htonl(image.height()), htonl(image.step()), htonl(image.pixel_format()),
                       htonl(static_cast<uint32_t>(image.data().size()))};
  return write_all(header, sizeof(header)) && write_all(image.data().data(), image.data().size());
}
}

int main(int argc, char **argv) {
  if (argc != 3) {
    std::cerr << "用法：gazebo_camera_reader 图像话题 输出文件描述符\n";
    return 2;
  }
  output_fd = std::atoi(argv[2]);
  if (output_fd < 3 || !gazebo::transport::init()) return 1;
  gazebo::transport::run();
  gazebo::transport::NodePtr node(new gazebo::transport::Node());
  node->Init();
  gazebo::transport::SubscriberPtr subscriber = node->Subscribe(argv[1], on_frame);
  while (true) {
    boost::shared_ptr<const gazebo::msgs::ImageStamped> frame;
    {
      std::unique_lock<std::mutex> lock(frame_mutex);
      frame_ready.wait(lock, [] { return static_cast<bool>(latest_frame); });
      frame.swap(latest_frame);
    }
    if (!send_frame(frame)) return 1;
  }
}
