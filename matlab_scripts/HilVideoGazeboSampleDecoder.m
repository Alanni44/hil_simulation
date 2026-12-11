classdef HilVideoGazeboSampleDecoder < matlab.System & matlab.system.mixin.Propagates
    % 解析 Gazebo 世界步诊断状态；不把它当作 C 模型或经认证的同步状态。
    properties (Nontunable)
        ExpectedEntity = 'camera_carrier'
    end
    methods
        function obj = HilVideoGazeboSampleDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function [state, valid, simNs] = stepImpl(obj, seiBytes, seiLength, frameValid)
            state = zeros(13, 1); valid = false; simNs = 0;
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoGazeboSampleDecoder:Length', 'SEI 长度无效。');
            end
            meta = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(meta, 'gazebo_sampled_state'), return; end
            sample = meta.gazebo_sampled_state;
            if ~isfield(meta, 'schema') || ~strcmp(meta.schema, 'HIL_VIDEO_LIVE_SEI_V1') || ...
                    ~isfield(meta, 'frame_sim_time_ns') || ...
                    ~strcmp(sample.source, 'GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC') || ...
                    ~strcmp(sample.entity, obj.ExpectedEntity) || ~strcmp(sample.frame, 'GAZEBO_WORLD') || ...
                    sample.synchronization_qualified || sample.frame_sim_time_ns ~= meta.frame_sim_time_ns || ...
                    sample.state_sim_time_ns ~= meta.frame_sim_time_ns || ...
                    meta.frame_sim_time_ns < 0 || meta.frame_sim_time_ns >= flintmax || ...
                    fix(meta.frame_sim_time_ns) ~= meta.frame_sim_time_ns
                error('HilVideoGazeboSampleDecoder:State', 'Gazebo 状态来源、时间或实体不匹配。');
            end
            state = sample.state(:);
            if ~isequal(size(state), [13 1]) || any(~isfinite(state))
                error('HilVideoGazeboSampleDecoder:State', 'Gazebo 状态向量无效。');
            end
            valid = true; simNs = double(meta.frame_sim_time_ns);
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 3; end
        function [a,b,c] = getOutputSizeImpl(~), a = [13 1]; b = [1 1]; c = [1 1]; end
        function [a,b,c] = getOutputDataTypeImpl(~), a = 'double'; b = 'logical'; c = 'double'; end
        function [a,b,c] = isOutputComplexImpl(~), a = false; b = false; c = false; end
        function [a,b,c] = isOutputFixedSizeImpl(~), a = true; b = true; c = true; end
    end
end
