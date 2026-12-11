// 转发指定 Gazebo GzString 状态话题的原始数据，每行一条。
#include <gazebo/msgs/gz_string.pb.h>
#include <gazebo/transport/transport.hh>
#include <iostream>
#include <unistd.h>

namespace {
void on_sample(const boost::shared_ptr<const gazebo::msgs::GzString> &message) {
  std::cout << message->data() << std::endl;
}
}
int main(int argc, char **argv) {
  if (argc != 2 || !gazebo::transport::init()) return 1;
  gazebo::transport::run();
  gazebo::transport::NodePtr node(new gazebo::transport::Node());
  node->Init();
  gazebo::transport::SubscriberPtr subscriber = node->Subscribe(argv[1], on_sample);
  while (true) pause();
}
