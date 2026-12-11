function test_hil_video_ssh_observation_decoder()
% 验证通用 JSON 状态及非同步边界，不依赖特定飞行器字段。
decoder = HilVideoSshObservationDecoder();
state = struct('model_step', 12, 'kind', 'vehicle', 'custom_field', 7.5);
observation = struct('source', 'SSH_CCORE_STATUS_UNQUALIFIED', 'model_step', 12, ...
    'planned_model_step', 11, 'model_revision', 2, 'state', state, 'synchronization_qualified', false);
metadata = struct('model_step', 11, 'ssh_model_observation', observation);
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
[bytes, len, planned, observed, valid] = decoder(raw(:), uint32(numel(raw)), true);
decoded = jsondecode(native2unicode(reshape(bytes(1:double(len)), 1, []), 'UTF-8'));
assert(valid && planned == 11 && observed == 12 && decoded.custom_field == 7.5);
release(decoder);
metadata.ssh_model_observation.synchronization_qualified = true;
raw = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
try
    decoder(raw(:), uint32(numel(raw)), true);
    error('test_hil_video_ssh_observation_decoder:ExpectedError', '应拒绝错误的同步标记。');
catch err
    assert(strcmp(err.identifier, 'HilVideoSshObservationDecoder:State'));
end
release(decoder);
end
