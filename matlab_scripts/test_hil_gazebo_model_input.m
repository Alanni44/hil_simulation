function test_hil_gazebo_model_input()
% 需在隔离 Gazebo 四旋翼场景运行时调用，不连接正式飞控。
input = HilGazeboModelInput('InputSchema', 'MOTOR_COMMAND_4_V1', 'InputSize', 4);
cleanup = onCleanup(@() release(input)); %#ok<NASGU>
[status, sequence, applied] = step(input, zeros(4, 1), 1, true);
assert(status == 1 && sequence == 1 && applied == 0);
deadline = tic;
while status == 1 && toc(deadline) < 15
    pause(0.05);
    [status, sequence, applied] = step(input, zeros(4, 1), 1, true);
end
assert(status == 2 && sequence == 1 && applied > 0, ...
       '模型输入未返回应用回执：status=%d sequence=%.0f step=%.0f。', status, sequence, applied);
fprintf('SIMULINK_GAZEBO_INPUT_APPLIED sequence=%.0f step=%.0f\n', sequence, applied);

% MATLAB System 块以真实 Simulink 编译，输入为模型自定义维数的向量。
model = 'hil_gazebo_model_input_test';
new_system(model);
cleanupModel = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Input']);
set_param([model '/Input'], 'System', 'HilGazeboModelInput', 'SimulateUsing', 'Interpreted execution', ...
          'InputSchema', 'MOTOR_COMMAND_4_V1', 'InputSize', '4');
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01');
set_param(model, 'SimulationCommand', 'update');
add_block('simulink/Sources/Constant', [model '/Values'], 'Value', 'zeros(4,1)');
add_block('simulink/Sources/Constant', [model '/Sequence'], 'Value', '2');
add_block('simulink/Sources/Constant', [model '/Request'], 'Value', 'true');
add_line(model, 'Values/1', 'Input/1');
add_line(model, 'Sequence/1', 'Input/2');
add_line(model, 'Request/1', 'Input/3');
add_block('simulink/Sinks/To Workspace', [model '/Status'], 'VariableName', 'status_data', 'SaveFormat', 'Array');
add_block('simulink/Sinks/To Workspace', [model '/AppliedStep'], 'VariableName', 'applied_data', 'SaveFormat', 'Array');
add_block('simulink/Sinks/Terminator', [model '/UnusedSequence']);
add_line(model, 'Input/1', 'Status/1');
add_line(model, 'Input/2', 'UnusedSequence/1');
add_line(model, 'Input/3', 'AppliedStep/1');
set_param(model, 'StopTime', '10', 'EnablePacing', 'on', 'PacingRate', '1');
result = sim(model, 'ReturnWorkspaceOutputs', 'on');
statuses = result.get('status_data');
appliedSteps = result.get('applied_data');
assert(any(statuses == 2) && max(appliedSteps) > 0, 'Simulink 未观察到输入生效。');
fprintf('SIMULINK_BLOCK_INPUT_APPLIED sequence=2 step=%.0f\n', max(appliedSteps));
end
