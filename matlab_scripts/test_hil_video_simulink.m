function test_hil_video_simulink()
% 内存中建立并运行最小 Simulink 模型，不保存生成模型文件。
model = 'hil_video_receiver_smoke';
new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
block = [model '/Receiver'];
add_block('simulink/User-Defined Functions/MATLAB System', block);
set_param(block, 'System', 'HilVideoReceiver', 'SimulateUsing', 'Interpreted execution', 'Port', '19091');
for index = 1:13
    name = [model '/Terminator' num2str(index)];
    add_block('simulink/Sinks/Terminator', name);
end
set_param(model, 'SimulationCommand', 'update');
for index = 1:13
    add_line(model, ['Receiver/' num2str(index)], ['Terminator' num2str(index) '/1']);
end
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', ...
          'FixedStep', '0.01', 'StopTime', '0.02');
sim(model);
end
