function test_hil_video_simulink_reset_stream(port, readyFile, resultFile, directory)
% 使用真实接收模板，持续接收重置前后的 Gazebo 图像与状态。
path = fullfile(directory, 'hil_reset_stream_test.slx');
generate_hil_gazebo_receiver(path, 'RESET-SIMULINK', port, 'camera_carrier');
model = 'hil_reset_stream_test'; load_system(path);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
names = {'valid', 'epoch', 'epochvalid', 'time', 'statevalid', 'statetime'};
sources = {'Receiver/4', 'EpochDecoder/1', 'EpochDecoder/2', 'Receiver/6', 'GazeboState/2', 'GazeboState/3'};
for k = 1:numel(names)
    path = [model '/TestLog' names{k}];
    add_block('simulink/Sinks/To Workspace', path);
    set_param(path, 'VariableName', ['hil_reset_' names{k}], 'SaveFormat', 'Array');
    add_line(model, sources{k}, ['TestLog' names{k} '/1'], 'autorouting', 'on');
end
set_param(model, 'StopTime', '24', 'EnablePacing', 'on', 'SaveOutput', 'off');
set_param(model, 'StartFcn', sprintf("fid=fopen('%s','w'); fprintf(fid,'READY'); fclose(fid);", readyFile));
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
valid = logical(out.get('hil_reset_valid'));
epochs = double(out.get('hil_reset_epoch'));
epochValid = logical(out.get('hil_reset_epochvalid'));
frameTimes = double(out.get('hil_reset_time'));
stateValid = logical(out.get('hil_reset_statevalid'));
stateTimes = double(out.get('hil_reset_statetime'));
selected = valid & epochValid & stateValid;
assert(any(selected & epochs == 0) && any(selected & epochs == 1));
assert(all(frameTimes(selected) == stateTimes(selected)));
result = struct('epoch0_count', sum(selected & epochs == 0), 'epoch1_count', sum(selected & epochs == 1), ...
                'epoch0_last_ns', max(frameTimes(selected & epochs == 0)), ...
                'epoch1_first_ns', min(frameTimes(selected & epochs == 1)), 'state_times_match', true);
fid = fopen(resultFile, 'w'); assert(fid >= 0);
fprintf(fid, '%s', jsonencode(result)); fclose(fid);
end
