"""受限于 libavcodec 57/libavutil 55 的持续 H.264 独立帧解码器。"""

import ctypes


class _FramePrefix(ctypes.Structure):
    _fields_ = [("data", ctypes.c_void_p * 8), ("linesize", ctypes.c_int * 8),
                ("extended_data", ctypes.c_void_p), ("width", ctypes.c_int),
                ("height", ctypes.c_int), ("nb_samples", ctypes.c_int), ("format", ctypes.c_int)]


class NativeDecoder:
    """仅处理会话指定尺寸、逐帧独立解码的 YUV420P 码流。"""

    def __init__(self, *, width=1280, height=720):
        if any(type(value) is not int or not 2 <= value <= 8192 or value % 2 for value in (width, height)):
            raise ValueError("YUV420P 解码宽高必须是 2–8192 的偶数")
        self.width, self.height = width, height
        self.codec = ctypes.CDLL("libavcodec.so.57")
        self.util = ctypes.CDLL("libavutil.so.55")
        ptr = ctypes.c_void_p
        self.codec.avcodec_version.restype = ctypes.c_uint
        self.util.avutil_version.restype = ctypes.c_uint
        if self.codec.avcodec_version() >> 16 != 57 or self.util.avutil_version() >> 16 != 55:
            raise RuntimeError("不支持的 FFmpeg 解码库 ABI")
        signatures = ((self.codec, "avcodec_find_decoder_by_name", [ctypes.c_char_p], ptr),
                      (self.codec, "avcodec_alloc_context3", [ptr], ptr),
                      (self.codec, "avcodec_open2", [ptr, ptr, ptr], ctypes.c_int),
                      (self.codec, "avcodec_free_context", [ctypes.POINTER(ptr)], None),
                      (self.codec, "av_packet_alloc", [], ptr),
                      (self.codec, "av_packet_free", [ctypes.POINTER(ptr)], None),
                      (self.codec, "av_packet_from_data", [ptr, ptr, ctypes.c_int], ctypes.c_int),
                      (self.codec, "av_packet_unref", [ptr], None),
                      (self.codec, "avcodec_send_packet", [ptr, ptr], ctypes.c_int),
                      (self.codec, "avcodec_receive_frame", [ptr, ptr], ctypes.c_int),
                      (self.util, "av_mallocz", [ctypes.c_size_t], ptr),
                      (self.util, "av_free", [ptr], None),
                      (self.util, "av_frame_alloc", [], ptr),
                      (self.util, "av_frame_unref", [ptr], None),
                      (self.util, "av_frame_free", [ctypes.POINTER(ptr)], None))
        for library, name, arguments, result in signatures:
            function = getattr(library, name)
            function.argtypes, function.restype = arguments, result
        self.codec.avcodec_register_all()
        decoder = self.codec.avcodec_find_decoder_by_name(b"h264")
        if not decoder:
            raise RuntimeError("系统 H.264 解码器不可用")
        self.context = ctypes.c_void_p(self.codec.avcodec_alloc_context3(decoder))
        self.packet = ctypes.c_void_p(self.codec.av_packet_alloc())
        self.frame = ctypes.c_void_p(self.util.av_frame_alloc())
        try:
            if not self.context.value or not self.packet.value or not self.frame.value:
                raise RuntimeError("无法分配视频解码器")
            if self.codec.avcodec_open2(self.context, decoder, None) < 0:
                raise RuntimeError("无法启动 H.264 解码器")
        except Exception:
            self.close()
            raise

    def decode(self, access_unit):
        data = self.util.av_mallocz(len(access_unit) + 64)
        if not data:
            raise RuntimeError("无法分配解码输入")
        ctypes.memmove(data, access_unit, len(access_unit))
        if self.codec.av_packet_from_data(self.packet, data, len(access_unit)) < 0:
            self.util.av_free(data)
            raise RuntimeError("无法准备解码输入")
        try:
            if self.codec.avcodec_send_packet(self.context, self.packet) < 0:
                raise ValueError("H.264 输入失败")
        finally:
            self.codec.av_packet_unref(self.packet)
        if self.codec.avcodec_receive_frame(self.context, self.frame) < 0:
            raise ValueError("未能立即解码独立帧，不支持缓存或重排帧")
        try:
            frame = ctypes.cast(self.frame, ctypes.POINTER(_FramePrefix)).contents
            if (frame.width, frame.height, frame.format) != (self.width, self.height, 0):
                raise ValueError("解码输出尺寸或像素格式与会话不一致")
            rows = []
            for index, width, height in ((0, self.width, self.height),
                                         (1, self.width // 2, self.height // 2),
                                         (2, self.width // 2, self.height // 2)):
                if not frame.data[index] or abs(frame.linesize[index]) < width:
                    raise ValueError("解码输出图像平面无效")
                rows.extend(ctypes.string_at(frame.data[index] + row * frame.linesize[index], width)
                            for row in range(height))
            return b"".join(rows)
        finally:
            self.util.av_frame_unref(self.frame)

    def close(self):
        if getattr(self, "packet", None) and self.packet.value:
            self.codec.av_packet_free(ctypes.byref(self.packet))
        if getattr(self, "frame", None) and self.frame.value:
            self.util.av_frame_free(ctypes.byref(self.frame))
        if getattr(self, "context", None) and self.context.value:
            self.codec.avcodec_free_context(ctypes.byref(self.context))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
