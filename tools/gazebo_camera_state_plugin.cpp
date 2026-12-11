// 隔离诊断：相机更新回调读取 Gazebo 实体状态及独立时间戳，不声称 C 模型同步。
#include <gazebo/common/Plugin.hh>
#include <gazebo/common/Events.hh>
#include <gazebo/msgs/gz_string.pb.h>
#include <gazebo/msgs/image_stamped.pb.h>
#include <gazebo/physics/PhysicsIface.hh>
#include <gazebo/physics/World.hh>
#include <gazebo/physics/Model.hh>
#include <gazebo/sensors/Sensor.hh>
#include <gazebo/sensors/CameraSensor.hh>
#include <gazebo/rendering/Camera.hh>
#include <gazebo/transport/transport.hh>
#include "hil_gazebo_model_adapter.h"

#include <array>
#include <arpa/inet.h>
#include <cmath>
#include <dlfcn.h>
#include <functional>
#include <deque>
#include <iomanip>
#include <mutex>
#include <sstream>

namespace gazebo {
class HilCameraStatePlugin : public SensorPlugin {
 public:
  ~HilCameraStatePlugin() override {
    connection_.reset();
    world_connection_.reset();
    if (model_initialized_) model_terminate_();
    if (adapter_) dlclose(adapter_);
  }
  void Load(sensors::SensorPtr sensor, sdf::ElementPtr config) override {
    sensor_ = sensor;
    camera_ = std::dynamic_pointer_cast<sensors::CameraSensor>(sensor);
    world_ = physics::get_world(sensor->WorldName());
    if (!world_ || !camera_ || !config->HasElement("entity")) {
      gzerr << "相机状态插件需要有效世界和 entity\n";
      return;
    }
    entity_ = config->Get<std::string>("entity");
    if (entity_.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:-.") != std::string::npos) {
      gzerr << "相机状态插件实体名包含不支持的字符\n";
      return;
    }
    model_ = world_->ModelByName(entity_);
    if (!model_) {
      gzerr << "相机状态插件未找到指定实体\n";
      return;
    }
    if (config->HasElement("model_adapter")) {
      adapter_ = dlopen(config->Get<std::string>("model_adapter").c_str(), RTLD_NOW | RTLD_LOCAL);
      if (!adapter_) { gzerr << "无法加载隔离模型适配器：" << dlerror() << "\n"; return; }
      auto abi = reinterpret_cast<uint32_t (*)()>(dlsym(adapter_, "hil_gazebo_adapter_abi"));
      auto name = reinterpret_cast<const char *(*)()>(dlsym(adapter_, "hil_gazebo_model_name"));
      auto schema = reinterpret_cast<const char *(*)()>(dlsym(adapter_, "hil_gazebo_state_schema"));
      auto input_schema = reinterpret_cast<const char *(*)()>(dlsym(adapter_, "hil_gazebo_input_schema"));
      auto input_size = reinterpret_cast<uint32_t (*)()>(dlsym(adapter_, "hil_gazebo_input_size"));
      model_initialize_ = reinterpret_cast<int (*)()>(dlsym(adapter_, "hil_gazebo_model_initialize"));
      model_set_input_ = reinterpret_cast<int (*)(const double *, uint32_t)>(dlsym(adapter_, "hil_gazebo_model_set_input"));
      model_step_ = reinterpret_cast<int (*)(HilGazeboModelSample *)>(dlsym(adapter_, "hil_gazebo_model_step"));
      model_terminate_ = reinterpret_cast<void (*)()>(dlsym(adapter_, "hil_gazebo_model_terminate"));
      if (!abi || !name || !schema || !input_schema || !input_size || !model_initialize_ || !model_set_input_ || !model_step_ || !model_terminate_ ||
          abi() != HIL_GAZEBO_ADAPTER_ABI || !name() || !schema() || !input_schema()) {
        gzerr << "隔离模型适配器 ABI 不匹配\n";
        model_terminate_ = nullptr;
        return;
      }
      model_name_ = name(); model_schema_ = schema(); input_schema_ = input_schema(); input_size_ = input_size();
      if (model_name_.empty() || model_schema_.empty() || input_schema_.empty() || input_size_ > HIL_GAZEBO_MAX_INPUT ||
          model_name_.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:-.") != std::string::npos ||
          model_schema_.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:-.") != std::string::npos ||
          input_schema_.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:-.") != std::string::npos ||
          model_initialize_() != 0) {
        gzerr << "隔离模型适配器初始化失败\n";
        model_terminate_ = nullptr;
        return;
      }
      model_initialized_ = true;
      if (config->HasElement("model_input")) {
        std::istringstream input(config->Get<std::string>("model_input"));
        bool valid = true;
        for (uint32_t i = 0; i < input_size_; ++i)
          valid = valid && static_cast<bool>(input >> initial_input_[i]) && std::isfinite(initial_input_[i]);
        std::string extra;
        if (!valid || (input >> extra) || model_set_input_(initial_input_.data(), input_size_) != 0) {
          gzerr << "隔离模型初始输入与适配器不匹配\n";
          return;
        }
        has_initial_input_ = true;
      }
    }
    node_.reset(new transport::Node());
    node_->Init(sensor->WorldName());
    if (model_step_ && input_size_) {
      input_ack_ = node_->Advertise<msgs::GzString>("~/hil/model_adapter_input_ack");
      input_subscriber_ = node_->Subscribe("~/hil/model_adapter_input", &HilCameraStatePlugin::OnInput, this);
    }
    publisher_ = node_->Advertise<msgs::GzString>("~/hil/camera_sampled_state");
    paired_publisher_ = node_->Advertise<msgs::ImageStamped>("~/hil/camera_paired_diagnostic");
    world_connection_ = event::Events::ConnectWorldUpdateEnd(std::bind(&HilCameraStatePlugin::OnWorldUpdate, this));
    connection_ = sensor_->ConnectUpdated(std::bind(&HilCameraStatePlugin::OnUpdate, this));
    sensor_->SetActive(true);
  }

