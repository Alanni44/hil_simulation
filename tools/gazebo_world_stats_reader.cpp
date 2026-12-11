// 转发 Gazebo WorldStatistics 仿真时钟、暂停状态与步号，每行一条。
#include <gazebo/msgs/world_stats.pb.h>
#include <gazebo/transport/transport.hh>
#include <iostream>
#include <unistd.h>

namespace {
void on_stats(const boost::shared_ptr<const gazebo::msgs::WorldStatistics> &message) {
  std::cout << message->sim_time().sec() << ' ' << message->sim_time().nsec() << ' '
            << (message->paused() ? 1 : 0) << ' ' << message->iterations() << std::endl;
}
}
int main(int argc, char **argv) {
  if (argc != 2 || !gazebo::transport::init()) return 1;
  gazebo::transport::run();
  gazebo::transport::NodePtr node(new gazebo::transport::Node());
  node->Init();
  gazebo::transport::SubscriberPtr subscriber = node->Subscribe(argv[1], on_stats);
  while (true) pause();
}
