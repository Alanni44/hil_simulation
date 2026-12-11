classdef HilVideoAnnotationDecoder < matlab.System & matlab.system.mixin.Propagates
    % 非实时 SEI 标注解析块；标签和目标框均为提供者数据，不认证真值。
    properties (Nontunable)
        MaxAnnotations = 32
        MaxLabelBytes = 4096
    end
    methods
        function obj = HilVideoAnnotationDecoder(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function validatePropertiesImpl(obj)
            if ~isnumeric(obj.MaxAnnotations) || ~isscalar(obj.MaxAnnotations) || ~isreal(obj.MaxAnnotations) || ...
                    ~isfinite(obj.MaxAnnotations) || obj.MaxAnnotations < 1 || obj.MaxAnnotations > 16384 || ...
                    fix(obj.MaxAnnotations) ~= obj.MaxAnnotations || ...
                    ~isnumeric(obj.MaxLabelBytes) || ~isscalar(obj.MaxLabelBytes) || ~isreal(obj.MaxLabelBytes) || ...
                    ~isfinite(obj.MaxLabelBytes) || obj.MaxLabelBytes < 1 || obj.MaxLabelBytes > 16384 || ...
                    fix(obj.MaxLabelBytes) ~= obj.MaxLabelBytes
                error('HilVideoAnnotationDecoder:Capacity', '标注数量和标签字节容量须为 1–16384 的整数。');
            end
        end
        function [status, count, boxes, boxValid, labelBytes, labelOffsets, labelLengths] = ...
                stepImpl(obj, seiBytes, seiLength, frameValid)
            % status: 0 无有效帧，1 未提供，2 实时提供者，3 文件策略快照，4 文件旧版运行快照。
            status = uint8(0);
            count = uint32(0);
            boxes = zeros(4, obj.MaxAnnotations, 'uint32');
            boxValid = false(obj.MaxAnnotations, 1);
            labelBytes = zeros(obj.MaxLabelBytes, 1, 'uint8');
            labelOffsets = zeros(obj.MaxAnnotations, 1, 'uint32');
            labelLengths = zeros(obj.MaxAnnotations, 1, 'uint32');
            if ~frameValid, return; end
            n = double(seiLength);
            if n < 1 || n > numel(seiBytes) || n > 16384 || fix(n) ~= n
                error('HilVideoAnnotationDecoder:Length', 'SEI 长度无效。');
            end
            metadata = jsondecode(native2unicode(reshape(uint8(seiBytes(1:n)), 1, []), 'UTF-8'));
            if ~isfield(metadata, 'schema') || ~isfield(metadata, 'annotations')
                error('HilVideoAnnotationDecoder:Schema', '需要文件或实时源 SEI 标注数据。');
            end
            isLive = strcmp(metadata.schema, 'HIL_VIDEO_LIVE_SEI_V1');
            if isLive
                if ~isfield(metadata, 'annotation_status')
                    error('HilVideoAnnotationDecoder:Annotations', '实时标注状态缺失。');
                end
                if strcmp(metadata.annotation_status, 'NOT_SUPPLIED')
                    if ~isempty(metadata.annotations)
                        error('HilVideoAnnotationDecoder:Annotations', '未提供标注时列表必须为空。');
                    end
                    status = uint8(1);
                    return;
                end
                if ~strcmp(metadata.annotation_status, 'PROVIDER_SUPPLIED_NOT_VERIFIED') || ...
                        ~isfield(metadata, 'annotation_coordinate_space') || ...
                        ~strcmp(metadata.annotation_coordinate_space, 'RAW_IMAGE_PIXELS_1280X720')
                    error('HilVideoAnnotationDecoder:Annotations', '不支持的实时标注状态或坐标系。');
                end
                outputStatus = uint8(2);
            elseif strcmp(metadata.schema, 'HIL_VIDEO_SEI_V1') && isfield(metadata, 'annotation_source')
                if strcmp(metadata.annotation_source, 'POLICY_SNAPSHOT')
                    outputStatus = uint8(3);
                elseif strcmp(metadata.annotation_source, 'LEGACY_RUN_CREATION')
                    outputStatus = uint8(4);
                else
                    error('HilVideoAnnotationDecoder:Annotations', '不支持的文件标注来源。');
                end
            else
                error('HilVideoAnnotationDecoder:Schema', '不支持的 SEI 标注格式。');
            end
            items = metadata.annotations;
            if ~isempty(items) && ~(iscell(items) || isstruct(items))
                error('HilVideoAnnotationDecoder:Annotations', '标注列表无效。');
            end
            if numel(items) > obj.MaxAnnotations
                error('HilVideoAnnotationDecoder:Capacity', '标注数量超出 MaxAnnotations，请在模型运行前调整容量。');
            end
            cursor = 0;
            for k = 1:numel(items)
                if iscell(items), item = items{k}; else, item = items(k); end
                if ~isfield(item, 'label') || ~ischar(item.label) || isempty(strtrim(item.label))
                    error('HilVideoAnnotationDecoder:Label', '标注名称无效。');
                end
                label = uint8(unicode2native(item.label, 'UTF-8'));
                if cursor + numel(label) > numel(labelBytes)
                    error('HilVideoAnnotationDecoder:Capacity', '标注名称总长度超出 MaxLabelBytes，请在模型运行前调整容量。');
                end
                labelOffsets(k) = uint32(cursor); % UTF-8 字节流中的零基偏移。
                labelLengths(k) = uint32(numel(label));
                labelBytes(cursor + (1:numel(label))) = label(:);
                cursor = cursor + numel(label);
                box = [];
                if isLive && isfield(item, 'bounding_box')
                    box = item.bounding_box;
                elseif ~isLive && isfield(metadata, 'annotation_geometry') && ...
                        isstruct(metadata.annotation_geometry) && isfield(metadata.annotation_geometry, 'status') && ...
                        strcmp(metadata.annotation_geometry.status, 'MAPPED') && isfield(item, 'output_bounding_box')
                    box = item.output_bounding_box;
                end
                if ~isempty(box)
                    if ~all(isfield(box, {'x', 'y', 'width', 'height'}))
                        error('HilVideoAnnotationDecoder:Box', '目标框字段缺失。');
                    end
                    values = [box.x; box.y; box.width; box.height];
                    if numel(values) ~= 4 || any(~isfinite(values)) || any(fix(values) ~= values) || ...
                            any(values(1:2) < 0) || any(values(3:4) <= 0) || ...
                            values(1) + values(3) > 1280 || values(2) + values(4) > 720
                        error('HilVideoAnnotationDecoder:Box', '目标框须位于原始图像内。');
                    end
                    boxes(:, k) = uint32(values);
                    boxValid(k) = true;
                end
            end
            status = outputStatus;
            count = uint32(numel(items));
        end

        function n = getNumInputsImpl(~), n = 3; end
        function n = getNumOutputsImpl(~), n = 7; end
        function [a,b,c,d,e,f,g] = getOutputSizeImpl(obj)
            a = [1 1]; b = [1 1]; c = [4 obj.MaxAnnotations]; d = [obj.MaxAnnotations 1];
            e = [obj.MaxLabelBytes 1]; f = [obj.MaxAnnotations 1]; g = [obj.MaxAnnotations 1];
        end
        function [a,b,c,d,e,f,g] = getOutputDataTypeImpl(~)
            a = 'uint8'; b = 'uint32'; c = 'uint32'; d = 'logical'; e = 'uint8'; f = 'uint32'; g = 'uint32';
        end
        function [a,b,c,d,e,f,g] = isOutputComplexImpl(~)
            a = false; b = false; c = false; d = false; e = false; f = false; g = false;
        end
        function [a,b,c,d,e,f,g] = isOutputFixedSizeImpl(~)
            a = true; b = true; c = true; d = true; e = true; f = true; g = true;
        end
    end
end
