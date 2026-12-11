#!/usr/bin/env bash
# 从已有固定翼生成代码构建独立仿真实例，不修改生成文件。
set -e
project_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
generated="${HIL_GENERATED_MODEL_DIR:-$project_dir/artifacts/generic_models/fixed_wing/logs/generated/fixed_wing_hil_ert_rtw}"
output="${1:?请指定尚不存在的输出文件路径}"
if [ -e "$output" ]; then
    echo "输出文件已存在，不覆盖：$output" >&2
    exit 1
fi
gcc -std=c11 -O2 -shared -fPIC -I"$project_dir/tools" -I"$generated" \
    "$project_dir/tools/gazebo_fixed_wing_adapter.c" "$generated/fixed_wing_hil.c" \
    "$generated/rtGetInf.c" "$generated/rtGetNaN.c" "$generated/rt_nonfinite.c" \
    -lm -o "$output"
