// Gazebo 原生 PosesStamped 中指定实体的世界位姿；一行一条 JSON，不代表飞行模型状态。
#include <gazebo/msgs/poses_stamped.pb.h>
#include <gazebo/transport/transport.hh>

#include <iomanip>
#include <iostream>
#include <mutex>
#include <string>
#include <unistd.h>

namespace {
std::string entity;
std::mutex output_mutex;

void on_poses(const boost::shared_ptr<const gazebo::msgs::PosesStamped> &message) {
  for (int i = 0; i < message->pose_size(); ++i) {
    const auto &pose = message->pose(i);
    if (pose.name() != entity) continue;
    std::lock_guard<std::mutex> lock(output_mutex);
    const auto &p = pose.position();
    const auto &q = pose.orientation();
    std::cout << std::setprecision(17) << "{\"sec\":" << message->time().sec()
              << ",\"nsec\":" << message->time().nsec()
              << ",\"position\":[" << p.x() << ',' << p.y() << ',' << p.z() << ']'
              << ",\"orientation_wxyz\":[" << q.w() << ',' << q.x() << ',' << q.y() << ',' << q.z()
              << "]}" << std::endl;
  }
}
}

int main(int argc, char **argv) {
  if (argc != 3) {
    std::cerr << "用法：gazebo_pose_reader 话题 实体名\n";
    return 2;
  }
  entity = argv[2];
  if (!gazebo::transport::init()) return 1;
  gazebo::transport::run();
  gazebo::transport::NodePtr node(new gazebo::transport::Node());
  node->Init();
  gazebo::transport::SubscriberPtr subscriber = node->Subscribe(argv[1], on_poses);
  while (true) pause();
}
