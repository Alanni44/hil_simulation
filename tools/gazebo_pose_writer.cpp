// Gazebo Classic 常驻位姿发布器：从标准输入读取 ENU/FLU 六元组。
#include <unistd.h>

#include <cmath>
#include <cstdlib>
#include <iostream>
#include <sstream>
#include <string>

#include <gazebo/msgs/model.pb.h>
#include <gazebo/transport/transport.hh>

int main(int argc, char **argv) {
  if (argc != 3) {
    std::cerr << "用法：gazebo_pose_writer 实体名 状态文件描述符\n";
    return 2;
  }
  const int status_fd = std::atoi(argv[2]);
  if (status_fd < 3 || !gazebo::transport::init()) return 1;
  gazebo::transport::run();
  gazebo::transport::NodePtr node(new gazebo::transport::Node());
  node->Init();
  auto publisher = node->Advertise<gazebo::msgs::Model>("~/model/modify");
  if (!publisher->WaitForConnection(gazebo::common::Time(5, 0))) {
    std::cerr << "Gazebo 模型位姿话题无订阅端\n";
    return 1;
  }
  if (write(status_fd, "R", 1) != 1) return 1;
  std::string line;
  while (std::getline(std::cin, line)) {
    if (!publisher->HasConnections()) {
      std::cerr << "Gazebo 模型位姿话题已断开\n";
      return 1;
    }
    double x, y, z, roll, pitch, yaw;
    std::istringstream input(line);
    if (!(input >> x >> y >> z >> roll >> pitch >> yaw)) return 1;
    const double cr = std::cos(roll / 2), sr = std::sin(roll / 2);
    const double cp = std::cos(pitch / 2), sp = std::sin(pitch / 2);
    const double cy = std::cos(yaw / 2), sy = std::sin(yaw / 2);
    gazebo::msgs::Model message;
    message.set_name(argv[1]);
    auto pose = message.mutable_pose();
    auto position = pose->mutable_position();
    position->set_x(x); position->set_y(y); position->set_z(z);
    auto q = pose->mutable_orientation();
    q->set_w(cr * cp * cy + sr * sp * sy);
    q->set_x(sr * cp * cy - cr * sp * sy);
    q->set_y(cr * sp * cy + sr * cp * sy);
    q->set_z(cr * cp * sy - sr * sp * cy);
    publisher->Publish(message, true);
    if (write(status_fd, "P", 1) != 1) return 1;
  }
  node->Fini();
  gazebo::transport::fini();
  return 0;
}