 private:
  struct Snapshot {
    common::Time time;
    uint64_t epoch = 0;
    ignition::math::Pose3d pose;
    ignition::math::Vector3d linear;
    ignition::math::Vector3d angular;
    bool model_valid = false;
    bool model_failed = false;
    uint64_t model_step = 0;
    uint64_t model_origin_ns = 0;
    uint64_t model_input_sequence = 0;
    uint64_t model_input_applied_step = 0;
    HilGazeboModelSample model_sample{};
  };

  void OnInput(const boost::shared_ptr<const msgs::GzString> &message) {
    std::istringstream input(message->data());
    std::string schema, extra;
    uint64_t sequence;
    std::array<double, HIL_GAZEBO_MAX_INPUT> values{};
    if (!(input >> schema >> sequence) || schema != input_schema_ || sequence == 0) return;
    for (uint32_t i = 0; i < input_size_; ++i)
      if (!(input >> values[i]) || !std::isfinite(values[i])) return;
    if (input >> extra) return;
    std::lock_guard<std::mutex> lock(input_mutex_);
    if (input_pending_ || sequence <= last_input_received_) {
      PublishInputAck(sequence, "REJECTED", 0);
      return;
    }
    pending_input_ = values; pending_input_sequence_ = sequence;
    last_input_received_ = sequence; input_pending_ = true;
  }

  void PublishInputAck(uint64_t sequence, const char *status, uint64_t step) {
    if (!input_ack_) return;
    std::ostringstream payload;
    payload << input_schema_ << ' ' << sequence << ' ' << status << ' ' << step;
    msgs::GzString message;
    message.set_data(payload.str());
    input_ack_->Publish(message);
  }

