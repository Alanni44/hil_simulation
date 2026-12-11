#!/usr/bin/env bash
# 运行项目内隔离安装的 Gazebo，不修改系统环境。
set -e

project_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
gazebo_dir="${HIL_GAZEBO_DIR:-$project_dir/runtime/gazebo9-local-J14KMf}"
lib_dir="$gazebo_dir/usr/lib/x86_64-linux-gnu"

if [ ! -x "$gazebo_dir/usr/bin/gzserver" ]; then
    echo "未找到 Gazebo：$gazebo_dir。可通过 HIL_GAZEBO_DIR 指定安装目录。" >&2
    exit 1
fi

export LD_LIBRARY_PATH="$lib_dir/OGRE-1.9.0:$lib_dir:$lib_dir/blas:$lib_dir/lapack:$gazebo_dir/usr/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export OGRE_RESOURCE_PATH="$lib_dir/OGRE-1.9.0"
export GAZEBO_RESOURCE_PATH="$gazebo_dir/usr/share/gazebo-9"
export GAZEBO_PLUGIN_PATH="$lib_dir/gazebo-9/plugins${HIL_GAZEBO_EXTRA_PLUGIN_PATH:+:$HIL_GAZEBO_EXTRA_PLUGIN_PATH}"
export GAZEBO_MODEL_PATH="$gazebo_dir/usr/share/gazebo-9/models"
export SDF_PATH="$gazebo_dir/usr/share/sdformat/1.6"
export GAZEBO_MASTER_URI="${GAZEBO_MASTER_URI:-http://127.0.0.1:11355}"

mode="${1:-server}"
if [ "$#" -gt 0 ]; then shift; fi
case "$mode" in
    server)
        exec xvfb-run -a "$gazebo_dir/usr/bin/gzserver" --verbose "${HIL_GAZEBO_WORLD:-$project_dir/models/gazebo_video_scene/hil_city.sdf}" "$@"
        ;;
    server-fast)
        exec xvfb-run -a "$gazebo_dir/usr/bin/gzserver" --verbose "$project_dir/models/gazebo_video_scene/hil_city_no_shadows.sdf" "$@"
        ;;
    client)
        export QT_PLUGIN_PATH="$lib_dir/qt5/plugins"
        exec "$gazebo_dir/usr/bin/gzclient" "$@"
        ;;
    topic)
        exec "$gazebo_dir/usr/bin/gz" topic "$@"
        ;;
    model)
        exec "$gazebo_dir/usr/bin/gz" model "$@"
        ;;
    world)
        exec "$gazebo_dir/usr/bin/gz" world "$@"
        ;;
    camera)
        exec "$gazebo_dir/gazebo_camera_reader-v2" "$@"
        ;;
    pose)
        exec "$gazebo_dir/gazebo_pose_writer-v2" "$@"
        ;;
    read-pose)
        exec "$gazebo_dir/gazebo_pose_reader-v1" "$@"
        ;;
    read-sampled-state)
        exec "$gazebo_dir/gazebo_sampled_state_reader-v1" "$@"
        ;;
    write-model-input)
        exec "$gazebo_dir/gazebo_model_input_writer-v2" "$@"
        ;;
    read-world-stats)
        exec "$gazebo_dir/gazebo_world_stats_reader-v1" "$@"
        ;;
    *)
        echo "用法：bash scripts/gazebo_video_scene.sh {server|server-fast|client|topic|model|world|camera|pose|read-pose|read-sampled-state|write-model-input|read-world-stats} [参数]" >&2
        exit 2
        ;;
esac
