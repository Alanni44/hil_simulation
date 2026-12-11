classdef HilVideoLiveEpochDecoder < matlab.System & matlab.system.mixin.Propagates
    % 从实时视频 SEI 提取发送端代次，供状态与图像关联块使用。
    % 此代次不等于 Gazebo 插件内部 source_epoch，也不证明硬件同步。
    properties (Nontunable)
        RunId = 'R1'
    end
    methods
        function obj = HilVideoLiveEpochDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function [epoch, valid] = stepImpl(obj, seiBytes, seiLength, frameValid)
            epoch = 0; valid = false;
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoLiveEpochDecoder:Length', 'SEI 长度无效。');
            end
            meta = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(meta, 'schema') || ~strcmp(meta.schema, 'HIL_VIDEO_LIVE_SEI_V1') || ...
                    ~isfield(meta, 'run_id') || ~strcmp(meta.run_id, obj.RunId) || ...
                    ~isfield(meta, 'epoch') || ~isscalar(meta.epoch) || ~isnumeric(meta.epoch) || ...
                    ~isfinite(meta.epoch) || meta.epoch < 0 || meta.epoch >= flintmax || fix(meta.epoch) ~= meta.epoch
                error('HilVideoLiveEpochDecoder:Epoch', '实时视频试验 ID 或代次无效。');
            end
            epoch = double(meta.epoch); valid = true;
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 2; end
        function [a,b] = getOutputSizeImpl(~), a = [1 1]; b = [1 1]; end
        function [a,b] = getOutputDataTypeImpl(~), a = 'double'; b = 'logical'; end
        function [a,b] = isOutputComplexImpl(~), a = false; b = false; end
        function [a,b] = isOutputFixedSizeImpl(~), a = true; b = true; end
    end
end