  void OnWorldUpdate() {
    const common::Time now = world_->SimTime();
    if (have_world_time_ && now < last_world_time_) {
      {
        std::lock_guard<std::mutex> lock(history_mutex_);
        history_.clear();
        ++world_epoch_;
      }
      if (model_initialize_) {
        std::lock_guard<std::mutex> lock(input_mutex_);
        if (input_pending_) PublishInputAck(pending_input_sequence_, "REJECTED", 0);
        input_pending_ = false;
        if (model_initialized_) model_terminate_();
        model_initialized_ = model_initialize_() == 0;
        model_failed_ = !model_initialized_ || (has_initial_input_ && model_set_input_(initial_input_.data(), input_size_) != 0);
        model_started_ = false;
        model_origin_ns_ = model_sequence_ = model_input_sequence_ = model_input_applied_step_ = 0;
        if (model_failed_) gzerr << "仿真重置后隔离模型初始化失败，停止模型关联\n";
      }
    }
    last_world_time_ = now;
    have_world_time_ = true;
    Snapshot sample;
    sample.time = now;
    if (model_step_ && !model_failed_) {
      uint64_t input_to_ack = 0;
      {
        std::lock_guard<std::mutex> lock(input_mutex_);
        if (input_pending_) {
          if (model_set_input_(pending_input_.data(), input_size_) == 0) {
            model_input_sequence_ = pending_input_sequence_;
            model_input_applied_step_ = model_sequence_ + 1;
            input_to_ack = pending_input_sequence_;
          } else
            PublishInputAck(pending_input_sequence_, "REJECTED", 0);
          input_pending_ = false;
        }
      }
      const uint64_t now_ns = static_cast<uint64_t>(now.sec) * 1000000000ull + now.nsec;
      if (!model_started_) {
        if (now_ns < 1000000ull) return;
        model_origin_ns_ = now_ns - 1000000ull;
        model_started_ = true;
      }
      const uint64_t expected = model_origin_ns_ + (model_sequence_ + 1) * 1000000ull;
      if (now_ns != expected || model_step_(&sample.model_sample) != 0 ||
          sample.model_sample.state_size == 0 || sample.model_sample.state_size > HIL_GAZEBO_MAX_STATE) {
        model_failed_ = true;
        gzerr << "隔离模型步与 Gazebo 1 ms 时间不一致，停止模型关联\n";
        if (input_to_ack) PublishInputAck(input_to_ack, "REJECTED", 0);
      } else {
        const auto &p = sample.model_sample.pose_enu_flu;
        bool finite = true;
        for (double value : p) finite = finite && std::isfinite(value);
        for (uint32_t i = 0; i < sample.model_sample.state_size; ++i)
          finite = finite && std::isfinite(sample.model_sample.state[i]);
        const double norm = p[3]*p[3] + p[4]*p[4] + p[5]*p[5] + p[6]*p[6];
        // Gazebo 的渲染坐标使用 float；发散模型的巨大有限坐标也可能使渲染器断言退出。
        const bool position_in_range = std::abs(p[0]) <= 1000000.0 &&
            std::abs(p[1]) <= 1000000.0 && std::abs(p[2]) <= 1000000.0;
        if (!finite || !position_in_range || std::abs(norm - 1.0) > 0.01) {
          model_failed_ = true;
          gzerr << "隔离模型位姿或状态无效，停止模型关联；位置="
                << p[0] << "," << p[1] << "," << p[2] << "\n";
          if (input_to_ack) PublishInputAck(input_to_ack, "REJECTED", 0);
        } else {
          model_->SetWorldPose(ignition::math::Pose3d(p[0], p[1], p[2], p[3], p[4], p[5], p[6]));
          sample.model_valid = true;
          sample.model_step = ++model_sequence_;
          sample.model_origin_ns = model_origin_ns_;
          sample.model_input_sequence = model_input_sequence_;
          sample.model_input_applied_step = model_input_applied_step_;
          if (input_to_ack) PublishInputAck(input_to_ack, "APPLIED", model_sequence_);
        }
      }
    }
    sample.model_failed = model_failed_;
    sample.pose = model_->WorldPose();
    sample.linear = model_->WorldLinearVel();
    sample.angular = model_->WorldAngularVel();
    std::lock_guard<std::mutex> lock(history_mutex_);
    if (!history_.empty() && sample.time < history_.back().time) history_.clear();
    sample.epoch = world_epoch_;
    history_.push_back(sample);
    if (history_.size() > 4096) history_.pop_front();
  }

