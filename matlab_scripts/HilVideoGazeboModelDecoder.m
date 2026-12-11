classdef HilVideoGazeboModelDecoder < matlab.System & matlab.system.mixin.Propagates
    % Gazebo 步进的隔离生成模型状态；不是正式 C 核心状态。
    properties (Nontunable)
        ExpectedModel = 'quadrotor_hil'
        ExpectedSchema = 'NED_FRD_MOTION13_V1'
        StateSize = 13
    end
    methods
        function obj = HilVideoGazeboModelDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~ischar(obj.ExpectedModel) || isempty(obj.ExpectedModel) || ...
                    ~ischar(obj.ExpectedSchema) || isempty(obj.ExpectedSchema) || ...
                    ~isscalar(obj.StateSize) || obj.StateSize < 1 || obj.StateSize > 32 || fix(obj.StateSize) ~= obj.StateSize
                error('HilVideoGazeboModelDecoder:Config', '模型、状态格式或长度无效。');
            end
        end
        function [state, valid, step, simNs] = stepImpl(obj, seiBytes, seiLength, frameValid)
            state = zeros(obj.StateSize, 1); valid = false; step = 0; simNs = 0;
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoGazeboModelDecoder:Length', 'SEI 长度无效。');
            end
            meta = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(meta, 'gazebo_sampled_state') || ~isfield(meta.gazebo_sampled_state, 'model'), return; end
            sample = meta.gazebo_sampled_state; model = sample.model;
            if ~strcmp(meta.schema, 'HIL_VIDEO_LIVE_SEI_V1') || ...
                    ~strcmp(sample.source, 'GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC') || sample.synchronization_qualified || ...
                    ~strcmp(model.source, 'GAZEBO_LOCKSTEP_ADAPTER_DIAGNOSTIC') || ...
                    ~strcmp(model.name, obj.ExpectedModel) || ~strcmp(model.schema, obj.ExpectedSchema) || ...
                    sample.frame_sim_time_ns ~= meta.frame_sim_time_ns || sample.state_sim_time_ns ~= meta.frame_sim_time_ns || ...
                    model.origin_ns < 0 || model.step < 1 || model.origin_ns >= flintmax || model.step >= flintmax || ...
                    fix(model.origin_ns) ~= model.origin_ns || fix(model.step) ~= model.step || ...
                    meta.frame_sim_time_ns >= flintmax || model.origin_ns + model.step * 1000000 ~= meta.frame_sim_time_ns
                error('HilVideoGazeboModelDecoder:State', '模型来源、格式、步号或时间不一致。');
            end
            state = model.state(:);
            if ~isequal(size(state), [obj.StateSize 1]) || any(~isfinite(state))
                error('HilVideoGazeboModelDecoder:State', '模型状态向量无效。');
            end
            valid = true; step = double(model.step); simNs = double(meta.frame_sim_time_ns);
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 4; end
        function [a,b,c,d] = getOutputSizeImpl(obj), a = [obj.StateSize 1]; b = [1 1]; c = [1 1]; d = [1 1]; end
        function [a,b,c,d] = getOutputDataTypeImpl(~), a = 'double'; b = 'logical'; c = 'double'; d = 'double'; end
        function [a,b,c,d] = isOutputComplexImpl(~), a = false; b = false; c = false; d = false; end
        function [a,b,c,d] = isOutputFixedSizeImpl(~), a = true; b = true; c = true; d = true; end
    end
end
