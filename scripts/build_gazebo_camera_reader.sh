#!/usr/bin/env bash
# 用当前机器的隔离 Gazebo 开发依赖构建原生传输工具。
set -e
project_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
gazebo_dir="${HIL_GAZEBO_DIR:-$project_dir/runtime/gazebo9-local-J14KMf}"
dev_dir="${HIL_GAZEBO_DEV_DIR:-$project_dir/runtime/gazebo9-dev-4BhAZn}"
source_file="$project_dir/tools/gazebo_camera_reader.cpp"
if [ "${1:-}" = "--pose" ]; then
    source_file="$project_dir/tools/gazebo_pose_writer.cpp"
    shift
fi
if [ "${1:-}" = "--read-pose" ]; then
    source_file="$project_dir/tools/gazebo_pose_reader.cpp"
    shift
fi
if [ "${1:-}" = "--read-sampled-state" ]; then
    source_file="$project_dir/tools/gazebo_sampled_state_reader.cpp"
    shift
fi
if [ "${1:-}" = "--write-model-input" ]; then
    source_file="$project_dir/tools/gazebo_model_input_writer.cpp"
    shift
fi
if [ "${1:-}" = "--read-world-stats" ]; then
    source_file="$project_dir/tools/gazebo_world_stats_reader.cpp"
    shift
fi
output="${1:?请指定尚不存在的输出文件路径}"
if [ -e "$output" ]; then
    echo "输出文件已存在，不覆盖：$output" >&2
    exit 1
fi
includes="$dev_dir/usr/include"
lib="$gazebo_dir/usr/lib/x86_64-linux-gnu"
g++ -std=c++11 -O2 -pthread -I"$includes" -I"$includes/gazebo-9" \
    -I"$includes/ignition/math4" -I"$includes/ignition/transport4" \
    -I"$includes/ignition/msgs1" -I"$includes/ignition/common1" \
    -I"$includes/sdformat-6.0" "$source_file" \
    -L"$lib" -Wl,-rpath-link,"$lib" -Wl,-rpath-link,"$gazebo_dir/usr/lib" \
    -Wl,-rpath-link,"$lib/blas" -Wl,-rpath-link,"$lib/lapack" \
    -l:libgazebo_transport.so.9 -l:libgazebo_msgs.so.9 -l:libgazebo_common.so.9 -l:libprotobuf.so.10 \
    -l:libboost_system.so.1.65.1 -o "$output"
