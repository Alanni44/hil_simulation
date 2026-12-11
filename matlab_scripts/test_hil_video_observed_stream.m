function test_hil_video_observed_stream(port, readyFile, resultFile, runId)
% 独立 Simulink 模型：接收视频，再解析迟到的模型状态观察。
model = 'hil_video_observed_state_test';
new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Receiver']);
set_param([model '/Receiver'], 'System', 'HilVideoReceiver', 'SimulateUsing', 'Interpreted execution', ...
          'Port', num2str(port), 'RunId', runId);
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Observed']);
set_param([model '/Observed'], 'System', 'HilVideoObservedStateDecoder', 'SimulateUsing', 'Interpreted execution');
for index = 1:13
    add_block('simulink/Sinks/Terminator', [model '/Terminator' num2str(index)]);
end
for index = [12 13 4]
    target = find([12 13 4] == index);
    add_line(model, ['Receiver/' num2str(index)], ['Observed/' num2str(target)], 'autorouting', 'on');
end
for index = [1 2 3 4 5 6 7 8 9 10 11]
    add_line(model, ['Receiver/' num2str(index)], ['Terminator' num2str(index) '/1'], 'autorouting', 'on');
end
for index = 1:6
    path = [model '/Output' num2str(index)];
    add_block('simulink/Sinks/To Workspace', path);
    set_param(path, 'VariableName', ['hil_late_' num2str(index)], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
    add_line(model, ['Observed/' num2str(index)], ['Output' num2str(index) '/1'], 'autorouting', 'on');
end
add_block('simulink/Sinks/Stop Simulation', [model '/Stop']);
add_line(model, 'Observed/2', 'Stop/1', 'autorouting', 'on');
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01', 'StopTime', '5');
set_param(model, 'SimulationCommand', 'update');
set_param(model, 'StartFcn', sprintf("fid=fopen('%s','w'); fprintf(fid,'READY'); fclose(fid);", readyFile));
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
value = out.get('hil_late_1'); valid = out.get('hil_late_2'); source = out.get('hil_late_3');
planned = out.get('hil_late_4'); actual = out.get('hil_late_5'); late = out.get('hil_late_6');
result = struct('state', double(value(:)), 'valid', logical(valid(end)), 'source', double(source(end)), ...
                'planned_step', double(planned(end)), 'observed_step', double(actual(end)), 'lateness_steps', double(late(end)));
fid = fopen(resultFile, 'w'); fwrite(fid, jsonencode(result), 'char'); fclose(fid);
end
