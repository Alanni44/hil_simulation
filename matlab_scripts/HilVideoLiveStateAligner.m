classdef HilVideoLiveStateAligner < matlab.System & matlab.system.mixin.Propagates
    % 非实时精确时间关联：调用方负责提供与相机相同时钟域和代次的模型状态。
    properties (Nontunable)
        RunId = 'R1'
        StateSize = 13
        Capacity = 512
    end
    properties (Access = private)
        Times
        States
        Epoch
        Next
    end
    methods
        function obj = HilVideoLiveStateAligner(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~ischar(obj.RunId) || isempty(strtrim(obj.RunId)) || ...
                    ~isscalar(obj.StateSize) || obj.StateSize < 1 || obj.StateSize > 4096 || fix(obj.StateSize) ~= obj.StateSize || ...
                    ~isscalar(obj.Capacity) || obj.Capacity < 1 || obj.Capacity > 65536 || fix(obj.Capacity) ~= obj.Capacity
                error('HilVideoLiveStateAligner:Config', '试验 ID、状态维度或缓存容量无效。');
            end
        end
        function setupImpl(obj)
            obj.resetImpl();
        end
        function resetImpl(obj)
            obj.Times = -ones(obj.Capacity, 1);
            obj.States = zeros(obj.StateSize, obj.Capacity);
            obj.Epoch = -1;
            obj.Next = 1;
        end
        function [matchedState, matched, frameEpoch, frameTime] = stepImpl(obj, seiBytes, seiLength, frameValid, ...
                state, stateValid, stateEpoch, stateTime)
            matchedState = zeros(obj.StateSize, 1);
            matched = false;
            frameEpoch = 0;
            frameTime = 0;
            if frameValid
                n = double(seiLength);
                if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                    error('HilVideoLiveStateAligner:Length', 'SEI 长度无效。');
                end
                metadata = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
                if ~isfield(metadata, 'schema') || ~strcmp(metadata.schema, 'HIL_VIDEO_LIVE_SEI_V1') || ...
                        ~isfield(metadata, 'run_id') || ~strcmp(metadata.run_id, obj.RunId) || ...
                        ~isfield(metadata, 'epoch') || ~isfield(metadata, 'frame_sim_time_ns')
                    error('HilVideoLiveStateAligner:Frame', '需要匹配试验 ID 的实时源帧时间和代次。');
                end
                frameEpoch = metadata.epoch;
                frameTime = metadata.frame_sim_time_ns;
                if ~isscalar(frameEpoch) || ~isscalar(frameTime) || any(~isfinite([frameEpoch frameTime])) || ...
                        any([frameEpoch frameTime] < 0) || any([frameEpoch frameTime] >= flintmax) || ...
                        any(fix([frameEpoch frameTime]) ~= [frameEpoch frameTime])
                    error('HilVideoLiveStateAligner:Frame', '帧代次或仿真时间无效。');
                end
                if frameEpoch > obj.Epoch
                    obj.Times(:) = -1;
                    obj.Epoch = frameEpoch;
                    obj.Next = 1;
                end
            end
            if stateValid
                if ~isequal(size(state), [obj.StateSize 1]) || any(~isfinite(state)) || ...
                        ~isscalar(stateEpoch) || ~isscalar(stateTime) || ...
                        any(~isfinite([stateEpoch stateTime])) || any([stateEpoch stateTime] < 0) || ...
                        any([stateEpoch stateTime] >= flintmax) || any(fix([stateEpoch stateTime]) ~= [stateEpoch stateTime])
                    error('HilVideoLiveStateAligner:State', '状态向量、代次或仿真时间无效。');
                end
                if stateEpoch > obj.Epoch
                    obj.Times(:) = -1;
                    obj.Epoch = stateEpoch;
                    obj.Next = 1;
                end
                if stateEpoch == obj.Epoch
                    existing = find(obj.Times == stateTime, 1);
                    if ~isempty(existing)
                        if ~isequal(obj.States(:, existing), state)
                            error('HilVideoLiveStateAligner:State', '同一代次和时间出现不同模型状态。');
                        end
                    else
                        obj.Times(obj.Next) = stateTime;
                        obj.States(:, obj.Next) = state;
                        obj.Next = mod(obj.Next, obj.Capacity) + 1;
                    end
                end
            end
            if ~frameValid, return; end
            if frameEpoch ~= obj.Epoch, return; end
            matches = find(obj.Times == frameTime);
            if numel(matches) == 1
                matchedState = obj.States(:, matches);
                matched = true;
            end
        end
        function n = getNumInputsImpl(~), n = 7; end
        function n = getNumOutputsImpl(~), n = 4; end
        function [a,b,c,d] = getOutputSizeImpl(obj)
            a = [obj.StateSize 1]; b = [1 1]; c = [1 1]; d = [1 1];
        end
        function [a,b,c,d] = getOutputDataTypeImpl(~)
            a = 'double'; b = 'logical'; c = 'double'; d = 'double';
        end
        function [a,b,c,d] = isOutputComplexImpl(~)
            a = false; b = false; c = false; d = false;
        end
        function [a,b,c,d] = isOutputFixedSizeImpl(~)
            a = true; b = true; c = true; d = true;
        end
    end
end
