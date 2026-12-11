function modelPath = generate_hil_file_receiver(modelPath, runId, port)
% 生成文件视频的非实时接收模板，不覆盖现有文件或已加载模型。
if ~ischar(modelPath) || ~ischar(runId) || isempty(strtrim(runId)) || ...
        ~isnumeric(port) || ~isscalar(port) || ~isreal(port) || ~isfinite(port) || ...
        port < 1 || port > 65535 || fix(port) ~= port
    error('generate_hil_file_receiver:Config', '路径、试验 ID 或端口无效。');
end
[directory, name, extension] = fileparts(modelPath);
if isempty(directory), directory = pwd; end
if ~isfolder(directory) || ~strcmpi(extension, '.slx') || ~isvarname(name) || ...
        exist(modelPath, 'file') || bdIsLoaded(name)
    error('generate_hil_file_receiver:Output', '需要现有目录内不存在的 SLX 路径及未加载的有效模型名称。');
end
modelPath = fullfile(directory, [name extension]);
new_system(name);
cleanup = onCleanup(@() close_system(name, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [name '/Receiver']);
set_param([name '/Receiver'], 'System', 'HilVideoReceiver', 'SimulateUsing', 'Interpreted execution', ...
    'RunId', runId, 'Port', num2str(port), 'Position', [30 30 190 370]);
add_block('simulink/User-Defined Functions/MATLAB System', [name '/AnnotationDecoder']);
set_param([name '/AnnotationDecoder'], 'System', 'HilVideoAnnotationDecoder', ...
    'SimulateUsing', 'Interpreted execution', 'Position', [300 420 460 580]);
add_block('simulink/User-Defined Functions/MATLAB System', [name '/SshObservationDecoder']);
set_param([name '/SshObservationDecoder'], 'System', 'HilVideoSshObservationDecoder', ...
    'SimulateUsing', 'Interpreted execution', 'Position', [300 620 460 760]);
set_param(name, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01');
set_param(name, 'SimulationCommand', 'update');
inputs = [12 13 4];
for k = 1:3
    source = ['Receiver/' num2str(inputs(k))];
    add_line(name, source, ['AnnotationDecoder/' num2str(k)], 'autorouting', 'on');
    add_line(name, source, ['SshObservationDecoder/' num2str(k)], 'autorouting', 'on');
end
names = {'Y','U','V','FrameValid','FrameIndex','FrameTimeNs','RtpTimestamp','SeiBytes','SeiLength', ...
    'AnnotationStatus','AnnotationCount','AnnotationBoxes','AnnotationBoxValid','AnnotationLabelBytes', ...
    'AnnotationLabelOffsets','AnnotationLabelLengths','ModelStateJson','ModelStateJsonLength', ...
    'PlannedModelStep','ObservedModelStep','ModelObservationValid'};
sources = {'Receiver/1','Receiver/2','Receiver/3','Receiver/4','Receiver/5','Receiver/6','Receiver/7', ...
    'Receiver/12','Receiver/13','AnnotationDecoder/1','AnnotationDecoder/2','AnnotationDecoder/3', ...
    'AnnotationDecoder/4','AnnotationDecoder/5','AnnotationDecoder/6','AnnotationDecoder/7', ...
    'SshObservationDecoder/1','SshObservationDecoder/2','SshObservationDecoder/3', ...
    'SshObservationDecoder/4','SshObservationDecoder/5'};
for k = 1:numel(names)
    add_block('simulink/Sinks/Out1', [name '/' names{k}], 'Position', [650 20+35*k 680 34+35*k]);
    add_line(name, sources{k}, [names{k} '/1'], 'autorouting', 'on');
end
for k = 8:11
    terminator = [name '/UnusedReceiver' num2str(k)];
    add_block('simulink/Sinks/Terminator', terminator, 'Position', [300 15+35*k 320 35+35*k]);
    add_line(name, ['Receiver/' num2str(k)], ['UnusedReceiver' num2str(k) '/1'], 'autorouting', 'on');
end
save_system(name, modelPath);
end
