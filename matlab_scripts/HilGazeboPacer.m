classdef HilGazeboPacer < matlab.System & matlab.system.mixin.Propagates
    % 非实时 Gazebo 统一仿真时间 Pacer：以 Gazebo sim_time 驱动 Simulink 步进并跟随暂停与复位。
    properties (Nontunable)
        Topic = '/gazebo/hil_city/world_stats'
        SampleTime = 0.05
        MaxWaitSeconds = 15
        Launcher = ''
    end
    properties (Access = private)
        Process
        Reader
        LastSimNs
        BaseSimNs
        StepOffset
        LastPaused
        Epoch
    end
    methods
        function obj = HilGazeboPacer(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~ischar(obj.Topic) || isempty(strtrim(obj.Topic)) || ...
                    ~isnumeric(obj.SampleTime) || ~isscalar(obj.SampleTime) || ...
                    ~isfinite(obj.SampleTime) || obj.SampleTime <= 0 || obj.SampleTime > 10 || ...
                    ~isnumeric(obj.MaxWaitSeconds) || ~isscalar(obj.MaxWaitSeconds) || ...
                    ~isfinite(obj.MaxWaitSeconds) || obj.MaxWaitSeconds <= 0 || obj.MaxWaitSeconds > 300 || ...
                    ~ischar(obj.Launcher)
                error('HilGazeboPacer:Config', '话题、步长、超时或启动脚本无效。');
            end
        end

        function setupImpl(obj)
            if isempty(obj.Launcher)
                script = fullfile(fileparts(fileparts(mfilename('fullpath'))), 'scripts', 'gazebo_video_scene.sh');
            else
                script = obj.Launcher;
            end
            if exist(script, 'file') ~= 2
                error('HilGazeboPacer:Launcher', 'Gazebo 启动脚本不存在。');
            end
            args = javaObject('java.util.ArrayList');
            command = {'bash', script, 'read-world-stats', obj.Topic};
            for k = 1:numel(command), args.add(javaObject('java.lang.String', command{k})); end
            builder = javaObject('java.lang.ProcessBuilder', args);
            environment = builder.environment();
            environment.remove(javaObject('java.lang.String', 'LD_LIBRARY_PATH'));
            obj.Process = builder.start();
            isr = javaObject('java.io.InputStreamReader', obj.Process.getInputStream(), 'UTF-8');
            obj.Reader = javaObject('java.io.BufferedReader', isr);
            obj.LastSimNs = -1;
            obj.BaseSimNs = -1;
            obj.StepOffset = 0;
            obj.LastPaused = false;
            obj.Epoch = 0;
        end

        function [simNs, paused, epoch, resetDetected, skewNs] = stepImpl(obj)
            stepNs = round(obj.SampleTime * 1e9);
            deadline = tic;
            resetDetected = false;
            targetNs = -1;
            if obj.BaseSimNs >= 0
                targetNs = obj.BaseSimNs + obj.StepOffset * stepNs;
            end
            while true
                % 排空已到达的统计行，保留最新状态。
                gotNew = false;
                while obj.Reader.ready()
                    line = char(obj.Reader.readLine());
                    vals = sscanf(line, '%f %f %f %f');
                    if numel(vals) == 4 && all(isfinite(vals))
                        curNs = vals(1) * 1e9 + vals(2);
                        curPaused = (vals(3) ~= 0);
                        if obj.LastSimNs >= 0 && curNs < obj.LastSimNs
                            obj.Epoch = obj.Epoch + 1;
                            obj.BaseSimNs = curNs;
                            obj.StepOffset = 0;
                            targetNs = curNs;
                            resetDetected = true;
                        end
                        obj.LastSimNs = curNs;
                        obj.LastPaused = curPaused;
                        gotNew = true;
                    end
                end
                if obj.LastSimNs >= 0 && obj.BaseSimNs < 0
                    obj.BaseSimNs = obj.LastSimNs;
                    obj.StepOffset = 0;
                    targetNs = obj.BaseSimNs;
                end
                if obj.LastSimNs >= 0 && ~obj.LastPaused && (resetDetected || obj.LastSimNs >= targetNs)
                    break;
                end
                if ~obj.Process.isAlive()
                    error('HilGazeboPacer:Exited', 'Gazebo 仿真时钟读取进程已退出。');
                end
                if toc(deadline) > obj.MaxWaitSeconds
                    error('HilGazeboPacer:Timeout', '等待 Gazebo 仿真时间推进超时（可能持续处于暂停状态）。');
                end
                if ~gotNew
                    java.lang.Thread.sleep(2);
                end
            end
            simNs = obj.LastSimNs;
            paused = obj.LastPaused;
            epoch = obj.Epoch;
            skewNs = simNs - targetNs;
            obj.StepOffset = obj.StepOffset + 1;
        end

        function releaseImpl(obj)
            if ~isempty(obj.Reader)
                try obj.Reader.close(); catch, end
            end
            if ~isempty(obj.Process) && obj.Process.isAlive()
                obj.Process.destroy();
            end
            obj.Reader = [];
            obj.Process = [];
        end

        function sample = getSampleTimeImpl(obj)
            sample = createSampleTime(obj, 'Type', 'Discrete', 'SampleTime', obj.SampleTime);
        end
        function n = getNumInputsImpl(~), n = 0; end
        function n = getNumOutputsImpl(~), n = 5; end
        function [a,b,c,d,e] = getOutputSizeImpl(~), a=[1 1]; b=[1 1]; c=[1 1]; d=[1 1]; e=[1 1]; end
        function [a,b,c,d,e] = getOutputDataTypeImpl(~)
            a='double'; b='logical'; c='double'; d='logical'; e='double';
        end
        function [a,b,c,d,e] = isOutputComplexImpl(~), a=false; b=false; c=false; d=false; e=false; end
        function [a,b,c,d,e] = isOutputFixedSizeImpl(~), a=true; b=true; c=true; d=true; e=true; end
    end
end
