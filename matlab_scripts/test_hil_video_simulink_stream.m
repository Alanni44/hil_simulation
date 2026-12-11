function test_hil_video_simulink_stream(port, readyFile, resultFile, useOdom, useAnnotations, maxAnnotations, maxLabelBytes, runId, useGazeboState, useGazeboModel, modelName, inputSchema, useSshModel)
% 独立 Simulink 模型接收一帧；不修改已有模型，不代表实时验收。
if nargin < 4, useOdom = false; end
if nargin < 5, useAnnotations = false; end
if nargin < 6, maxAnnotations = 32; end
if nargin < 7, maxLabelBytes = 4096; end
if nargin < 8, runId = 'R1'; end
if nargin < 9, useGazeboState = false; end
if nargin < 10, useGazeboModel = false; end
if nargin < 11, modelName = 'quadrotor_hil'; end
if nargin < 12, inputSchema = ''; end
if nargin < 13, useSshModel = false; end
model = 'hil_video_stream_smoke';
new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
block = [model '/Receiver'];
add_block('simulink/User-Defined Functions/MATLAB System', block);
set_param(block, 'System', 'HilVideoReceiver', 'SimulateUsing', 'Interpreted execution', ...
          'Port', num2str(port), 'RunId', runId);
if useOdom
    set_param(block, 'ExpectedOdomPoseFrame', 'world', 'ExpectedOdomTwistFrame', 'body', ...
              'MaxOdomAgeNs', '1000000');
end
add_block('simulink/Sinks/Stop Simulation', [model '/Stop']);
for index = [2 3]
    add_block('simulink/Sinks/Terminator', [model '/Terminator' num2str(index)]);
