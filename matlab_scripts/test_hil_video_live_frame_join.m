function test_hil_video_live_frame_join()
% 使用可区分的实际 YUV 缓冲验证状态先到、帧先到、替换和代次隔离。
y = uint8(ones(720, 1280)); u = uint8(2 * ones(360, 640)); v = uint8(3 * ones(360, 640));
state = [10; 20; 30];
[sei, n] = frame(1, 1, 1000);
join = HilVideoLiveFrameJoin('RunId', 'JOIN', 'StateSize', 3, 'StateCapacity', 2);
[~, ~, ~, valid] = step(join, y, u, v, true, 1, sei, n, state, false, 1, 1000);
assert(~valid);
[outY, outU, outV, valid, idx, epoch, stamp, outState, outSei, outN, dropped] = ...
    step(join, y, u, v, false, 0, sei, n, state, true, 1, 1000);
assert(valid && idx == 1 && epoch == 1 && stamp == 1000 && dropped == 0);
assert(isequal(outY, y) && isequal(outU, u) && isequal(outV, v) && isequal(outState, state));
assert(outN == n && isequal(outSei, sei));
[sei2, n2] = frame(2, 1, 2000);
step(join, y, u, v, false, 0, sei2, n2, state + 1, true, 1, 2000);
[~, ~, ~, valid, idx, ~, ~, outState] = step(join, y, u, v, true, 2, sei2, n2, state, false, 1, 0);
assert(valid && idx == 2 && isequal(outState, state + 1));
[sei3, n3] = frame(3, 1, 3000); [sei4, n4] = frame(4, 1, 4000);
step(join, y, u, v, true, 3, sei3, n3, state, false, 1, 0);
[~, ~, ~, valid, ~, ~, ~, ~, ~, ~, dropped] = step(join, y, u, v, true, 4, sei4, n4, state, false, 1, 0);
assert(~valid && dropped == 1);
[~, ~, ~, valid, ~, ~, ~, ~, ~, ~, dropped] = step(join, y, u, v, true, 3, sei3, n3, state, false, 1, 0);
assert(~valid && dropped == 2); % 迟到旧帧不能覆盖正在等待的较新帧。
[~, ~, ~, valid] = step(join, y, u, v, false, 0, sei3, n3, state, true, 1, 3000);
assert(~valid);
[~, ~, ~, valid, idx] = step(join, y, u, v, false, 0, sei4, n4, state, true, 1, 4000);
assert(valid && idx == 4);
[sei5, n5] = frame(5, 1, 5000);
step(join, y, u, v, true, 5, sei5, n5, state, false, 1, 0);
[~, ~, ~, valid, ~, ~, ~, ~, ~, ~, dropped] = step(join, y, u, v, false, 0, sei5, n5, state, true, 2, 5000);
assert(~valid && dropped == 3); % 代次切换清除旧帧。
release(join);

% 新帧与迟到旧状态同时到达时，不能先输出旧帧，也不能复用旧状态。
join = HilVideoLiveFrameJoin('RunId', 'JOIN', 'StateSize', 3, 'StateCapacity', 2);
[oldSei, oldN] = frame(1, 1, 1000);
[newSei, newN] = frame(2, 2, 1000);
step(join, y, u, v, true, 1, oldSei, oldN, state, false, 1, 0);
[~, ~, ~, valid, ~, ~, ~, ~, ~, ~, dropped] = ...
    step(join, y, u, v, true, 2, newSei, newN, state, true, 1, 1000);
assert(~valid && dropped == 1);
[~, ~, ~, valid, idx, epoch, ~, outState] = ...
    step(join, y, u, v, false, 0, newSei, newN, state + 1, true, 2, 1000);
assert(valid && idx == 2 && epoch == 2 && isequal(outState, state + 1));
release(join);

% 同时验证 MATLAB System 可作为 Simulink 块编译并输出配对帧。
[sei, n] = frame(1, 1, 1000);
assignin('base', 'hil_join_y', y); assignin('base', 'hil_join_u', u); assignin('base', 'hil_join_v', v);
assignin('base', 'hil_join_sei', sei); assignin('base', 'hil_join_length', n);
model = 'hil_video_live_join_test'; new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Join']);
set_param([model '/Join'], 'System', 'HilVideoLiveFrameJoin', 'SimulateUsing', 'Interpreted execution', ...
          'RunId', 'JOIN', 'StateSize', '3', 'StateCapacity', '2');
values = {'hil_join_y','hil_join_u','hil_join_v','true','1','hil_join_sei','hil_join_length','[10;20;30]','true','1','1000'};
for k = 1:11
    path = [model '/Input' num2str(k)]; add_block('simulink/Sources/Constant', path); set_param(path, 'Value', values{k});
    path = [model '/Output' num2str(k)]; add_block('simulink/Sinks/To Workspace', path);
    set_param(path, 'VariableName', ['hil_join_output_' num2str(k)], 'SaveFormat', 'Array');
end
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01', 'StopTime', '0');
set_param(model, 'SimulationCommand', 'update');
for k = 1:11, add_line(model, ['Input' num2str(k) '/1'], ['Join/' num2str(k)]); end
for k = 1:11, add_line(model, ['Join/' num2str(k)], ['Output' num2str(k) '/1']); end
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
assert(out.get('hil_join_output_4') && out.get('hil_join_output_5') == 1);
assert(isequal(reshape(out.get('hil_join_output_8'), [], 1), state));
assert(isequal(reshape(out.get('hil_join_output_1'), 720, 1280), y));
end

function [buffer, length] = frame(index, epoch, stamp)
metadata = struct('schema', 'HIL_VIDEO_LIVE_SEI_V1', 'run_id', 'JOIN', 'frame_index', index, ...
                  'epoch', epoch, 'frame_sim_time_ns', stamp);
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
buffer = zeros(16384, 1, 'uint8'); buffer(1:numel(raw)) = raw(:); length = uint32(numel(raw));
end
