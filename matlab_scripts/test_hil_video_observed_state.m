function test_hil_video_observed_state()
% 直接测试迟到状态解码块，不创建或修改已有 Simulink 模型。
decoder = HilVideoObservedStateDecoder();
snapshot = struct('model_step', 101, 'position', struct('north_m', 1, 'east_m', 2, 'down_m', 3), ...
                  'vn_mps', 4, 've_mps', 5, 'vd_mps', 6, ...
                  'orientation', struct('q_w', 0.9, 'q_x', 0.1, 'q_y', 0.2, 'q_z', 0.3), ...
                  'p_radps', 7, 'q_radps', 8, 'r_radps', 9);
observed = struct('source', 'LOCAL_CCORE_STATE132', 'model_step', 101, 'planned_model_step', 100, ...
                  'lateness_steps', 1, 'synchronization_qualified', false, 'snapshot', snapshot);
metadata = struct('model_step', 100, 'observed_model_step', 101, 'observed_lateness_steps', 1, ...
                  'observed_flight_state', observed);
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
[state, valid, source, planned, actual, late] = step(decoder, raw(:), uint32(numel(raw)), true);
assert(valid && source == 1 && planned == 100 && actual == 101 && late == 1);
assert(isequal(state(:).', [1 2 3 4 5 6 0.9 0.1 0.2 0.3 7 8 9]));
metadata = rmfield(metadata, 'observed_flight_state');
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
[~, valid] = step(decoder, raw(:), uint32(numel(raw)), true);
assert(~valid);
metadata.observed_flight_state = observed;
metadata.observed_flight_state.planned_model_step = 99;
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
try
    step(decoder, raw(:), uint32(numel(raw)), true);
    error('test_hil_video_observed_state:ExpectedError', '未拒绝不匹配的步号。');
catch e
    assert(strcmp(e.identifier, 'HilVideoObservedStateDecoder:Step'));
end
release(decoder);
end
