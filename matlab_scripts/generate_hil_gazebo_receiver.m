function modelPath = generate_hil_gazebo_receiver(modelPath, runId, port, entity, modelConfig)
% 生成独立的非实时 Gazebo 视频接收模型，不覆盖现有模型或文件。
% 输出图像、帧标识、SEI、发送端代次和同帧 Gazebo 世界状态。
% 可选 modelConfig 指定 Name、Schema、StateSize 及可选 InputSchema、InputSize、EnablePacer、PacerTopic、PacerSampleTime。
if nargin < 4, entity = 'camera_carrier'; end
if nargin < 5, modelConfig = []; end
if ~ischar(modelPath) || ~ischar(runId) || isempty(strtrim(runId)) || ...
        ~ischar(entity) || isempty(strtrim(entity)) || ~isscalar(port) || ...
        ~isnumeric(port) || ~isfinite(port) || port < 1 || port > 65535 || fix(port) ~= port
    error('generate_hil_gazebo_receiver:Config', '路径、试验 ID、端口或实体无效。');
end
if ~isempty(modelConfig)
    if ~isstruct(modelConfig) || ~isscalar(modelConfig) || ...
            ~all(isfield(modelConfig, {'Name', 'Schema', 'StateSize'})) || ...
            any(~ismember(fieldnames(modelConfig), {'Name', 'Schema', 'StateSize', 'InputSchema', 'InputSize', 'EnablePacer', 'PacerTopic', 'PacerSampleTime', 'Width', 'Height'})) || ...
            ~ischar(modelConfig.Name) || isempty(strtrim(modelConfig.Name)) || ...
            ~ischar(modelConfig.Schema) || isempty(strtrim(modelConfig.Schema)) || ...
            ~isnumeric(modelConfig.StateSize) || ~isscalar(modelConfig.StateSize) || ...
            ~isfinite(modelConfig.StateSize) || modelConfig.StateSize < 1 || modelConfig.StateSize > 32 || ...
            fix(modelConfig.StateSize) ~= modelConfig.StateSize || ...
            (isfield(modelConfig, 'InputSchema') && (~ischar(modelConfig.InputSchema) || isempty(strtrim(modelConfig.InputSchema)))) || ...
            (isfield(modelConfig, 'InputSize') && (~isfield(modelConfig, 'InputSchema') || ...
             ~isnumeric(modelConfig.InputSize) || ~isscalar(modelConfig.InputSize) || ...
             ~isfinite(modelConfig.InputSize) || modelConfig.InputSize < 1 || modelConfig.InputSize > 32 || ...
             fix(modelConfig.InputSize) ~= modelConfig.InputSize)) || ...
            (isfield(modelConfig, 'EnablePacer') && (~islogical(modelConfig.EnablePacer) || ~isscalar(modelConfig.EnablePacer))) || ...
            (isfield(modelConfig, 'PacerTopic') && (~ischar(modelConfig.PacerTopic) || isempty(strtrim(modelConfig.PacerTopic)))) || ...
            (isfield(modelConfig, 'PacerSampleTime') && (~isnumeric(modelConfig.PacerSampleTime) || ~isscalar(modelConfig.PacerSampleTime) || ...
             ~isfinite(modelConfig.PacerSampleTime) || modelConfig.PacerSampleTime <= 0 || modelConfig.PacerSampleTime > 10))
        error('generate_hil_gazebo_receiver:Config', '模型配置须包含有效的 Name、Schema 和 1–32 维 StateSize。');
    end
end
includeInput = ~isempty(modelConfig) && isfield(modelConfig, 'InputSchema');
includeControl = includeInput && isfield(modelConfig, 'InputSize');
includePacer = ~isempty(modelConfig) && isfield(modelConfig, 'EnablePacer') && modelConfig.EnablePacer;
[directory, name, extension] = fileparts(modelPath);
if isempty(directory), directory = pwd; end
if ~isfolder(directory) || ~strcmpi(extension, '.slx') || ~isvarname(name) || ...
        exist(modelPath, 'file') || bdIsLoaded(name)
    error('generate_hil_gazebo_receiver:Output', '需要现有目录内不存在的 SLX 路径及未加载的有效模型名称。');