end
names = {'y', 'valid', 'index', 'simns', 'rtp', 'flight', 'statevalid', 'statesource', 'stateage', 'sei', 'seilen'};
ports = [1 4 5 6 7 8 9 10 11 12 13];
for index = 1:numel(names)
    path = [model '/Log' names{index}];
    add_block('simulink/Sinks/To Workspace', path);
    set_param(path, 'VariableName', ['hil_' names{index}], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
end
if useAnnotations
    add_block('simulink/User-Defined Functions/MATLAB System', [model '/AnnotationDecoder']);
    set_param([model '/AnnotationDecoder'], 'System', 'HilVideoAnnotationDecoder', 'SimulateUsing', 'Interpreted execution');
    set_param([model '/AnnotationDecoder'], 'MaxAnnotations', num2str(maxAnnotations), 'MaxLabelBytes', num2str(maxLabelBytes));
    for index = 1:7
        path = [model '/LogAnnotation' num2str(index)];
        add_block('simulink/Sinks/To Workspace', path);
        set_param(path, 'VariableName', ['hil_annotation_' num2str(index)], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
    end
end
if useGazeboState
    add_block('simulink/User-Defined Functions/MATLAB System', [model '/GazeboState']);
    set_param([model '/GazeboState'], 'System', 'HilVideoGazeboSampleDecoder', 'SimulateUsing', 'Interpreted execution');
    for index = 1:3
        path = [model '/LogGazeboState' num2str(index)];
        add_block('simulink/Sinks/To Workspace', path);
        set_param(path, 'VariableName', ['hil_gazebo_state_' num2str(index)], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
    end
end
if useGazeboModel
    add_block('simulink/User-Defined Functions/MATLAB System', [model '/GazeboModel']);
    set_param([model '/GazeboModel'], 'System', 'HilVideoGazeboModelDecoder', 'SimulateUsing', 'Interpreted execution', ...
              'ExpectedModel', modelName);
    for index = 1:4
        path = [model '/LogGazeboModel' num2str(index)];
        add_block('simulink/Sinks/To Workspace', path);
        set_param(path, 'VariableName', ['hil_gazebo_model_' num2str(index)], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
    end
end
if ~isempty(inputSchema)
    add_block('simulink/User-Defined Functions/MATLAB System', [model '/GazeboInput']);
    set_param([model '/GazeboInput'], 'System', 'HilVideoGazeboInputDecoder', 'SimulateUsing', 'Interpreted execution', ...
              'ExpectedModel', modelName, 'ExpectedInputSchema', inputSchema);
    for index = 1:3
        path = [model '/LogGazeboInput' num2str(index)];
        add_block('simulink/Sinks/To Workspace', path);
        set_param(path, 'VariableName', ['hil_gazebo_input_' num2str(index)], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
    end
end
if useSshModel
    add_block('simulink/User-Defined Functions/MATLAB System', [model '/SshModel']);
    set_param([model '/SshModel'], 'System', 'HilVideoSshObservationDecoder', 'SimulateUsing', 'Interpreted execution');
    for index = 1:5
        path = [model '/LogSshModel' num2str(index)];
        add_block('simulink/Sinks/To Workspace', path);
        set_param(path, 'VariableName', ['hil_ssh_model_' num2str(index)], 'SaveFormat', 'Array', 'MaxDataPoints', '1');
    end
end
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', ...
          'FixedStep', '0.01', 'StopTime', '30', 'EnablePacing', 'on');
set_param(model, 'SimulationCommand', 'update');
for index = [2 3]
    add_line(model, ['Receiver/' num2str(index)], ['Terminator' num2str(index) '/1']);
end
for index = 1:numel(names)
    add_line(model, ['Receiver/' num2str(ports(index))], ['Log' names{index} '/1'], 'autorouting', 'on');
end
add_line(model, 'Receiver/4', 'Stop/1', 'autorouting', 'on');
if useAnnotations
    for index = 1:3
        inputs = [12 13 4];
        add_line(model, ['Receiver/' num2str(inputs(index))], ['AnnotationDecoder/' num2str(index)], 'autorouting', 'on');
    end
    for index = 1:7
        add_line(model, ['AnnotationDecoder/' num2str(index)], ['LogAnnotation' num2str(index) '/1'], 'autorouting', 'on');
    end
end
if useGazeboState
    inputs = [12 13 4];
    for index = 1:3
        add_line(model, ['Receiver/' num2str(inputs(index))], ['GazeboState/' num2str(index)], 'autorouting', 'on');
        add_line(model, ['GazeboState/' num2str(index)], ['LogGazeboState' num2str(index) '/1'], 'autorouting', 'on');
    end
end
if useGazeboModel
    inputs = [12 13 4];
    for index = 1:3
        add_line(model, ['Receiver/' num2str(inputs(index))], ['GazeboModel/' num2str(index)], 'autorouting', 'on');
    end
    for index = 1:4
        add_line(model, ['GazeboModel/' num2str(index)], ['LogGazeboModel' num2str(index) '/1'], 'autorouting', 'on');
    end
end
if ~isempty(inputSchema)
    inputs = [12 13 4];
    for index = 1:3
        add_line(model, ['Receiver/' num2str(inputs(index))], ['GazeboInput/' num2str(index)], 'autorouting', 'on');
        add_line(model, ['GazeboInput/' num2str(index)], ['LogGazeboInput' num2str(index) '/1'], 'autorouting', 'on');
    end
end
if useSshModel
    inputs = [12 13 4];
    for index = 1:3
        add_line(model, ['Receiver/' num2str(inputs(index))], ['SshModel/' num2str(index)], 'autorouting', 'on');
    end
    for index = 1:5
        add_line(model, ['SshModel/' num2str(index)], ['LogSshModel' num2str(index) '/1'], 'autorouting', 'on');
    end
end
set_param(model, 'StartFcn', sprintf("fid=fopen('%s','w'); fprintf(fid,'READY'); fclose(fid);", readyFile));
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
valid = out.get('hil_valid');
frameIndex = out.get('hil_index');
simNs = out.get('hil_simns');
rtp = out.get('hil_rtp');
y = out.get('hil_y');
flightState = out.get('hil_flight');
stateValid = out.get('hil_statevalid');
stateSource = out.get('hil_statesource');
stateAgeNs = out.get('hil_stateage');
seiBytes = out.get('hil_sei');
seiLength = out.get('hil_seilen');
assert(valid(end) == 1);
result = struct('frame_index', double(frameIndex(end)), 'sim_time_ns', double(simNs(end)), ...
                'rtp_timestamp', double(rtp(end)), 'y_first', double(y(1,1,end)), ...
                'sei_json', native2unicode(reshape(uint8(seiBytes(1:double(seiLength(end)))), 1, []), 'UTF-8'), ...
                'flight_state', double(flightState(:)), 'state_valid', logical(stateValid(end)), ...
                'state_source', double(stateSource(end)), 'state_age_ns', double(stateAgeNs(end)));
if useAnnotations
    annotationStatus = out.get('hil_annotation_1'); annotationCount = out.get('hil_annotation_2');
    annotationBoxes = out.get('hil_annotation_3'); annotationBoxValid = out.get('hil_annotation_4');
    annotationBytes = out.get('hil_annotation_5'); annotationOffsets = out.get('hil_annotation_6');
    annotationLengths = out.get('hil_annotation_7');
    result.annotation_status = double(annotationStatus(end));
    result.annotation_count = double(annotationCount(end));
    result.annotation_first_box = double(reshape(annotationBoxes(:, 1, end), [], 1));
    result.annotation_first_box_valid = logical(annotationBoxValid(1, end));
    start = double(annotationOffsets(1, end)) + 1;
    length = double(annotationLengths(1, end));
    result.annotation_first_label = native2unicode(reshape(uint8(annotationBytes(start:start+length-1, end)), 1, []), 'UTF-8');
end
if useGazeboState
    gazeboState = out.get('hil_gazebo_state_1');
    gazeboValid = out.get('hil_gazebo_state_2');
    gazeboTime = out.get('hil_gazebo_state_3');
    result.gazebo_state = double(gazeboState(:));
    result.gazebo_state_valid = logical(gazeboValid(end));
    result.gazebo_state_time_ns = double(gazeboTime(end));
end
if useGazeboModel
    modelState = out.get('hil_gazebo_model_1'); modelValid = out.get('hil_gazebo_model_2');
    modelStep = out.get('hil_gazebo_model_3'); modelTime = out.get('hil_gazebo_model_4');
    result.gazebo_model_state = double(modelState(:)); result.gazebo_model_valid = logical(modelValid(end));
    result.gazebo_model_step = double(modelStep(end)); result.gazebo_model_time_ns = double(modelTime(end));
end
if ~isempty(inputSchema)
    inputSequence = out.get('hil_gazebo_input_1'); inputStep = out.get('hil_gazebo_input_2');
    inputValid = out.get('hil_gazebo_input_3');
    result.gazebo_input_sequence = double(inputSequence(end));
    result.gazebo_input_step = double(inputStep(end)); result.gazebo_input_valid = logical(inputValid(end));
end
if useSshModel
    modelBytes = out.get('hil_ssh_model_1'); modelLength = out.get('hil_ssh_model_2');
    planned = out.get('hil_ssh_model_3'); observed = out.get('hil_ssh_model_4'); modelValid = out.get('hil_ssh_model_5');
    result.ssh_model_state = jsondecode(native2unicode(reshape(uint8(modelBytes(1:double(modelLength(end)))), 1, []), 'UTF-8'));
    result.ssh_model_planned_step = double(planned(end)); result.ssh_model_observed_step = double(observed(end));
    result.ssh_model_valid = logical(modelValid(end));
end
fid = fopen(resultFile, 'w');
assert(fid >= 0);
fprintf(fid, '%s', jsonencode(result));
fclose(fid);
end
