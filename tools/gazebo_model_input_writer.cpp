// 隔离联调用 Gazebo 输入发布器；发布成功不代表模型已应用。
#include <gazebo/msgs/gz_string.pb.h>
#include <gazebo/transport/transport.hh>
#include <iostream>
#include <chrono>
#include <condition_variable>
#include <mutex>
#include <sstream>

namespace {
std::mutex response_mutex;
std::condition_variable response_ready;
std::string expected_schema, expected_sequence, status;
uint64_t applied_step = 0;
void on_ack(const boost::shared_ptr<const gazebo::msgs::GzString> &message) {
  std::istringstream input(message->data());
  std::string schema, sequence, response, extra;
  uint64_t step;
  if (!(input >> schema >> sequence >> response >> step) || (input >> extra) ||
      schema != expected_schema || sequence != expected_sequence || (response != "APPLIED" && response != "REJECTED")) return;
  std::lock_guard<std::mutex> lock(response_mutex);
  status = response; applied_step = step;
  response_ready.notify_one();
}
}

int main(int argc, char **argv) {
  if (argc < 5) {
    std::cerr << "用法：gazebo_model_input_writer 话题 输入格式 序号 数值...\n";
    return 2;
  }
  if (!gazebo::transport::init()) return 1;
  gazebo::transport::run();
  gazebo::transport::NodePtr node(new gazebo::transport::Node());
  node->Init();
  expected_schema = argv[2]; expected_sequence = argv[3];
  auto subscriber = node->Subscribe(std::string(argv[1]) + "_ack", on_ack);
  auto publisher = node->Advertise<gazebo::msgs::GzString>(argv[1]);
  if (!publisher->WaitForConnection(gazebo::common::Time(5, 0))) return 1;
  std::ostringstream payload;
  for (int i = 2; i < argc; ++i) {
    if (i != 2) payload << ' ';
    payload << argv[i];
  }
  gazebo::msgs::GzString message;
  message.set_data(payload.str());
  publisher->Publish(message, true);
  {
    std::unique_lock<std::mutex> lock(response_mutex);
    if (!response_ready.wait_for(lock, std::chrono::seconds(5), [] { return !status.empty(); })) {
      std::cerr << "未收到应用回执；结果未知，请检查状态记录，不要盲目重试\n";
      return 3;
    }
  }
  std::cout << "未认证回执 " << expected_schema << ' ' << expected_sequence << ' ' << status << ' ' << applied_step << '\n';
  if (status != "APPLIED") return 1;
  node->Fini();
  gazebo::transport::fini();
  return 0;
}
