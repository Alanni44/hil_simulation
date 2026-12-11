function test_hil_video_control_roundtrip(port, readyFile, resultFile)
% 隔离场景：收到视频后提交示例输入，并从后续视频读取生效序号和步号。
model = 'hil_video_control_roundtrip_test';
new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Receiver']);
set_param([model '/Receiver'], 'System', 'HilVideoReceiver', 'SimulateUsing', 'Interpreted execution', ...
          'Port', num2str(port), 'RunId', 'CONTROL-ROUNDTRIP');
add_block('simulink/User-Defined Functions/MATLAB System', [model '/ModelDecoder']);
set_param([model '/ModelDecoder'], 'System', 'HilVideoGazeboModelDecoder', 'SimulateUsing', 'Interpreted execution', ...
          'ExpectedModel', 'quadrotor_hil', 'ExpectedSchema', 'NED_FRD_MOTION13_V1', 'StateSize', '13');
add_block('simulink/User-Defined Functions/MATLAB System', [model '/InputDecoder']);
set_param([model '/InputDecoder'], 'System', 'HilVideoGazeboInputDecoder', 'SimulateUsing', 'Interpreted execution', ...
          'ExpectedModel', 'quadrotor_hil', 'ExpectedInputSchema', 'MOTOR_COMMAND_4_V1');
add_block('simulink/User-Defined Functions/MATLAB System', [model '/ModelInput']);
set_param([model '/ModelInput'], 'System', 'HilGazeboModelInput', 'SimulateUsing', 'Interpreted execution', ...
          'InputSchema', 'MOTOR_COMMAND_4_V1', 'InputSize', '4');
add_block('simulink/Sources/Constant', [model '/CommandValues'], 'Value', 'zeros(4,1)');
add_block('simulink/Sources/Constant', [model '/CommandSequence'], 'Value', '1');
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', ...
          'FixedStep', '0.01', 'StopTime', '18', 'EnablePacing', 'on', 'PacingRate', '1');
set_param(model, 'SimulationCommand', 'update');
for index = 1:3
    source = [12 13 4];
    add_line(model, ['Receiver/' num2str(source(index))], ['ModelDecoder/' num2str(index)], 'autorouting', 'on');
    add_line(model, ['Receiver/' num2str(source(index))], ['InputDecoder/' num2str(index)], 'autorouting', 'on');
end
add_line(model, 'CommandValues/1', 'ModelInput/1', 'autorouting', 'on');
add_line(model, 'CommandSequence/1', 'ModelInput/2', 'autorouting', 'on');
% 唯一输入触发来源是实际接收的有效视频帧。
add_line(model, 'Receiver/4', 'ModelInput/3', 'autorouting', 'on');
names = {'valid','frame','time','model_valid','model_step','model_time', ...
         'input_sequence','input_step','input_valid','command_status','command_sequence','command_step'};
sources = {'Receiver/4','Receiver/5','Receiver/6','ModelDecoder/2','ModelDecoder/3','ModelDecoder/4', ...
           'InputDecoder/1','InputDecoder/2','InputDecoder/3','ModelInput/1','ModelInput/2','ModelInput/3'};
for index = 1:numel(names)
    block = [model '/Log_' names{index}];
    add_block('simulink/Sinks/To Workspace', block, 'VariableName', ['hil_' names{index}], 'SaveFormat', 'Array');
    add_line(model, sources{index}, ['Log_' names{index} '/1'], 'autorouting', 'on');
end
set_param(model, 'StartFcn', sprintf("fid=fopen('%s','w'); fprintf(fid,'READY'); fclose(fid);", readyFile));
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
valid = logical(out.get('hil_valid')); modelValid = logical(out.get('hil_model_valid'));
inputValid = logical(out.get('hil_input_valid'));
frames = out.get('hil_frame'); times = out.get('hil_time');
modelSteps = out.get('hil_model_step'); modelTimes = out.get('hil_model_time');
inputSequences = out.get('hil_input_sequence'); inputSteps = out.get('hil_input_step');
statuses = out.get('hil_command_status'); commandSequences = out.get('hil_command_sequence');
commandSteps = out.get('hil_command_step');
before = find(valid & modelValid & inputValid & inputSequences == 0, 1, 'first');
after = find(valid & modelValid & inputValid & inputSequences == 1, 1, 'first');
ack = find(statuses == 2 & commandSequences == 1, 1, 'first');
assert(~isempty(before) && ~isempty(after) && ~isempty(ack), '缺少输入前后的视频帧或输入应用回执。');
noCommandBeforeVideo = all(statuses(1:before-1) == 0) && all(commandSequences(1:before-1) == 0);
assert(noCommandBeforeVideo, '接收真实视频之前发生了模型输入。');
assert(after > before && inputSteps(after) == commandSteps(ack) && ...
       modelSteps(after) >= inputSteps(after) && modelTimes(after) == times(after), ...
       '视频模型步、帧时间或输入应用步不一致。');
result = struct('before_frame', double(frames(before)), 'before_model_step', double(modelSteps(before)), ...
    'after_frame', double(frames(after)), 'after_model_step', double(modelSteps(after)), ...
    'after_time_ns', double(times(after)), 'input_sequence', double(inputSequences(after)), ...
    'input_applied_step', double(inputSteps(after)), 'command_status', double(statuses(ack)), ...
    'command_sequence', double(commandSequences(ack)), 'command_applied_step', double(commandSteps(ack)), ...
    'matched_frames', double(sum(valid & modelValid & inputValid)), ...
    'no_command_before_video', noCommandBeforeVideo, 'hardware_sync', 'NOT_VERIFIED');
fid = fopen(resultFile, 'w'); assert(fid >= 0);
fprintf(fid, '%s', jsonencode(result)); fclose(fid);
end
