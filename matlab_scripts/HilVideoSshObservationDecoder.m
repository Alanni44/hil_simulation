classdef HilVideoSshObservationDecoder < matlab.System & matlab.system.mixin.Propagates
    % 提取随文件视频携带的 SSH 模型状态 JSON；不是同步飞参。
    methods
        function obj = HilVideoSshObservationDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function [bytes, lengthBytes, plannedStep, observedStep, valid] = stepImpl(~, seiBytes, seiLength, frameValid)
            bytes = zeros(16384, 1, 'uint8');
            lengthBytes = uint32(0); plannedStep = 0; observedStep = 0; valid = false;
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoSshObservationDecoder:Length', 'SEI 长度无效。');
            end
            metadata = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(metadata, 'ssh_model_observation'), return; end
            obs = metadata.ssh_model_observation;
            if ~strcmp(obs.source, 'SSH_CCORE_STATUS_UNQUALIFIED') || obs.synchronization_qualified || ...
                    obs.planned_model_step ~= metadata.model_step || obs.model_step < obs.planned_model_step || ...
                    obs.state.model_step ~= obs.model_step || ...
                    any(~isfinite([obs.model_step, obs.planned_model_step, obs.model_revision])) || ...
                    any([obs.model_step, obs.planned_model_step, obs.model_revision] < 0) || ...
                    any([obs.model_step, obs.planned_model_step, obs.model_revision] >= flintmax) || ...
                    any(fix([obs.model_step, obs.planned_model_step, obs.model_revision]) ~= ...
                        [obs.model_step, obs.planned_model_step, obs.model_revision])
                error('HilVideoSshObservationDecoder:State', '模型观察来源、步号或同步标记无效。');
            end
            raw = uint8(unicode2native(jsonencode(obs.state), 'UTF-8'));
            if numel(raw) > numel(bytes)
                error('HilVideoSshObservationDecoder:Length', '模型状态 JSON 超过输出容量。');
            end
            bytes(1:numel(raw)) = raw(:);
            lengthBytes = uint32(numel(raw));
            plannedStep = double(obs.planned_model_step);
            observedStep = double(obs.model_step);
            valid = true;
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 5; end
        function [a,b,c,d,e] = getOutputSizeImpl(~)
            a = [16384 1]; b = [1 1]; c = [1 1]; d = [1 1]; e = [1 1];
        end
        function [a,b,c,d,e] = getOutputDataTypeImpl(~)
            a = 'uint8'; b = 'uint32'; c = 'double'; d = 'double'; e = 'logical';
        end
        function [a,b,c,d,e] = isOutputComplexImpl(~), a=false; b=false; c=false; d=false; e=false; end
        function [a,b,c,d,e] = isOutputFixedSizeImpl(~), a=true; b=true; c=true; d=true; e=true; end
    end
end
