function test_hil_video_live_epoch_decoder()
% 实际 System 对象验证无帧、新旧代次及错误试验标识。
decoder = HilVideoLiveEpochDecoder('RunId', 'RESET');
meta = struct('schema', 'HIL_VIDEO_LIVE_SEI_V1', 'run_id', 'RESET', 'epoch', 0);
[buffer, n] = encode(meta);
[epoch, valid] = step(decoder, buffer, n, false);
assert(~valid && epoch == 0);
[epoch, valid] = step(decoder, buffer, n, true);
assert(valid && epoch == 0);
meta.epoch = 1; [buffer, n] = encode(meta);
[epoch, valid] = step(decoder, buffer, n, true);
assert(valid && epoch == 1);
meta.run_id = 'OTHER'; [buffer, n] = encode(meta);
try
    step(decoder, buffer, n, true);
    error('test_hil_video_live_epoch_decoder:Expected', '错误试验 ID 未被拒绝。');
catch exception
    assert(strcmp(exception.identifier, 'HilVideoLiveEpochDecoder:Epoch'));
end
release(decoder);

% 验证作为独立 Simulink 块的端口与输出。
meta.run_id = 'RESET'; meta.epoch = 1; [buffer, n] = encode(meta);
assignin('base', 'hil_epoch_test_sei', buffer); assignin('base', 'hil_epoch_test_length', n);
model = 'hil_video_epoch_decoder_test'; new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Decoder']);
set_param([model '/Decoder'], 'System', 'HilVideoLiveEpochDecoder', 'SimulateUsing', 'Interpreted execution', 'RunId', 'RESET');
values = {'hil_epoch_test_sei', 'hil_epoch_test_length', 'true'};
for k = 1:3
    name = [model '/Input' num2str(k)]; add_block('simulink/Sources/Constant', name); set_param(name, 'Value', values{k});
end
for k = 1:2
    name = [model '/Output' num2str(k)]; add_block('simulink/Sinks/To Workspace', name);
    set_param(name, 'VariableName', ['hil_epoch_output_' num2str(k)], 'SaveFormat', 'Array');
end
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01', 'StopTime', '0');
set_param(model, 'SimulationCommand', 'update');
for k = 1:3, add_line(model, ['Input' num2str(k) '/1'], ['Decoder/' num2str(k)]); end
for k = 1:2, add_line(model, ['Decoder/' num2str(k)], ['Output' num2str(k) '/1']); end
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
assert(out.get('hil_epoch_output_1') == 1 && out.get('hil_epoch_output_2'));
end

function [buffer, n] = encode(meta)
raw = uint8(unicode2native(jsonencode(meta), 'UTF-8'));
buffer = zeros(16384, 1, 'uint8'); buffer(1:numel(raw)) = raw(:); n = uint32(numel(raw));
end
