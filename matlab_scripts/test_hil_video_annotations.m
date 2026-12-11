function test_hil_video_annotations()
% 实测 MATLAB System 与独立 Simulink 解析块，不改动现有模型。
text = ['{"schema":"HIL_VIDEO_LIVE_SEI_V1","annotation_status":"PROVIDER_SUPPLIED_NOT_VERIFIED",' ...
        '"annotation_coordinate_space":"RAW_IMAGE_PIXELS_1280X720","annotations":[' ...
        '{"label":"目标甲","bounding_box":{"x":10,"y":20,"width":30,"height":40}},' ...
        '{"label":"其他"}]}'];
raw = uint8(unicode2native(text, 'UTF-8'));
buffer = zeros(16384, 1, 'uint8'); buffer(1:numel(raw)) = raw(:);
decoder = HilVideoAnnotationDecoder();
[status, count, boxes, boxValid, labels, offsets, lengths] = step(decoder, buffer, uint32(numel(raw)), true);
assert(status == 2 && count == 2);
assert(isequal(boxes(:, 1), uint32([10; 20; 30; 40])) && boxValid(1) && ~boxValid(2));
assert(strcmp(native2unicode(reshape(labels(1:double(lengths(1))), 1, []), 'UTF-8'), '目标甲'));
assert(strcmp(native2unicode(reshape(labels(double(offsets(2)) + (1:double(lengths(2)))), 1, []), 'UTF-8'), '其他'));
[status, count] = step(decoder, buffer, uint32(numel(raw)), false);
assert(status == 0 && count == 0);
none = uint8(unicode2native('{"schema":"HIL_VIDEO_LIVE_SEI_V1","annotation_status":"NOT_SUPPLIED","annotations":[]}', 'UTF-8'));
buffer(:) = 0; buffer(1:numel(none)) = none(:);
[status, count] = step(decoder, buffer, uint32(numel(none)), true);
assert(status == 1 && count == 0);
fileText = ['{"schema":"HIL_VIDEO_SEI_V1","annotation_source":"POLICY_SNAPSHOT",' ...
            '"annotation_geometry":{"status":"MAPPED"},"annotations":[' ...
            '{"label":"文件目标","details":{"bounding_box":{"x":100,"y":50,"width":100,"height":100}},' ...
            '"output_bounding_box":{"x":310,"y":75,"width":150,"height":150}}]}'];
fileRaw = uint8(unicode2native(fileText, 'UTF-8'));
buffer(:) = 0; buffer(1:numel(fileRaw)) = fileRaw(:);
[status, count, boxes, boxValid] = step(decoder, buffer, uint32(numel(fileRaw)), true);
assert(status == 3 && count == 1 && boxValid(1));
assert(isequal(boxes(:,1), uint32([310; 75; 150; 150])));
unmapped = strrep(fileText, '"status":"MAPPED"', '"status":"UNAVAILABLE_ROTATION"');
unmappedRaw = uint8(unicode2native(unmapped, 'UTF-8'));
buffer(:) = 0; buffer(1:numel(unmappedRaw)) = unmappedRaw(:);
[status, count, boxes, boxValid] = step(decoder, buffer, uint32(numel(unmappedRaw)), true);
assert(status == 3 && count == 1 && ~boxValid(1) && all(boxes(:,1) == 0));
legacy = strrep(fileText, 'POLICY_SNAPSHOT', 'LEGACY_RUN_CREATION');
legacyRaw = uint8(unicode2native(legacy, 'UTF-8'));
buffer(:) = 0; buffer(1:numel(legacyRaw)) = legacyRaw(:);
[status, count] = step(decoder, buffer, uint32(numel(legacyRaw)), true);
assert(status == 4 && count == 1);
release(decoder);