  void OnUpdate() {
    const bool state_connected = publisher_->HasConnections();
    const bool paired_connected = paired_publisher_->HasConnections();
    if (!state_connected && !paired_connected) return;
    const common::Time image = sensor_->LastMeasurementTime();
    const common::Time before = world_->SimTime();
    Snapshot matching;
    bool found = false;
    {
      std::lock_guard<std::mutex> lock(history_mutex_);
      for (auto it = history_.rbegin(); it != history_.rend(); ++it) {
        if (it->time == image) {
          matching = *it;
          found = true;
          break;
        }
        if (it->time < image) break;
      }
    }
    const common::Time after = world_->SimTime();
    std::ostringstream out;
    out << std::setprecision(17)
        << "{\"entity\":\"" << entity_ << "\",\"image_sec\":" << image.sec << ",\"image_nsec\":" << image.nsec
        << ",\"before_sec\":" << before.sec << ",\"before_nsec\":" << before.nsec
        << ",\"after_sec\":" << after.sec << ",\"after_nsec\":" << after.nsec
        << ",\"history_match\":" << (found ? "true" : "false");
    if (found) {
      const auto &p = matching.pose.Pos();
      const auto &q = matching.pose.Rot();
      out << ",\"source_epoch\":" << matching.epoch
          << ",\"history_sec\":" << matching.time.sec << ",\"history_nsec\":" << matching.time.nsec
          << ",\"history_position\":[" << p.X() << ',' << p.Y() << ',' << p.Z() << ']'
          << ",\"history_orientation_wxyz\":[" << q.W() << ',' << q.X() << ',' << q.Y() << ',' << q.Z() << ']'
          << ",\"history_linear_world\":[" << matching.linear.X() << ',' << matching.linear.Y() << ',' << matching.linear.Z() << ']'
          << ",\"history_angular_world\":[" << matching.angular.X() << ',' << matching.angular.Y() << ',' << matching.angular.Z() << ']'
          << ",\"model_valid\":" << (matching.model_valid ? "true" : "false");
      const auto camera = camera_->Camera();
      if (camera) {
        const ignition::math::Pose3d render_pose = camera->WorldPose();
        const ignition::math::Pose3d expected_pose = sensor_->Pose() + matching.pose;
        const auto &rp = render_pose.Pos();
        const auto &rq = render_pose.Rot();
        const double pos_err = (rp - expected_pose.Pos()).Length();
        double dot = std::abs(rq.Dot(expected_pose.Rot()));
        if (dot > 1.0) dot = 1.0;
        const double ang_err = 2.0 * std::acos(dot);
        if (std::isfinite(rp.X()) && std::isfinite(rp.Y()) && std::isfinite(rp.Z()) &&
            std::isfinite(rq.W()) && std::isfinite(rq.X()) && std::isfinite(rq.Y()) && std::isfinite(rq.Z()) &&
            std::isfinite(pos_err) && std::isfinite(ang_err)) {
          out << ",\"camera_render_position\":[" << rp.X() << ',' << rp.Y() << ',' << rp.Z() << ']'
              << ",\"camera_render_orientation_wxyz\":[" << rq.W() << ',' << rq.X() << ',' << rq.Y() << ',' << rq.Z() << ']'
              << ",\"render_pose_position_error_m\":" << pos_err
              << ",\"render_pose_angle_error_rad\":" << ang_err;
        }
      }
      if (matching.model_failed) out << ",\"model_failed\":true";
      if (matching.model_valid) {
        out << ",\"model_name\":\"" << model_name_ << "\",\"model_schema\":\"" << model_schema_
            << "\",\"model_step\":" << matching.model_step << ",\"model_origin_ns\":" << matching.model_origin_ns
            << ",\"model_input_schema\":\"" << input_schema_ << "\",\"model_input_sequence\":" << matching.model_input_sequence
            << ",\"model_input_applied_step\":" << matching.model_input_applied_step
            << ",\"model_state\":[";
        for (uint32_t i = 0; i < matching.model_sample.state_size; ++i) {
          if (i) out << ',';
          out << matching.model_sample.state[i];
        }
        out << ']';
      }
    }
    out << '}';
    msgs::GzString message;
    message.set_data(out.str());
    if (state_connected) publisher_->Publish(message);
    if (paired_connected && found) {
      const auto camera = camera_->Camera();
      if (!camera || camera->ImageDepth() != 3 || camera->ImageFormat() != "R8G8B8" || !camera_->ImageData()) return;
      const uint32_t width = camera_->ImageWidth(), height = camera_->ImageHeight();
      if (!width || !height || width > 8192 || height > 8192) return;
      const std::string metadata = out.str();
      if (metadata.size() > 4096) return;
      const uint32_t size = htonl(static_cast<uint32_t>(metadata.size()));
      std::string payload(reinterpret_cast<const char *>(&size), sizeof(size));
      payload.append(metadata);
      payload.append(reinterpret_cast<const char *>(camera_->ImageData()), static_cast<size_t>(width) * height * 3);
      msgs::ImageStamped paired;
      paired.mutable_time()->set_sec(image.sec);
      paired.mutable_time()->set_nsec(image.nsec);
      auto frame = paired.mutable_image();
      frame->set_width(width); frame->set_height(height); frame->set_step(width * 3);
      frame->set_pixel_format(3); frame->set_data(std::move(payload));
      paired_publisher_->Publish(paired);
    }
  }

