#ifndef HIL_GAZEBO_MODEL_ADAPTER_H
#define HIL_GAZEBO_MODEL_ADAPTER_H

/* 诊断用模型适配 ABI。Gazebo 不依赖具体飞行器或生成代码符号。
 * 位姿为世界 ENU、机体 FLU 的 x/y/z 和四元数 w/x/y/z；状态内容由 schema 定义。
 * 单次 step 必须推进恰好 1 ms；输入向量的顺序和范围由 input schema 定义。
 * 仿真时间回退时插件会先调用 terminate，再调用 initialize 恢复模型初态，
 * 并重新应用场景中配置的初始输入；initialize 必须支持这种重复初始化。
 * 未处理的旧输入会被拒绝，输入序号在同一次插件运行中继续递增。
 */
#include <stdint.h>

#define HIL_GAZEBO_ADAPTER_ABI 2u
#define HIL_GAZEBO_MAX_STATE 32u
#define HIL_GAZEBO_MAX_INPUT 32u

typedef struct {
    double pose_enu_flu[7];
    double state[HIL_GAZEBO_MAX_STATE];
    uint32_t state_size;
} HilGazeboModelSample;

#ifdef __cplusplus
extern "C" {
#endif
uint32_t hil_gazebo_adapter_abi(void);
const char *hil_gazebo_model_name(void);
const char *hil_gazebo_state_schema(void);
const char *hil_gazebo_input_schema(void);
uint32_t hil_gazebo_input_size(void);
int hil_gazebo_model_initialize(void);
int hil_gazebo_model_set_input(const double *values, uint32_t count);
int hil_gazebo_model_step(HilGazeboModelSample *sample);
void hil_gazebo_model_terminate(void);
#ifdef __cplusplus
}
#endif
#endif
