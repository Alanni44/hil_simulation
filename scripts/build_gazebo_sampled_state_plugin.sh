#!/usr/bin/env bash
# 构建独立诊断插件；输出必须不存在，不改动已部署场景。
set -e
project_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
gazebo_dir="${HIL_GAZEBO_DIR:-$project_dir/runtime/gazebo9-local-J14KMf}"
dev_dir="${HIL_GAZEBO_DEV_DIR:-$project_dir/runtime/gazebo9-dev-4BhAZn}"
output="${1:?请指定尚不存在的输出文件路径}"
if [ -e "$output" ]; then
    echo "输出文件已存在，不覆盖：$output" >&2
    exit 1
fi
includes="$dev_dir/usr/include"
lib="$gazebo_dir/usr/lib/x86_64-linux-gnu"
extra_include=()
if [ -n "${HIL_PROTOC_INCLUDE:-}" ]; then
    extra_include=(-I"$HIL_PROTOC_INCLUDE" -I"$HIL_PROTOC_INCLUDE/OGRE" -I"$HIL_PROTOC_INCLUDE/OGRE/Paging" -I"$HIL_PROTOC_INCLUDE/OGRE/Terrain")
fi
g++ -std=c++11 -O2 -shared -fPIC -pthread -I"$project_dir/tools" -I"$includes" -I"$includes/gazebo-9" \
    "${extra_include[@]}" \
    -I"$includes/ignition/math4" -I"$includes/ignition/transport4" \
    -I"$includes/ignition/msgs1" -I"$includes/ignition/common1" -I"$includes/sdformat-6.0" \
    "$project_dir/tools/gazebo_camera_state_plugin.cpp" \
    -L"$lib" -Wl,-rpath-link,"$lib" -Wl,-rpath-link,"$gazebo_dir/usr/lib" \
    -Wl,-rpath-link,"$lib/blas" -Wl,-rpath-link,"$lib/lapack" \
    -l:libgazebo_sensors.so.9 -l:libgazebo_rendering.so.9 -l:libgazebo_physics.so.9 -l:libgazebo_transport.so.9 \
    -l:libgazebo_msgs.so.9 -l:libgazebo_common.so.9 -l:libprotobuf.so.10 \
    -l:libboost_system.so.1.65.1 -ldl -o "$output"
