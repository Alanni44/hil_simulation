/* 在实际核心实现中确定性构造发布锁忙与复位代次切换。 */
#define main hil_runtime_original_main
#include "../c_core/src/main_rt.c"
#undef main

int main(void) {
    FlightStateV3_t observed;
    memset(&state, 0, sizeof(state));
    state.sequence = 42;
    state.sim_time_s = 0.042;
    have_valid_state = 1;
    status_snapshot = state;
    status_snapshot_generation = 1;
    status_snapshot_valid = 1;
    atomic_store(&status_generation, 2U);
    atomic_store(&status_published_generation, 1U);
    state.sequence = 0;
    state.sim_time_s = 0.0;
    pthread_mutex_lock(&status_snapshot_lock);
    retry_status_snapshot();
    if (atomic_load(&status_published_generation) != 1U) return 1;
    pthread_mutex_unlock(&status_snapshot_lock);
    if (ccore_capture_model_state(&observed)) return 2;
    pthread_mutex_lock(&command_lock);
    retry_status_snapshot();
    pthread_mutex_unlock(&command_lock);
    if (atomic_load(&status_published_generation) != 1U) return 3;
    retry_status_snapshot();
    if (!ccore_capture_model_state(&observed)) return 4;
    if (observed.sequence != 0 || observed.sim_time_s != 0.0) return 5;
    if (atomic_load(&status_published_generation) != 2U) return 6;
    return 0;
}
