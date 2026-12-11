function test_generate_hil_gazebo_receiver()
% 用真实 Simulink 创建并编译接收模型，确认不会覆盖已存在文件。
directory = tempname; mkdir(directory);
path = fullfile(directory, 'hil_gazebo_receiver_test.slx');
created = generate_hil_gazebo_receiver(path, 'DEMO', 19009, 'camera_carrier');
assert(strcmp(created, path) && exist(path, 'file') == 2);
try
    generate_hil_gazebo_receiver(path, 'DEMO', 19009, 'camera_carrier');
    error('test_generate_hil_gazebo_receiver:Expected', '生成器覆盖了已有文件。');
catch exception
    assert(strcmp(exception.identifier, 'generate_hil_gazebo_receiver:Output'));
end
load_system(path);
cleanup = onCleanup(@() close_system('hil_gazebo_receiver_test', 0)); %#ok<NASGU>
outputs = find_system('hil_gazebo_receiver_test', 'SearchDepth', 1, 'BlockType', 'Outport');
assert(numel(outputs) == 14);
set_param('hil_gazebo_receiver_test', 'SimulationCommand', 'update');
modelConfig = struct('Name', 'fixed_wing_example', 'Schema', 'FIXED_WING_STATE_V1', 'StateSize', 7);
configuredPath = fullfile(directory, 'hil_gazebo_generic_test.slx');
generate_hil_gazebo_receiver(configuredPath, 'DEMO', 19010, 'camera_carrier', modelConfig);
load_system(configuredPath);
cleanup2 = onCleanup(@() close_system('hil_gazebo_generic_test', 0)); %#ok<NASGU>
outputs = find_system('hil_gazebo_generic_test', 'SearchDepth', 1, 'BlockType', 'Outport');
assert(numel(outputs) == 18);
decoder = 'hil_gazebo_generic_test/ModelDecoder';
assert(strcmp(get_param(decoder, 'ExpectedModel'), modelConfig.Name));
assert(strcmp(get_param(decoder, 'ExpectedSchema'), modelConfig.Schema));
assert(strcmp(get_param(decoder, 'StateSize'), '7'));
set_param('hil_gazebo_generic_test', 'SimulationCommand', 'update');
state = struct('name', modelConfig.Name, 'schema', modelConfig.Schema, 'step', 2, 'origin_ns', 0, ...
               'state', (1:7)', 'source', 'GAZEBO_LOCKSTEP_ADAPTER_DIAGNOSTIC');
sample = struct('source', 'GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC', 'synchronization_qualified', false, ...
                'frame_sim_time_ns', 2000000, 'state_sim_time_ns', 2000000, 'model', state);
meta = struct('schema', 'HIL_VIDEO_LIVE_SEI_V1', 'frame_sim_time_ns', 2000000, 'gazebo_sampled_state', sample);
raw = uint8(unicode2native(jsonencode(meta), 'UTF-8')); buffer = zeros(16384, 1, 'uint8'); buffer(1:numel(raw)) = raw(:);
decoderObject = HilVideoGazeboModelDecoder('ExpectedModel', modelConfig.Name, 'ExpectedSchema', modelConfig.Schema, 'StateSize', 7);
[actual, valid, stepNo, timeNs] = step(decoderObject, buffer, uint32(numel(raw)), true);
assert(valid && stepNo == 2 && timeNs == 2000000 && isequal(actual, (1:7)'));
release(decoderObject);

% 指定输入格式时，模板提供模型输入序号和生效步；不改变旧版输出数量。
modelConfig.InputSchema = 'FIXED_WING_AXIS_COMMAND_4_V1';
inputPath = fullfile(directory, 'hil_gazebo_input_test.slx');
generate_hil_gazebo_receiver(inputPath, 'DEMO', 19011, 'camera_carrier', modelConfig);
load_system(inputPath);
cleanup3 = onCleanup(@() close_system('hil_gazebo_input_test', 0)); %#ok<NASGU>
outputs = find_system('hil_gazebo_input_test', 'SearchDepth', 1, 'BlockType', 'Outport');
assert(numel(outputs) == 21);
assert(strcmp(get_param('hil_gazebo_input_test/InputDecoder', 'ExpectedInputSchema'), modelConfig.InputSchema));
set_param('hil_gazebo_input_test', 'SimulationCommand', 'update');
state.input_schema = modelConfig.InputSchema; state.input_sequence = 9; state.input_applied_step = 1;
sample.model = state; meta.gazebo_sampled_state = sample;
raw = uint8(unicode2native(jsonencode(meta), 'UTF-8')); buffer(:) = 0; buffer(1:numel(raw)) = raw(:);
inputDecoder = HilVideoGazeboInputDecoder('ExpectedModel', modelConfig.Name, 'ExpectedInputSchema', modelConfig.InputSchema);
[sequence, applied, inputValid] = step(inputDecoder, buffer, uint32(numel(raw)), true);
assert(inputValid && sequence == 9 && applied == 1);
state.input_applied_step = 3; sample.model = state; meta.gazebo_sampled_state = sample;
raw = uint8(unicode2native(jsonencode(meta), 'UTF-8')); buffer(:) = 0; buffer(1:numel(raw)) = raw(:);
try
    step(inputDecoder, buffer, uint32(numel(raw)), true);
    error('test_generate_hil_gazebo_receiver:Expected', '未来生效步未被拒绝。');
catch exception
    assert(strcmp(exception.identifier, 'HilVideoGazeboInputDecoder:State'));
end
release(inputDecoder);

% 只有显式提供输入维数时才生成非实时控制入口，旧模板保持不变。
modelConfig.InputSize = 4;
controlPath = fullfile(directory, 'hil_gazebo_control_test.slx');
generate_hil_gazebo_receiver(controlPath, 'DEMO', 19012, 'camera_carrier', modelConfig);
load_system(controlPath);
cleanup4 = onCleanup(@() close_system('hil_gazebo_control_test', 0)); %#ok<NASGU>
assert(numel(find_system('hil_gazebo_control_test', 'SearchDepth', 1, 'BlockType', 'Inport')) == 3);
assert(numel(find_system('hil_gazebo_control_test', 'SearchDepth', 1, 'BlockType', 'Outport')) == 24);
assert(strcmp(get_param('hil_gazebo_control_test/CommandRequestSequence', 'BlockType'), 'Outport'));
assert(strcmp(get_param('hil_gazebo_control_test/ModelInput', 'InputSchema'), modelConfig.InputSchema));
assert(strcmp(get_param('hil_gazebo_control_test/ModelInput', 'InputSize'), '4'));
set_param('hil_gazebo_control_test', 'SimulationCommand', 'update');

% 显式开启 EnablePacer 时接入 HilGazeboPacer 并关闭墙钟 EnablePacing。
modelConfig.EnablePacer = true;
modelConfig.PacerSampleTime = 0.05;
pacerPath = fullfile(directory, 'hil_gazebo_pacer_test.slx');
generate_hil_gazebo_receiver(pacerPath, 'DEMO', 19013, 'camera_carrier', modelConfig);
load_system(pacerPath);
cleanup5 = onCleanup(@() close_system('hil_gazebo_pacer_test', 0)); %#ok<NASGU>
assert(numel(find_system('hil_gazebo_pacer_test', 'SearchDepth', 1, 'BlockType', 'Outport')) == 29);
assert(strcmp(get_param('hil_gazebo_pacer_test', 'EnablePacing'), 'off'));
assert(strcmp(get_param('hil_gazebo_pacer_test/GazeboPacer', 'System'), 'HilGazeboPacer'));
assert(strcmp(get_param('hil_gazebo_pacer_test/PacerEpoch', 'BlockType'), 'Outport'));
set_param('hil_gazebo_pacer_test', 'SimulationCommand', 'update');
end