% 文件目录允许超过 32 项；默认容量报错，显式扩容后保留全部标注。
items = repmat(struct('label', repmat('A', 1, 110), 'phase', 'test', 'details', struct()), 1, 40);
manyMetadata = struct('schema', 'HIL_VIDEO_SEI_V1', 'annotation_source', 'POLICY_SNAPSHOT');
manyMetadata.annotations = items;
manyText = jsonencode(manyMetadata);
manyRaw = uint8(unicode2native(manyText, 'UTF-8'));
assert(numel(manyRaw) < 16384);
manyBuffer = zeros(16384, 1, 'uint8'); manyBuffer(1:numel(manyRaw)) = manyRaw(:);
limited = HilVideoAnnotationDecoder();
try
    step(limited, manyBuffer, uint32(numel(manyRaw)), true);
    error('HilVideoAnnotationDecoderTest:ExpectedError', '默认容量未拒绝超额标注。');
catch e
    assert(strcmp(e.identifier, 'HilVideoAnnotationDecoder:Capacity'));
end
release(limited);
limitedLabels = HilVideoAnnotationDecoder('MaxAnnotations', 64);
try
    step(limitedLabels, manyBuffer, uint32(numel(manyRaw)), true);
    error('HilVideoAnnotationDecoderTest:ExpectedError', '标签缓冲容量不足时未报错。');
catch e
    assert(strcmp(e.identifier, 'HilVideoAnnotationDecoder:Capacity'));
end
release(limitedLabels);
expanded = HilVideoAnnotationDecoder('MaxAnnotations', 64, 'MaxLabelBytes', 8192);
[status, count, boxes, ~, labels, offsets, lengths] = step(expanded, manyBuffer, uint32(numel(manyRaw)), true);
assert(status == 3 && count == 40 && isequal(size(boxes), [4 64]) && numel(labels) == 8192);
assert(offsets(40) == 39*110 && lengths(40) == 110);
release(expanded);

buffer(:) = 0; buffer(1:numel(raw)) = raw(:);
assignin('base', 'hil_annotation_test_bytes', buffer);
assignin('base', 'hil_annotation_test_length', uint32(numel(raw)));
model = 'hil_annotation_decoder_test';
new_system(model);
cleanup = onCleanup(@() close_system(model, 0)); %#ok<NASGU>
add_block('simulink/User-Defined Functions/MATLAB System', [model '/Decoder']);
set_param([model '/Decoder'], 'System', 'HilVideoAnnotationDecoder', 'SimulateUsing', 'Interpreted execution');
values = {'hil_annotation_test_bytes', 'hil_annotation_test_length', 'true'};
for k = 1:3
    path = [model '/Input' num2str(k)];
    add_block('simulink/Sources/Constant', path);
    set_param(path, 'Value', values{k});
end
for k = 1:7
    path = [model '/Output' num2str(k)];
    add_block('simulink/Sinks/To Workspace', path);
    set_param(path, 'VariableName', ['hil_annotation_output_' num2str(k)], 'SaveFormat', 'Array');
end
set_param(model, 'SolverType', 'Fixed-step', 'Solver', 'FixedStepDiscrete', 'FixedStep', '0.01', 'StopTime', '0');
set_param(model, 'SimulationCommand', 'update');
for k = 1:3, add_line(model, ['Input' num2str(k) '/1'], ['Decoder/' num2str(k)]); end
for k = 1:7, add_line(model, ['Decoder/' num2str(k)], ['Output' num2str(k) '/1']); end
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
assert(out.get('hil_annotation_output_1') == 2);
assert(out.get('hil_annotation_output_2') == 2);
actualBoxes = out.get('hil_annotation_output_3');
assert(isequal(reshape(actualBoxes(:, 1, 1), [], 1), uint32([10; 20; 30; 40])));
assignin('base', 'hil_annotation_test_bytes', manyBuffer);
assignin('base', 'hil_annotation_test_length', uint32(numel(manyRaw)));
set_param([model '/Decoder'], 'MaxAnnotations', '64', 'MaxLabelBytes', '8192');
out = sim(model, 'ReturnWorkspaceOutputs', 'on');
assert(out.get('hil_annotation_output_1') == 3);
assert(out.get('hil_annotation_output_2') == 40);
actualBoxes = out.get('hil_annotation_output_3');
assert(size(actualBoxes, 2) == 64);
disp('HilVideoAnnotationDecoder MATLAB / Simulink 检查通过');
end
