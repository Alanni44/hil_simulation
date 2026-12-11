function test_hil_video_live_state_aligner()
% 测试精确时间关联、缓存淘汰、代次切换以及 Simulink 块运行。
metadata = struct('schema', 'HIL_VIDEO_LIVE_SEI_V1', 'run_id', 'ALIGN', ...
                  'epoch', 1, 'frame_sim_time_ns', 1000);
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
buffer = zeros(16384, 1, 'uint8'); buffer(1:numel(raw)) = raw(:);
aligner = HilVideoLiveStateAligner('RunId', 'ALIGN', 'StateSize', 3, 'Capacity', 2);
state = [1; 2; 3];
[result, valid, epoch, stamp] = step(aligner, buffer, uint32(numel(raw)), true, state, true, 1, 1000);
assert(valid && epoch == 1 && stamp == 1000 && isequal(result, state));
% 相同状态重复输入不占新槽；不同内容不能伪装成同一时刻。
step(aligner, buffer, uint32(numel(raw)), false, state, true, 1, 1000);
try
    step(aligner, buffer, uint32(numel(raw)), false, state + 1, true, 1, 1000);
    error('test_hil_video_live_state_aligner:ExpectedError', '冲突状态未被拒绝。');
catch e
    assert(strcmp(e.identifier, 'HilVideoLiveStateAligner:State'));
end
step(aligner, buffer, uint32(numel(raw)), false, state + 1, true, 1, 2000);
[result, valid] = step(aligner, buffer, uint32(numel(raw)), true, state + 2, true, 1, 3000);
assert(~valid && all(result == 0)); % 原时间被有界缓存淘汰。
step(aligner, buffer, uint32(numel(raw)), false, state, true, 2, 1000);
[~, valid] = step(aligner, buffer, uint32(numel(raw)), true, state, false, 2, 1000);
assert(~valid); % 相同时间但代次不同不能匹配。
metadata.epoch = 2;
raw2 = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
buffer(:) = 0; buffer(1:numel(raw2)) = raw2(:);
[result, valid] = step(aligner, buffer, uint32(numel(raw2)), true, state, false, 2, 1000);
assert(valid && isequal(result, state));
step(aligner, buffer, uint32(numel(raw2)), false, state, true, 1, 1000);
[result, valid] = step(aligner, buffer, uint32(numel(raw2)), true, state, false, 2, 1000);
assert(valid && isequal(result, state)); % 迟到旧状态不能覆盖当前代次。
reset(aligner);
[~, valid] = step(aligner, buffer, uint32(numel(raw2)), true, state, false, 2, 1000);
assert(~valid);
release(aligner);

% 新视频先于新状态到达：不得继续输出旧代次，迟到旧状态应丢弃。
aligner = HilVideoLiveStateAligner('RunId', 'ALIGN', 'StateSize', 3, 'Capacity', 2);
metadata.epoch = 1;
oldRaw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
oldBuffer = zeros(16384, 1, 'uint8'); oldBuffer(1:numel(oldRaw)) = oldRaw(:);
step(aligner, oldBuffer, uint32(numel(oldRaw)), true, state, true, 1, 1000);
[~, valid] = step(aligner, buffer, uint32(numel(raw2)), true, state, true, 1, 1000);
assert(~valid);
[~, valid] = step(aligner, oldBuffer, uint32(numel(oldRaw)), true, state, false, 1, 1000);
assert(~valid); % 旧视频不可再与复位前状态配对。
[result, valid] = step(aligner, buffer, uint32(numel(raw2)), true, state + 1, true, 2, 1000);
assert(valid && isequal(result, state + 1));
release(aligner);

assignin('base', 'hil_align_bytes', buffer);
assignin('base', 'hil_align_length', uint32(numel(raw2)));
model = 'hil_video_live_align_test';
new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Align']);
set_param([model '/Align'], 'System', 'HilVideoLiveStateAligner', 'SimulateUsing', 'Interpreted execution', ...
          'RunId', 'ALIGN', 'StateSize', '3', 'Capacity', '2');
values = {'hil_align_bytes', 'hil_align_length', 'true', '[1;2;3]', 'true', '2', '1000'};
for k = 1:7
    path = [model '/Input' num2str(k)];
    add_block('simulink/Sources/Constant', path);
    set_param(path, 'Value', values{k});
end
for k = 1:4
    path = [model '/Output' num2str(k)];
    add_block('simulink/Sinks/To Workspace', path);
    set_param(path, 'VariableName', ['hil_align_output_' num2str(k)], 'SaveFormat', 'Array');
end
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01', 'StopTime', '0');
set_param(model, 'SimulationCommand', 'update');
for k = 1:7, add_line(model, ['Input' num2str(k) '/1'], ['Align/' num2str(k)]); end
for k = 1:4, add_line(model, ['Align/' num2str(k)], ['Output' num2str(k) '/1']); end
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
assert(out.get('hil_align_output_2'));
assert(isequal(reshape(out.get('hil_align_output_1'), [], 1), state));
assert(out.get('hil_align_output_3') == 2 && out.get('hil_align_output_4') == 1000);
end
