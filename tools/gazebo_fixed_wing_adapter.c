/* 固定翼生成模型的 Gazebo 同步仿真实例；不连接正式 C 核心或实际飞控。 */
#include "hil_gazebo_model_adapter.h"
#include "fixed_wing_hil.h"
#include <math.h>
#include <string.h>

static void multiply(const double a[4], const double b[4], double c[4]) {
    c[0] = a[0]*b[0] - a[1]*b[1] - a[2]*b[2] - a[3]*b[3];
    c[1] = a[0]*b[1] + a[1]*b[0] + a[2]*b[3] - a[3]*b[2];
    c[2] = a[0]*b[2] - a[1]*b[3] + a[2]*b[0] + a[3]*b[1];
    c[3] = a[0]*b[3] + a[1]*b[2] - a[2]*b[1] + a[3]*b[0];
}

uint32_t hil_gazebo_adapter_abi(void) { return HIL_GAZEBO_ADAPTER_ABI; }
const char *hil_gazebo_model_name(void) { return "fixed_wing_hil"; }
const char *hil_gazebo_state_schema(void) { return "NED_FRD_MOTION13_V1"; }
const char *hil_gazebo_input_schema(void) { return "FIXED_WING_AXIS_COMMAND_4_V1"; }
uint32_t hil_gazebo_input_size(void) { return 4; }

int hil_gazebo_model_initialize(void) {
    fixed_wing_hil_initialize();
    fixed_wing_hil_U.pressure_pa = 101325.0;
    fixed_wing_hil_U.temperature_k = 288.15;
    return 0;
}

int hil_gazebo_model_set_input(const double *values, uint32_t count) {
    if (!values || count != 4) return -1;
    for (uint32_t i = 0; i < count; ++i)
        if (!isfinite(values[i]) || values[i] > 1 || values[i] < (i == 0 ? 0 : -1)) return -1;
    fixed_wing_hil_U.throttle = values[0];
    fixed_wing_hil_U.roll_cmd = values[1];
    fixed_wing_hil_U.pitch_cmd = values[2];
    fixed_wing_hil_U.yaw_cmd = values[3];
    return 0;
}

int hil_gazebo_model_step(HilGazeboModelSample *sample) {
    const double root = sqrt(0.5);
    const double ned_to_enu[4] = {0, root, root, 0};
    const double flu_to_frd[4] = {0, 1, 0, 0};
    double tmp[4], converted[4];
    if (!sample) return -1;
    fixed_wing_hil_step();
    memset(sample, 0, sizeof(*sample));
    const double state[13] = {fixed_wing_hil_Y.north_m, fixed_wing_hil_Y.east_m, fixed_wing_hil_Y.down_m,
                              fixed_wing_hil_Y.vn_mps, fixed_wing_hil_Y.ve_mps, fixed_wing_hil_Y.vd_mps,
                              fixed_wing_hil_Y.q_w, fixed_wing_hil_Y.q_x, fixed_wing_hil_Y.q_y, fixed_wing_hil_Y.q_z,
                              fixed_wing_hil_Y.p_radps, fixed_wing_hil_Y.q_radps, fixed_wing_hil_Y.r_radps};
    memcpy(sample->state, state, sizeof(state));
    sample->state_size = 13;
    sample->pose_enu_flu[0] = -166.0 + state[1];
    sample->pose_enu_flu[1] = -166.0 + state[0];
    sample->pose_enu_flu[2] = 24.0 - state[2];
    multiply(ned_to_enu, state + 6, tmp);
    multiply(tmp, flu_to_frd, converted);
    memcpy(sample->pose_enu_flu + 3, converted, sizeof(converted));
    return 0;
}

void hil_gazebo_model_terminate(void) { fixed_wing_hil_terminate(); }
