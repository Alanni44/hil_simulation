classdef HilVideoLiveFrameJoin < matlab.System & matlab.system.mixin.Propagates
    % 非实时单帧缓存：允许同域模型状态在视频之前或之后到达。
    properties (Nontunable)
        RunId = 'R1'
        StateSize = 13
        StateCapacity = 512
    end
    properties (Access = private)
        Times
        States
        Epoch
        Next
        Pending
        Y
        U
        V
        Sei
        SeiLength
        FrameIndex
        FrameEpoch
        FrameTime
        Dropped
    end
    methods
        function obj = HilVideoLiveFrameJoin(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~ischar(obj.RunId) || isempty(strtrim(obj.RunId)) || ...
                    ~isscalar(obj.StateSize) || obj.StateSize < 1 || obj.StateSize > 4096 || fix(obj.StateSize) ~= obj.StateSize || ...
                    ~isscalar(obj.StateCapacity) || obj.StateCapacity < 1 || obj.StateCapacity > 65536 || fix(obj.StateCapacity) ~= obj.StateCapacity
                error('HilVideoLiveFrameJoin:Config', '试验 ID、状态维度或缓存容量无效。');
            end
        end
        function setupImpl(obj)
            obj.resetImpl();
        end
        function resetImpl(obj)
            obj.Times = -ones(obj.StateCapacity, 1);
            obj.States = zeros(obj.StateSize, obj.StateCapacity);
            obj.Epoch = -1; obj.Next = 1; obj.Pending = false; obj.Dropped = 0;
            obj.Y = zeros(720, 1280, 'uint8'); obj.U = zeros(360, 640, 'uint8'); obj.V = obj.U;
            obj.Sei = zeros(16384, 1, 'uint8'); obj.SeiLength = uint32(0);
            obj.FrameIndex = 0; obj.FrameEpoch = 0; obj.FrameTime = 0;
        end
        function [y, u, v, valid, frameIndex, frameEpoch, frameTime, matchedState, sei, seiLength, dropped] = ...
                stepImpl(obj, inY, inU, inV, frameValid, inIndex, inSei, inSeiLength, ...
                         state, stateValid, stateEpoch, stateTime)
            y = zeros(720, 1280, 'uint8'); u = zeros(360, 640, 'uint8'); v = u;
            valid = false; frameIndex = 0; frameEpoch = 0; frameTime = 0;
            matchedState = zeros(obj.StateSize, 1); sei = zeros(16384, 1, 'uint8'); seiLength = uint32(0);
            % 先识别新视频代次，再处理同时到达的状态和待配对帧。
            if frameValid
                n = double(inSeiLength);
                if n < 1 || n > numel(inSei) || n > 16384 || fix(n) ~= n || ~obj.validInteger(inIndex)
                    error('HilVideoLiveFrameJoin:Frame', '帧序号或 SEI 长度无效。');
                end
                meta = jsondecode(native2unicode(reshape(uint8(inSei(1:n)), 1, []), 'UTF-8'));
                if ~isfield(meta, 'schema') || ~strcmp(meta.schema, 'HIL_VIDEO_LIVE_SEI_V1') || ...
                        ~isfield(meta, 'run_id') || ~strcmp(meta.run_id, obj.RunId) || ...
                        ~isfield(meta, 'frame_index') || meta.frame_index ~= inIndex || ...
                        ~isfield(meta, 'epoch') || ~isfield(meta, 'frame_sim_time_ns') || ...
                        ~obj.validInteger(meta.epoch) || ~obj.validInteger(meta.frame_sim_time_ns)
                    error('HilVideoLiveFrameJoin:Frame', '实时源帧 ID、代次或时间不一致。');
                end
                if meta.epoch > obj.Epoch
                    obj.advanceEpoch(meta.epoch);
                end
            end
            if stateValid
                if ~isequal(size(state), [obj.StateSize 1]) || any(~isfinite(state)) || ...
                        ~obj.validInteger(stateEpoch) || ~obj.validInteger(stateTime)
                    error('HilVideoLiveFrameJoin:State', '状态向量、代次或时间无效。');
                end
                if stateEpoch > obj.Epoch
                    obj.advanceEpoch(stateEpoch);
                end
                % 迟到的旧代次状态不得污染新代次缓存。
                if stateEpoch == obj.Epoch
                    existing = find(obj.Times == stateTime, 1);
                    if ~isempty(existing)
                        if ~isequal(obj.States(:, existing), state)
                            error('HilVideoLiveFrameJoin:State', '同一代次和时间出现不同状态。');
                        end
                    else
                        obj.Times(obj.Next) = stateTime; obj.States(:, obj.Next) = state;
                        obj.Next = mod(obj.Next, obj.StateCapacity) + 1;
                    end
                end
            end
            % 先输出已有待配对帧，再接收同一调用中新来的帧。
            slot = obj.findPending();
            if ~isempty(slot)
                y = obj.Y; u = obj.U; v = obj.V; valid = true;
                frameIndex = obj.FrameIndex; frameEpoch = obj.FrameEpoch; frameTime = obj.FrameTime;
                matchedState = obj.States(:, slot); sei = obj.Sei; seiLength = obj.SeiLength;
                obj.Pending = false;
            end
            if frameValid
                stale = (obj.Epoch >= 0 && meta.epoch < obj.Epoch) || ...
                        (obj.Pending && (meta.epoch < obj.FrameEpoch || ...
                        (meta.epoch == obj.FrameEpoch && inIndex <= obj.FrameIndex)));
                if stale
                    obj.Dropped = obj.Dropped + 1;
                else
                    if obj.Pending, obj.Dropped = obj.Dropped + 1; end
                    obj.Y = inY; obj.U = inU; obj.V = inV; obj.Sei = inSei;
                    obj.SeiLength = inSeiLength; obj.FrameIndex = inIndex;
                    obj.FrameEpoch = meta.epoch; obj.FrameTime = meta.frame_sim_time_ns; obj.Pending = true;
                end
                if ~valid
                    slot = obj.findPending();
                    if ~isempty(slot)
                        y = obj.Y; u = obj.U; v = obj.V; valid = true;
                        frameIndex = obj.FrameIndex; frameEpoch = obj.FrameEpoch; frameTime = obj.FrameTime;
                        matchedState = obj.States(:, slot); sei = obj.Sei; seiLength = obj.SeiLength;
                        obj.Pending = false;
                    end
                end
            end
            dropped = obj.Dropped;
        end
        function advanceEpoch(obj, epoch)
            obj.Times(:) = -1; obj.Epoch = epoch; obj.Next = 1;
            if obj.Pending && obj.FrameEpoch ~= epoch
                obj.Pending = false; obj.Dropped = obj.Dropped + 1;
            end
        end
        function slot = findPending(obj)
            slot = [];
            if obj.Pending && obj.FrameEpoch == obj.Epoch
                slot = find(obj.Times == obj.FrameTime, 1);
            end
        end
        function valid = validInteger(~, value)
            valid = isscalar(value) && isfinite(value) && value >= 0 && value < flintmax && fix(value) == value;
        end
        function n = getNumInputsImpl(~), n = 11; end
        function n = getNumOutputsImpl(~), n = 11; end
        function [a,b,c,d,e,f,g,h,i,j,k] = getOutputSizeImpl(obj)
            a = [720 1280]; b = [360 640]; c = [360 640]; d = [1 1]; e = [1 1]; f = [1 1];
            g = [1 1]; h = [obj.StateSize 1]; i = [16384 1]; j = [1 1]; k = [1 1];
        end
        function [a,b,c,d,e,f,g,h,i,j,k] = getOutputDataTypeImpl(~)
            a = 'uint8'; b = 'uint8'; c = 'uint8'; d = 'logical'; e = 'double'; f = 'double';
            g = 'double'; h = 'double'; i = 'uint8'; j = 'uint32'; k = 'double';
        end
        function [a,b,c,d,e,f,g,h,i,j,k] = isOutputComplexImpl(~)
            a = false; b = false; c = false; d = false; e = false; f = false;
            g = false; h = false; i = false; j = false; k = false;
        end
        function [a,b,c,d,e,f,g,h,i,j,k] = isOutputFixedSizeImpl(~)
            a = true; b = true; c = true; d = true; e = true; f = true;
            g = true; h = true; i = true; j = true; k = true;
        end
    end
end
