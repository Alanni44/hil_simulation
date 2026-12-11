classdef HilVideoGazeboInputDecoder < matlab.System & matlab.system.mixin.Propagates
    % 输出 Gazebo 模型输入序号和应用步号，不认证输入来源或模型同步。
    properties (Nontunable)
        ExpectedModel = ''
        ExpectedInputSchema = ''
    end
    methods
        function obj = HilVideoGazeboInputDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~ischar(obj.ExpectedModel) || isempty(strtrim(obj.ExpectedModel)) || ...
                    ~ischar(obj.ExpectedInputSchema) || isempty(strtrim(obj.ExpectedInputSchema))
                error('HilVideoGazeboInputDecoder:Config', '模型名和输入格式不能为空。');
            end
        end
        function [sequence, appliedStep, valid] = stepImpl(obj, seiBytes, seiLength, frameValid)
            sequence = 0; appliedStep = 0; valid = false;
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoGazeboInputDecoder:Length', 'SEI 长度无效。');
            end
            meta = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(meta, 'gazebo_sampled_state') || ~isfield(meta.gazebo_sampled_state, 'model'), return; end
            sample = meta.gazebo_sampled_state; model = sample.model;
            present = [isfield(model, 'input_schema') isfield(model, 'input_sequence') isfield(model, 'input_applied_step')];
            if ~any(present)
                return; % 旧版模型数据不包含输入标识。
            end
            if ~all(present)
                error('HilVideoGazeboInputDecoder:State', '模型输入标识不完整。');
            end
            values = [model.input_sequence model.input_applied_step model.step model.origin_ns meta.frame_sim_time_ns];
            if ~strcmp(meta.schema, 'HIL_VIDEO_LIVE_SEI_V1') || ...
                    ~strcmp(sample.source, 'GAZEBO_WORLD_UPDATE_END_DIAGNOSTIC') || sample.synchronization_qualified || ...
                    ~strcmp(model.source, 'GAZEBO_LOCKSTEP_ADAPTER_DIAGNOSTIC') || ...
                    ~strcmp(model.name, obj.ExpectedModel) || ~strcmp(model.input_schema, obj.ExpectedInputSchema) || ...
                    numel(values) ~= 5 || any(~isfinite(values)) || any(values < 0) || ...
                    any(values >= flintmax) || any(fix(values) ~= values) || ...
                    model.step < 1 || model.input_applied_step > model.step || ...
                    ((model.input_sequence == 0) ~= (model.input_applied_step == 0)) || ...
                    sample.frame_sim_time_ns ~= meta.frame_sim_time_ns || sample.state_sim_time_ns ~= meta.frame_sim_time_ns || ...
                    model.origin_ns + model.step * 1000000 ~= meta.frame_sim_time_ns
                error('HilVideoGazeboInputDecoder:State', '模型输入标识、来源或仿真时间不一致。');
            end
            sequence = double(model.input_sequence); appliedStep = double(model.input_applied_step); valid = true;
        end
        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 3; end
        function [a,b,c] = getOutputSizeImpl(~), a = [1 1]; b = [1 1]; c = [1 1]; end
        function [a,b,c] = getOutputDataTypeImpl(~), a = 'double'; b = 'double'; c = 'logical'; end
        function [a,b,c] = isOutputComplexImpl(~), a = false; b = false; c = false; end
        function [a,b,c] = isOutputFixedSizeImpl(~), a = true; b = true; c = true; end
    end
end
