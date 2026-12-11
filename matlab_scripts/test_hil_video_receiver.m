function test_hil_video_receiver(port, readyFile, resultFile, useOdom)
% 实际 MATLAB TCP 接收测试；不代表实时或实体 HIL 验收。
if nargin < 4, useOdom = false; end
if useOdom
    receiver = HilVideoReceiver('Port', port, 'RunId', 'R1', 'ExpectedOdomPoseFrame', 'world', ...
                                'ExpectedOdomTwistFrame', 'body', 'MaxOdomAgeNs', 1000000);
else
    receiver = HilVideoReceiver('Port', port, 'RunId', 'R1');
end
cleanup = onCleanup(@() release(receiver)); %#ok<NASGU>
[~,~,~,~,~,~,~] = step(receiver);
fid = fopen(readyFile, 'w');
assert(fid >= 0);
fprintf(fid, 'READY');
fclose(fid);
start = tic;
while toc(start) < 20
    [y, u, v, valid, index, simNs, rtp, flightState, stateValid, stateSource, stateAgeNs, seiBytes, seiLength] = step(receiver);
    if valid
        assert(isequal(size(y), [720 1280]));
        assert(isequal(size(u), [360 640]));
        assert(isequal(size(v), [360 640]));
        result = struct('frame_index', double(index), 'sim_time_ns', double(simNs), ...
                        'rtp_timestamp', double(rtp), 'y_first', double(y(1,1)), ...
                        'sei_json', native2unicode(reshape(seiBytes(1:double(seiLength)), 1, []), 'UTF-8'), ...
                        'flight_state', flightState, 'state_valid', stateValid, ...
                        'state_source', double(stateSource), 'state_age_ns', double(stateAgeNs));
        fid = fopen(resultFile, 'w');
        assert(fid >= 0);
        fprintf(fid, '%s', jsonencode(result));
        fclose(fid);
        % 再调用一次，让非阻塞确认有机会完全发送。
        step(receiver);
        return;
    end
    pause(0.01);
end
error('HilVideoReceiver:TestTimeout', '没有收到视频帧。');
end
