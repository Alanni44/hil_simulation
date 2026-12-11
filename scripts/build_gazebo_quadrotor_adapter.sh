#!/usr/bin/env bash
# 从已有生成代码构建隔离示例适配器，不修改生成文件或现有 C 核心。
set -e
project_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
generated="${HIL_GENERATED_MODEL_DIR:-$project_dir/artifacts/linux_target/l010-external-candidate-20261116T213624/generated/quadrotor_hil_ert_rtw}"
output="${1:?请指定尚不存在的输出文件路径}"
if [ -e "$output" ]; then
    echo "输出文件已存在，不覆盖：$output" >&2
    exit 1
fi
gcc -std=c11 -O2 -shared -fPIC -I"$project_dir/tools" -I"$generated" \
    "$project_dir/tools/gazebo_quadrotor_adapter.c" "$generated/quadrotor_hil.c" \
    "$generated/rtGetInf.c" "$generated/rtGetNaN.c" "$generated/rt_nonfinite.c" \
    -lm -o "$output"