end
modelPath = fullfile(directory, [name extension]);
new_system(name);
cleanup = onCleanup(@() close_system(name, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [name '/Receiver']);
recvArgs = {'System', 'HilVideoReceiver', 'SimulateUsing', 'Interpreted execution', ...
            'RunId', runId, 'Port', num2str(port), 'Position', [30 30 190 370]};
if ~isempty(modelConfig) && isfield(modelConfig, 'Width') && isfield(modelConfig, 'Height')
    recvArgs = [recvArgs {'Width', num2str(modelConfig.Width), 'Height', num2str(modelConfig.Height)}];
end
set_param([name '/Receiver'], recvArgs{:});
add_block('simulink/User-Defined Functions/MATLAB System', [name '/EpochDecoder']);
set_param([name '/EpochDecoder'], 'System', 'HilVideoLiveEpochDecoder', 'SimulateUsing', 'Interpreted execution', ...
          'RunId', runId, 'Position', [300 390 450 470]);
add_block('simulink/User-Defined Functions/MATLAB System', [name '/GazeboState']);
set_param([name '/GazeboState'], 'System', 'HilVideoGazeboSampleDecoder', 'SimulateUsing', 'Interpreted execution', ...
          'ExpectedEntity', entity, 'Position', [300 500 450 590]);
if ~isempty(modelConfig)
    add_block('simulink/User-Defined Functions/MATLAB System', [name '/ModelDecoder']);
    set_param([name '/ModelDecoder'], 'System', 'HilVideoGazeboModelDecoder', 'SimulateUsing', 'Interpreted execution', ...
              'ExpectedModel', modelConfig.Name, 'ExpectedSchema', modelConfig.Schema, ...
              'StateSize', num2str(modelConfig.StateSize), 'Position', [300 620 450 730]);
end
if includeInput
    add_block('simulink/User-Defined Functions/MATLAB System', [name '/InputDecoder']);
    set_param([name '/InputDecoder'], 'System', 'HilVideoGazeboInputDecoder', 'SimulateUsing', 'Interpreted execution', ...
              'ExpectedModel', modelConfig.Name, 'ExpectedInputSchema', modelConfig.InputSchema, ...
              'Position', [300 760 450 850]);
end
if includeControl
    add_block('simulink/User-Defined Functions/MATLAB System', [name '/ModelInput']);
    set_param([name '/ModelInput'], 'System', 'HilGazeboModelInput', 'SimulateUsing', 'Interpreted execution', ...
              'InputSchema', modelConfig.InputSchema, 'InputSize', num2str(modelConfig.InputSize), ...
              'Position', [300 920 450 1030]);
end
if includePacer
    add_block('simulink/User-Defined Functions/MATLAB System', [name '/GazeboPacer']);
    pacerArgs = {'System', 'HilGazeboPacer', 'SimulateUsing', 'Interpreted execution', 'Position', [300 1080 450 1200]};
    if isfield(modelConfig, 'PacerTopic')
        pacerArgs = [pacerArgs {'Topic', modelConfig.PacerTopic}];
    end
    if isfield(modelConfig, 'PacerSampleTime')
        pacerArgs = [pacerArgs {'SampleTime', num2str(modelConfig.PacerSampleTime)}];
    end
    set_param([name '/GazeboPacer'], pacerArgs{:});
    set_param(name, 'EnablePacing', 'off');
end
set_param(name, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01');
set_param(name, 'SimulationCommand', 'update');
for k = 1:3
    inputs = [12 13 4];
    add_line(name, ['Receiver/' num2str(inputs(k))], ['EpochDecoder/' num2str(k)], 'autorouting', 'on');
    add_line(name, ['Receiver/' num2str(inputs(k))], ['GazeboState/' num2str(k)], 'autorouting', 'on');
    if ~isempty(modelConfig)
        add_line(name, ['Receiver/' num2str(inputs(k))], ['ModelDecoder/' num2str(k)], 'autorouting', 'on');
    end
    if includeInput
        add_line(name, ['Receiver/' num2str(inputs(k))], ['InputDecoder/' num2str(k)], 'autorouting', 'on');
    end
end
names = {'Y','U','V','FrameValid','FrameIndex','FrameTimeNs','RtpTimestamp', ...
         'SeiBytes','SeiLength','Epoch','EpochValid','WorldState','WorldStateValid','WorldStateTimeNs'};
sources = {'Receiver/1','Receiver/2','Receiver/3','Receiver/4','Receiver/5','Receiver/6','Receiver/7', ...
           'Receiver/12','Receiver/13','EpochDecoder/1','EpochDecoder/2','GazeboState/1','GazeboState/2','GazeboState/3'};
if ~isempty(modelConfig)
    names = [names {'ModelState','ModelStateValid','ModelStep','ModelStateTimeNs'}];
    sources = [sources {'ModelDecoder/1','ModelDecoder/2','ModelDecoder/3','ModelDecoder/4'}];
end
if includeInput
    names = [names {'ModelInputSequence','ModelInputAppliedStep','ModelInputValid'}];
    sources = [sources {'InputDecoder/1','InputDecoder/2','InputDecoder/3'}];
end
if includeControl
    inputNames = {'CommandValues', 'CommandSequence', 'CommandRequest'};
    for k = 1:numel(inputNames)
        add_block('simulink/Sources/In1', [name '/' inputNames{k}], 'Position', [30 910+35*k 60 924+35*k]);
        if k == 1
            set_param([name '/' inputNames{k}], 'PortDimensions', num2str(modelConfig.InputSize));
        end
        add_line(name, [inputNames{k} '/1'], ['ModelInput/' num2str(k)], 'autorouting', 'on');
    end
    names = [names {'CommandStatus','CommandRequestSequence','CommandAppliedStep'}];
    sources = [sources {'ModelInput/1','ModelInput/2','ModelInput/3'}];
end
if includePacer
    names = [names {'PacerSimTimeNs','PacerPaused','PacerEpoch','PacerReset','PacerSkewNs'}];
    sources = [sources {'GazeboPacer/1','GazeboPacer/2','GazeboPacer/3','GazeboPacer/4','GazeboPacer/5'}];
end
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
