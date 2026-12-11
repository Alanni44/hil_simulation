classdef HilGazeboModelInput < matlab.System & matlab.system.mixin.Propagates
    % 非实时 Gazebo 模型输入；回执不认证来源，也不证明硬件同步。
    properties (Nontunable)
        Topic = '/gazebo/hil_city/hil/model_adapter_input'
        InputSchema = ''
        InputSize = 4
        Launcher = ''
    end
    properties (Access = private)
        Process
        Script
        LastSequence
        Status
        AppliedStep
    end
    methods
        function obj = HilGazeboModelInput(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~ischar(obj.Topic) || isempty(strtrim(obj.Topic)) || ...
                    ~ischar(obj.InputSchema) || isempty(strtrim(obj.InputSchema)) || ...
                    ~isempty(regexp(obj.InputSchema, '\s', 'once')) || ...
                    ~isnumeric(obj.InputSize) || ~isscalar(obj.InputSize) || ...
                    ~isfinite(obj.InputSize) || obj.InputSize < 1 || obj.InputSize > 32 || ...
                    fix(obj.InputSize) ~= obj.InputSize || ~ischar(obj.Launcher)
                error('HilGazeboModelInput:Config', '话题、输入格式、维数或启动脚本无效。');
            end
        end
        function setupImpl(obj)
            if isempty(obj.Launcher)
                obj.Script = fullfile(fileparts(fileparts(mfilename('fullpath'))), 'scripts', 'gazebo_video_scene.sh');
            else
                obj.Script = obj.Launcher;
            end
            if exist(obj.Script, 'file') ~= 2
                error('HilGazeboModelInput:Launcher', 'Gazebo 启动脚本不存在。');
            end
            obj.Process = [];
            obj.LastSequence = 0;
            obj.Status = uint8(0);
            obj.AppliedStep = 0;
        end
        function [status, sequence, appliedStep] = stepImpl(obj, values, requestedSequence, request)
            % 状态：0 未请求，1 等待回执，2 已应用，3 已拒绝，4 结果未知。
            completed = false;
            if ~isempty(obj.Process) && ~obj.Process.isAlive()
                scanner = javaObject('java.util.Scanner', obj.Process.getInputStream(), 'UTF-8');
                scanner.useDelimiter('\A');
                output = '';
                if scanner.hasNext(), output = char(scanner.next()); end
                scanner.close();
                tokens = regexp(output, '([^\s]+)\s+(\d+)\s+(APPLIED|REJECTED)\s+(\d+)\s*$', 'tokens', 'once');
                if ~isempty(tokens) && strcmp(tokens{1}, obj.InputSchema) && ...
                        str2double(tokens{2}) == obj.LastSequence
                    obj.AppliedStep = str2double(tokens{4});
                    if strcmp(tokens{3}, 'APPLIED') && obj.Process.exitValue() == 0
                        obj.Status = uint8(2);
                    elseif strcmp(tokens{3}, 'REJECTED')
                        obj.Status = uint8(3);
                    else
                        obj.Status = uint8(4);
                    end
                else
                    obj.Status = uint8(4);
                    warning('HilGazeboModelInput:Response', '输入结果未知，请勿盲目重试。进程输出：%s', output);
                end
                obj.Process = [];
                completed = true;
            end
            if request && (~isnumeric(requestedSequence) || ~isscalar(requestedSequence) || ...
                    ~isfinite(requestedSequence) || requestedSequence < 1 || ...
                    requestedSequence >= flintmax || fix(requestedSequence) ~= requestedSequence)
                error('HilGazeboModelInput:Input', '请求序号须为有效的正整数。');
            end
            if request && ~completed && isempty(obj.Process) && requestedSequence > obj.LastSequence
                if ~isnumeric(values) || numel(values) ~= obj.InputSize || any(~isfinite(values(:))) || ...
                        ~isreal(values)
                    error('HilGazeboModelInput:Input', '输入向量或请求序号无效。');
                end
                args = javaObject('java.util.ArrayList');
                command = {'bash', obj.Script, 'write-model-input', obj.Topic, obj.InputSchema, ...
                           sprintf('%.0f', requestedSequence)};
                for k = 1:obj.InputSize, command{end + 1} = sprintf('%.17g', values(k)); end %#ok<AGROW>
                for k = 1:numel(command), args.add(javaObject('java.lang.String', command{k})); end
                builder = javaObject('java.lang.ProcessBuilder', args);
                % MATLAB 自带库版本可能覆盖 Gazebo 依赖；只清理子进程的搜索路径。
                environment = builder.environment();
                environment.remove(javaObject('java.lang.String', 'LD_LIBRARY_PATH'));
                builder.redirectErrorStream(true);
                obj.Process = builder.start();
                obj.LastSequence = double(requestedSequence);
                obj.AppliedStep = 0;
                obj.Status = uint8(1);
            end
            status = obj.Status; sequence = obj.LastSequence; appliedStep = obj.AppliedStep;
        end
        function releaseImpl(obj)
            if ~isempty(obj.Process) && obj.Process.isAlive(), obj.Process.destroy(); end
            obj.Process = [];
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 3; end
        function [a,b,c] = getOutputSizeImpl(~), a = [1 1]; b = [1 1]; c = [1 1]; end
        function [a,b,c] = getOutputDataTypeImpl(~), a = 'uint8'; b = 'double'; c = 'double'; end
        function [a,b,c] = isOutputComplexImpl(~), a = false; b = false; c = false; end
        function [a,b,c] = isOutputFixedSizeImpl(~), a = true; b = true; c = true; end
    end
end