  sensors::SensorPtr sensor_;
  sensors::CameraSensorPtr camera_;
  std::string entity_;
  physics::WorldPtr world_;
  physics::ModelPtr model_;
  transport::NodePtr node_;
  transport::PublisherPtr publisher_;
  transport::PublisherPtr paired_publisher_;
  transport::PublisherPtr input_ack_;
  transport::SubscriberPtr input_subscriber_;
  event::ConnectionPtr connection_;
  event::ConnectionPtr world_connection_;
  std::mutex history_mutex_;
  std::deque<Snapshot> history_;
  uint64_t world_epoch_ = 0;
  common::Time last_world_time_;
  bool have_world_time_ = false;
  void *adapter_ = nullptr;
  int (*model_initialize_)() = nullptr;
  int (*model_step_)(HilGazeboModelSample *) = nullptr;
  int (*model_set_input_)(const double *, uint32_t) = nullptr;
  void (*model_terminate_)() = nullptr;
  std::string model_name_, model_schema_;
  bool model_started_ = false, model_failed_ = false, model_initialized_ = false, has_initial_input_ = false;
  uint64_t model_origin_ns_ = 0, model_sequence_ = 0;
  std::string input_schema_;
  uint32_t input_size_ = 0;
  std::mutex input_mutex_;
  std::array<double, HIL_GAZEBO_MAX_INPUT> pending_input_{};
  std::array<double, HIL_GAZEBO_MAX_INPUT> initial_input_{};
  uint64_t pending_input_sequence_ = 0, last_input_received_ = 0, model_input_sequence_ = 0, model_input_applied_step_ = 0;
  bool input_pending_ = false;
};
GZ_REGISTER_SENSOR_PLUGIN(HilCameraStatePlugin)
}
