// 用安装的 libsdformat 实际解析场景；此检查不启动 Gazebo 或验证渲染。
#include <iostream>
#include <string>
#include <sdf/sdf.hh>

int main(int argc, char **argv) {
    if (argc != 2) {
        std::cerr << "用法: validate_video_scene_sdf 场景.sdf\n";
        return 2;
    }
    sdf::SDFPtr result(new sdf::SDF());
    if (!sdf::init(result) || !sdf::readFile(std::string(argv[1]), result)) {
        std::cerr << "SDF 解析失败\n";
        return 1;
    }
    std::cout << "SDF 解析成功（未验证渲染或插件）\n";
    return 0;
}
