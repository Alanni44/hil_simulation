function test_hil_video_observed_record(path)
% 用实际软件链路记录的迟到状态验证 MATLAB 解码输出。
fid = fopen(path, 'r');
if fid < 0, error('无法打开实际联调记录'); end
cleanup = onCleanup(@() fclose(fid)); %#ok<NASGU>
raw = fgetl(fid);
metadata = jsondecode(raw);
assert(isfield(metadata, 'observed_flight_state'));
bytes = uint8(unicode2native(jsonencode(metadata), 'UTF-8'));
decoder = HilVideoObservedStateDecoder();
[state, valid, source, planned, actual, late] = step(decoder, bytes(:), uint32(numel(bytes)), true);
snapshot = metadata.observed_flight_state.snapshot;
assert(valid && source == 1 && planned == metadata.model_step && ...
       actual == metadata.observed_model_step && late == metadata.observed_lateness_steps);
assert(state(1) == snapshot.position.north_m && state(2) == snapshot.position.east_m && ...
       state(3) == snapshot.position.down_m && state(7) == snapshot.orientation.q_w);
end
