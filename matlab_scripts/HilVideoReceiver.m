classdef HilVideoReceiver < matlab.System & matlab.system.mixin.Propagates
    % 非实时模型侧 TCP 接收草案；不得用于 1 ms 实时控制线程。
    properties (Nontunable)
        Address = '127.0.0.1'
        Port = 19001
        RunId = 'R1'
        SampleTime = 0.01
        Width = 1280
        Height = 720
        ExpectedOdomPoseFrame = ''
        ExpectedOdomTwistFrame = ''
        MaxOdomAgeNs = 0
    end
    properties (Access = private)
        Server
        Client
        Buffer
        Ack
        Digest
        UseNativeSha256
    end
    methods
        function obj = HilVideoReceiver(varargin)
            setProperties(obj, nargin, varargin{:});
        end
    end
    methods (Access = protected)
        function setupImpl(obj)
            if xor(isempty(obj.ExpectedOdomPoseFrame), isempty(obj.ExpectedOdomTwistFrame)) || ...
                    obj.MaxOdomAgeNs < 0 || obj.MaxOdomAgeNs > 1000000000 || fix(obj.MaxOdomAgeNs) ~= obj.MaxOdomAgeNs
                error('HilVideoReceiver:OdomConfig', '里程计坐标系须成对配置，最大时差须为 0–1000000000 纳秒。');
            end
            if ~isnumeric(obj.Width) || ~isscalar(obj.Width) || obj.Width < 2 || obj.Width > 8192 || mod(obj.Width, 2) ~= 0 || ...
                    ~isnumeric(obj.Height) || ~isscalar(obj.Height) || obj.Height < 2 || obj.Height > 8192 || mod(obj.Height, 2) ~= 0
                error('HilVideoReceiver:Size', '视频宽高必须是 2–8192 的偶数。');
            end
            pixelBytes = obj.Width * obj.Height * 3 / 2;
            obj.Server = javaMethod('open', 'java.nio.channels.ServerSocketChannel');
            obj.Server.configureBlocking(false);
            address = javaObject('java.net.InetSocketAddress', obj.Address, int32(obj.Port));
            obj.Server.socket().bind(address);
            obj.Buffer = javaMethod('allocate', 'java.nio.ByteBuffer', int32(4 + 65536 + pixelBytes));
            obj.UseNativeSha256 = (exist('hil_video_sha256_mex', 'file') == 3);
            if obj.UseNativeSha256
                obj.Digest = [];
            else
                obj.Digest = javaMethod('getInstance', 'java.security.MessageDigest', 'SHA-256');
            end
            obj.Client = [];
            obj.Ack = [];
        end

        function [y, u, v, valid, frameIndex, simNs, rtpTime, flightState, stateValid, stateSource, stateAgeNs, seiBytes, seiLength] = stepImpl(obj)
            w = obj.Width;
            h = obj.Height;
            ySize = w * h;
            uvSize = ySize / 4;
            pixelBytes = ySize * 3 / 2;
            y = zeros(h, w, 'uint8');
            u = zeros(h / 2, w / 2, 'uint8');
            v = zeros(h / 2, w / 2, 'uint8');
            valid = false;
            frameIndex = 0;
            simNs = 0;
            rtpTime = uint32(0);
            flightState = zeros(13, 1);
            stateValid = false;
            stateSource = uint8(0);
            stateAgeNs = 0;
            seiBytes = zeros(16384, 1, 'uint8');
            seiLength = uint32(0);
            if isempty(obj.Client)
                client = obj.Server.accept();
                if isempty(client), return; end
                client.configureBlocking(false);
                client.socket().setTcpNoDelay(true);
                client.socket().setReceiveBufferSize(int32(4 * 1024 * 1024));
                obj.Client = client;
            end
            if ~isempty(obj.Ack)
                obj.Client.write(obj.Ack);
                if obj.Ack.hasRemaining(), return; end
                obj.Ack = [];
            end
            while obj.Buffer.hasRemaining()
                count = obj.Client.read(obj.Buffer);
                if count < 0
                    error('HilVideoReceiver:Disconnected', '视频接收适配器已断开。');
                end
                if count == 0
                    break;
                end
            end
            used = double(obj.Buffer.position());
            if used < 4, return; end
            headerLength = double(typecast(int32(obj.Buffer.getInt(int32(0))), 'uint32'));
            if headerLength < 1 || headerLength > 65536
                error('HilVideoReceiver:Header', '视频帧头长度无效。');
            end
            total = 4 + headerLength + pixelBytes;
            if used < total, return; end
            raw = typecast(obj.Buffer.array(), 'uint8');
            header = jsondecode(native2unicode(reshape(raw(5:4+headerLength), 1, []), 'UTF-8'));
            warmup = strcmp(header.format, 'HIL_VIDEO_TARGET_WARMUP_V1');
            if ~(warmup || strcmp(header.format, 'HIL_VIDEO_TARGET_FRAME_V2')) || ...
                    ~strcmp(header.pixel_format, 'yuv420p') || header.width ~= w || ...
                    header.height ~= h || header.pixel_bytes ~= pixelBytes
                error('HilVideoReceiver:Frame', '视频格式或试验 ID 不匹配。');
            end
            if obj.UseNativeSha256
                actual = hil_video_sha256_mex(raw, 4 + headerLength, pixelBytes);
            else
                obj.Buffer.limit(int32(total));
                obj.Buffer.position(int32(4 + headerLength));
                obj.Digest.reset();
                obj.Digest.update(obj.Buffer);
                actual = lower(reshape(dec2hex(typecast(obj.Digest.digest(), 'uint8'), 2).', 1, []));
            end
            if ~strcmp(actual, header.decoded_pixels_sha256)
                error('HilVideoReceiver:Hash', '解码图像摘要不匹配。');
            end
            rawSei = uint8(unicode2native(header.sei_json_utf8, 'UTF-8'));
            if isempty(rawSei) || numel(rawSei) > 16384
                error('HilVideoReceiver:Sei', 'SEI JSON 长度无效。');
            end
            if obj.UseNativeSha256
                seiHash = hil_video_sha256_mex(rawSei, 0, numel(rawSei));
            else
                obj.Digest.reset();
                obj.Digest.update(typecast(rawSei, 'int8'));
                seiHash = lower(reshape(dec2hex(typecast(obj.Digest.digest(), 'uint8'), 2).', 1, []));
            end
            if ~strcmp(seiHash, header.sei_json_sha256)
                error('HilVideoReceiver:Sei', 'SEI JSON 摘要不匹配。');
            end
            header.metadata = jsondecode(header.sei_json_utf8);
            if ~strcmp(header.metadata.run_id, obj.RunId)
                error('HilVideoReceiver:Frame', '视频试验 ID 不匹配。');
            end
            seiBytes(1:numel(rawSei)) = rawSei(:);
            seiLength = uint32(numel(rawSei));
            index = header.metadata.frame_index;
            if strcmp(header.metadata.schema, 'HIL_VIDEO_SEI_V1')
                timeValue = header.metadata.model_step * 1000000;
            elseif strcmp(header.metadata.schema, 'HIL_VIDEO_LIVE_SEI_V1')
                timeValue = header.metadata.frame_sim_time_ns;
            else
                error('HilVideoReceiver:Schema', '不支持的 SEI 格式。');
            end
            if index < 0 || index >= flintmax || timeValue < 0 || timeValue >= flintmax || ...
                    fix(index) ~= index || fix(timeValue) ~= timeValue
                error('HilVideoReceiver:Time', '帧号或时间超出 MATLAB 精确整数范围。');
            end
            if isfield(header.metadata, 'flight_state')
                state = header.metadata.flight_state;
                snapshot = state.snapshot;
                if ~(strcmp(state.source, 'LOCAL_CCORE_STATE132') || strcmp(state.source, 'RS422_DRAFT_CCORE_V2')) || ...
                        ~isfield(header.metadata, 'model_step') || state.model_step ~= header.metadata.model_step || ...
                        snapshot.model_step ~= state.model_step
                    error('HilVideoReceiver:FlightState', '飞行状态与视频帧步号不匹配。');
                end
                flightState = [snapshot.position.north_m; snapshot.position.east_m; snapshot.position.down_m; ...
                               snapshot.vn_mps; snapshot.ve_mps; snapshot.vd_mps; ...
                               snapshot.orientation.q_w; snapshot.orientation.q_x; ...
                               snapshot.orientation.q_y; snapshot.orientation.q_z; ...
                               snapshot.p_radps; snapshot.q_radps; snapshot.r_radps];
                if ~isequal(size(flightState), [13 1]) || any(~isfinite(flightState))
                    error('HilVideoReceiver:FlightState', '飞行状态数值无效。');
                end
                stateValid = true;
                if strcmp(state.source, 'LOCAL_CCORE_STATE132')
                    stateSource = uint8(1);
                else
                    stateSource = uint8(3);
                end
            elseif isfield(header.metadata, 'odometry_status') && strcmp(header.metadata.odometry_status, 'MATCHED') && ...
                    ~isempty(obj.ExpectedOdomPoseFrame)
                state = header.metadata.odometry;
                if ~strcmp(state.source, 'ROS_ODOMETRY') || ...
                        ~strcmp(state.pose_frame, obj.ExpectedOdomPoseFrame) || ...
                        ~strcmp(state.twist_frame, obj.ExpectedOdomTwistFrame) || ...
                        state.epoch ~= header.metadata.epoch || state.sim_time_ns < 0 || ...
                        state.sim_time_ns >= flintmax || state.age_ns < 0 || ...
                        state.age_ns > obj.MaxOdomAgeNs || state.sim_time_ns + state.age_ns ~= timeValue
                    error('HilVideoReceiver:Odometry', '里程计来源、坐标系、代次或时间不匹配。');
                end
                orientation = state.orientation_xyzw(:);
                flightState = [state.position(:); state.linear_velocity(:); orientation(4); orientation(1:3); ...
                               state.angular_velocity(:)];
                if ~isequal(size(flightState), [13 1]) || any(~isfinite(flightState))
                    error('HilVideoReceiver:Odometry', '里程计数值无效。');
                end
                stateValid = true;
                stateSource = uint8(2);
                stateAgeNs = double(state.age_ns);
            end
            offset = 4 + headerLength;
            y = reshape(raw(offset+1:offset+ySize), w, h).';
            u = reshape(raw(offset+ySize+1:offset+ySize+uvSize), w / 2, h / 2).';
            v = reshape(raw(offset+ySize+uvSize+1:total), w / 2, h / 2).';
            frameIndex = double(index);
            simNs = double(timeValue);
            rtpTime = uint32(header.rtp_timestamp);
            valid = true;
            ack = struct('frame_index', index, 'rtp_timestamp', header.rtp_timestamp, ...
                         'decoded_pixels_sha256', actual);
            if warmup
                % 内部预热不产生有效图像、元数据或模型状态输出。
                y(:) = 0; u(:) = 0; v(:) = 0; valid = false;
                frameIndex = 0; simNs = 0; rtpTime = uint32(0);
                flightState(:) = 0; stateValid = false; stateSource = uint8(0); stateAgeNs = 0;
                seiBytes(:) = 0; seiLength = uint32(0);
                ack.kind = 'WARMUP_ACK';
            end
            payload = uint8(unicode2native(jsonencode(ack), 'UTF-8'));
            n = uint32(numel(payload));
            prefix = uint8([bitand(bitshift(n, -24), 255), bitand(bitshift(n, -16), 255), ...
                            bitand(bitshift(n, -8), 255), bitand(n, 255)]);
            obj.Ack = javaMethod('wrap', 'java.nio.ByteBuffer', typecast([prefix payload], 'int8'));
            if used > total
                obj.Buffer.limit(int32(used));
                obj.Buffer.position(int32(total));
                obj.Buffer.compact();
            else
                obj.Buffer.clear();
            end
            obj.Client.write(obj.Ack);
            if ~obj.Ack.hasRemaining(), obj.Ack = []; end
        end

        function releaseImpl(obj)
            if ~isempty(obj.Client), obj.Client.close(); end
            if ~isempty(obj.Server), obj.Server.close(); end
            obj.Client = [];
            obj.Server = [];
        end

        function sample = getSampleTimeImpl(obj)
            sample = createSampleTime(obj, 'Type', 'Discrete', 'SampleTime', obj.SampleTime);
        end

        function [a,b,c,d,e,f,g,h,i,j,k,l,m] = getOutputSizeImpl(obj)
            a = [obj.Height obj.Width]; b = [obj.Height / 2 obj.Width / 2]; c = [obj.Height / 2 obj.Width / 2];
            d = [1 1]; e = [1 1]; f = [1 1]; g = [1 1];
            h = [13 1]; i = [1 1];
            j = [1 1]; k = [1 1];
            l = [16384 1]; m = [1 1];
        end
        function [a,b,c,d,e,f,g,h,i,j,k,l,m] = getOutputDataTypeImpl(~)
            a = 'uint8'; b = 'uint8'; c = 'uint8'; d = 'logical';
            e = 'double'; f = 'double'; g = 'uint32';
            h = 'double'; i = 'logical';
            j = 'uint8'; k = 'double';
            l = 'uint8'; m = 'uint32';
        end
        function [a,b,c,d,e,f,g,h,i,j,k,l,m] = isOutputComplexImpl(~)
            a = false; b = false; c = false; d = false; e = false; f = false; g = false;
            h = false; i = false;
            j = false; k = false;
            l = false; m = false;
        end
        function [a,b,c,d,e,f,g,h,i,j,k,l,m] = isOutputFixedSizeImpl(~)
            a = true; b = true; c = true; d = true; e = true; f = true; g = true;
            h = true; i = true;
            j = true; k = true;
            l = true; m = true;
        end
    end
end
