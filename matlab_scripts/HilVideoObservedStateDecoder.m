classdef HilVideoObservedStateDecoder < matlab.System & matlab.system.mixin.Propagates
    % 解析迟到的模型状态观察；不将其当成视频计划步的同步状态。
    methods
        function obj = HilVideoObservedStateDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function [state, valid, source, plannedStep, observedStep, lateSteps] = stepImpl(~, seiBytes, seiLength, frameValid)
            state = zeros(13, 1);
            valid = false;
            source = uint8(0);
            plannedStep = 0;
            observedStep = 0;
            lateSteps = 0;
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoObservedStateDecoder:Length', 'SEI 长度无效。');
            end
            metadata = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(metadata, 'observed_flight_state'), return; end
            obs = metadata.observed_flight_state;
            if ~isfield(metadata, 'model_step') || ~isfield(metadata, 'observed_model_step') || ...
                    ~isfield(metadata, 'observed_lateness_steps') || ...
                    ~isfield(obs, 'synchronization_qualified') || obs.synchronization_qualified || ...
                    ~isfield(obs, 'snapshot') || obs.snapshot.model_step ~= obs.model_step || ...
                    ~(strcmp(obs.source, 'LOCAL_CCORE_STATE132') || strcmp(obs.source, 'RS422_DRAFT_CCORE_V2')) || ...
                    obs.planned_model_step ~= metadata.model_step || obs.model_step ~= metadata.observed_model_step || ...
                    obs.lateness_steps ~= metadata.observed_lateness_steps || ...
                    obs.model_step - obs.planned_model_step ~= obs.lateness_steps || obs.lateness_steps <= 0 || ...
                    obs.planned_model_step < 0 || obs.model_step < 0 || ...
                    any([obs.model_step, obs.planned_model_step] < 0) || ...
                    any([obs.model_step, obs.planned_model_step, obs.lateness_steps] >= flintmax) || ...
                    any(fix([obs.model_step, obs.planned_model_step, obs.lateness_steps]) ~= ...
                        [obs.model_step, obs.planned_model_step, obs.lateness_steps])
                error('HilVideoObservedStateDecoder:Step', '观察步号或迟到步差不一致。');
            end
            snapshot = obs.snapshot;
            if snapshot.model_step ~= obs.model_step
                error('HilVideoObservedStateDecoder:State', '观察快照与观察步号不一致。');
            end
            if strcmp(obs.source, 'LOCAL_CCORE_STATE132')
                source = uint8(1);
            elseif strcmp(obs.source, 'RS422_DRAFT_CCORE_V2')
                source = uint8(3);
            else
                error('HilVideoObservedStateDecoder:Source', '不支持的模型观察来源。');
            end
            state = [snapshot.position.north_m; snapshot.position.east_m; snapshot.position.down_m; ...
                     snapshot.vn_mps; snapshot.ve_mps; snapshot.vd_mps; ...
                     snapshot.orientation.q_w; snapshot.orientation.q_x; snapshot.orientation.q_y; snapshot.orientation.q_z; ...
                     snapshot.p_radps; snapshot.q_radps; snapshot.r_radps];
            if ~isequal(size(state), [13 1]) || any(~isfinite(state))
                error('HilVideoObservedStateDecoder:State', '模型观察状态数值无效。');
            end
            valid = true;
            plannedStep = double(obs.planned_model_step);
            observedStep = double(obs.model_step);
            lateSteps = double(obs.lateness_steps);
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 6; end
        function [a,b,c,d,e,f] = getOutputSizeImpl(~)
            a = [13 1]; b = [1 1]; c = [1 1]; d = [1 1]; e = [1 1]; f = [1 1];
        end
        function [a,b,c,d,e,f] = getOutputDataTypeImpl(~)
            a = 'double'; b = 'logical'; c = 'uint8'; d = 'double'; e = 'double'; f = 'double';
        end
        function [a,b,c,d,e,f] = isOutputComplexImpl(~)
            a = false; b = false; c = false; d = false; e = false; f = false;
        end
        function [a,b,c,d,e,f] = isOutputFixedSizeImpl(~)
            a = true; b = true; c = true; d = true; e = true; f = true;
        end
    end
end
