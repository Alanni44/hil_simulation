"""H.264 Annex B 访问单元的 RTP 分包和 UDP 发送。"""

import ctypes
import ipaddress
import os
import socket
import struct

from .network_links import observe_interface


class _IOVec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("length", ctypes.c_size_t)]


class _MsgHdr(ctypes.Structure):
    _fields_ = [("name", ctypes.c_void_p), ("name_length", ctypes.c_uint),
                ("iov", ctypes.POINTER(_IOVec)), ("iov_length", ctypes.c_size_t),
                ("control", ctypes.c_void_p), ("control_length", ctypes.c_size_t), ("flags", ctypes.c_int)]


class _MMsgHdr(ctypes.Structure):
    _fields_ = [("header", _MsgHdr), ("length", ctypes.c_uint)]


class _SockAddrIn(ctypes.Structure):
    _fields_ = [("family", ctypes.c_ushort), ("port", ctypes.c_ushort),
                ("address", ctypes.c_ubyte * 4), ("padding", ctypes.c_ubyte * 8)]


class RtpSendError(OSError):
    """发送失败，同时保留该次调用中已交给本机网络栈的报文数量。"""

    def __init__(self, error, packets_sent, bytes_sent):
        super().__init__(error, os.strerror(error))
        self.packets_sent = packets_sent
        self.bytes_sent = bytes_sent


_sendmmsg = ctypes.CDLL(None, use_errno=True).sendmmsg
_sendmmsg.argtypes = (ctypes.c_int, ctypes.POINTER(_MMsgHdr), ctypes.c_uint, ctypes.c_int)
_sendmmsg.restype = ctypes.c_int
_IP_UNICAST_IF = getattr(socket, "IP_UNICAST_IF", 50)  # Linux IPv4 单播出口接口


def output_addresses(destination, network_source, output_interface):
    """规范化本机回环或显式指定的现场联调地址。"""
    try:
        host, port = destination
        address = ipaddress.ip_address(host)
    except (TypeError, ValueError) as exc:
        raise ValueError("需要 IPv4 和端口") from exc
    if address.version != 4 or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("需要有效的 IPv4 和端口")
    if network_source is None:
        if not address.is_loopback:
            raise ValueError("默认仅允许本机回环；现场联调须显式指定源地址和网卡")
        bind_host = "127.0.0.1"
    else:
        source = ipaddress.ip_address(network_source)
        if (source.version != 4 or source.is_loopback or source.is_unspecified or source.is_multicast
                or address.is_loopback or address.is_unspecified or address.is_multicast
                or str(address) == "255.255.255.255" or not output_interface):
            raise ValueError("现场联调需要非回环 IPv4 单播目标、源地址和出口网卡")
        bind_host = str(source)
    return (str(address), port), bind_host


def _nal_units(access_unit):
    if not isinstance(access_unit, bytes) or not access_unit:
        raise ValueError("需要非空 H.264 Annex B 访问单元")
    starts = []
    position = 0
    while True:
        found = access_unit.find(b"\x00\x00\x01", position)
        if found < 0:
            break
        start = found - 1 if found > position and access_unit[found - 1] == 0 else found
        starts.append((start, found + 3 - start))
        position = found + 3
    if not starts or starts[0][0] != 0:
        raise ValueError("H.264 数据必须以 Annex B 起始码开头")
    units = []
    for index, (start, prefix) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(access_unit)
        nal = access_unit[start + prefix:end]
        if not nal or nal[0] & 0x80 or not 1 <= (nal[0] & 31) <= 23:
            raise ValueError("H.264 NAL 单元无效")
        units.append(nal)
    return units


class H264RtpPacketizer:
    """按 90kHz RTP 时钟封装一个访问单元；超长 NAL 采用 FU-A。"""

    def __init__(self, *, ssrc, sequence=0, payload_type=96, max_datagram=1200):
        if (type(ssrc) is not int or not 0 <= ssrc <= 0xffffffff
                or type(sequence) is not int or not 0 <= sequence <= 0xffff
                or type(payload_type) is not int or not 0 <= payload_type <= 127
                or type(max_datagram) is not int or not 15 <= max_datagram <= 65507):
            raise ValueError("RTP 会话参数无效")
        self.ssrc, self.sequence = ssrc, sequence
        self.payload_type, self.max_datagram = payload_type, max_datagram

    def packetize(self, access_unit, *, model_step):
        if type(model_step) is not int or model_step < 0:
            raise ValueError("模型步号必须是非负整数")
        nals = _nal_units(access_unit)
        max_payload = self.max_datagram - 12
        payloads = []
        for nal in nals:
            if len(nal) <= max_payload:
                payloads.append(nal)
                continue
            indicator = (nal[0] & 0xe0) | 28
            nal_type = nal[0] & 31
            body = nal[1:]
            chunk_size = max_payload - 2
            for offset in range(0, len(body), chunk_size):
                chunk = body[offset:offset + chunk_size]
                flags = (0x80 if offset == 0 else 0) | (0x40 if offset + len(chunk) == len(body) else 0)
                payloads.append(bytes((indicator, flags | nal_type)) + chunk)
        timestamp = (model_step * 90) & 0xffffffff
        packets = []
        for index, payload in enumerate(payloads):
            marker = 0x80 if index == len(payloads) - 1 else 0
            header = struct.pack("!BBHII", 0x80, marker | self.payload_type,
                                 self.sequence, timestamp, self.ssrc)
            packets.append(header + payload)
            self.sequence = (self.sequence + 1) & 0xffff
        return tuple(packets)


class RtpUdpSender:
    """在 Linux 上批量发送已分包的 RTP；本地发送成功不代表接收端消费。"""

    def __init__(self, destination, *, bind=("0.0.0.0", 0), interface=None):
        self.destination = destination
        self.interface = interface
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if interface is not None:
                if type(interface) is not str or not interface:
                    raise ValueError("网卡名称不能为空")
                index = socket.if_nametoindex(interface)
                self._socket.setsockopt(socket.IPPROTO_IP, _IP_UNICAST_IF, struct.pack("!I", index))
            self._socket.bind(bind)
            host, port = socket.getaddrinfo(destination[0], destination[1], socket.AF_INET,
                                            socket.SOCK_DGRAM)[0][4]
            address = ipaddress.ip_address(host)
            if interface is not None and (address.is_multicast or address.is_unspecified or host == "255.255.255.255"):
                raise ValueError("指定出口接口仅支持 IPv4 单播目标")
            self._destination = _SockAddrIn(socket.AF_INET, socket.htons(port),
                                            (ctypes.c_ubyte * 4).from_buffer_copy(socket.inet_aton(host)))
        except (OSError, ValueError, TypeError):
            self._socket.close()
            raise

    @property
    def local_address(self):
        return self._socket.getsockname()

    def send(self, packets):
        sent_bytes = 0
        sent_packets = 0
        for offset in range(0, len(packets), 1024):
            batch = packets[offset:offset + 1024]
            buffers = [(ctypes.c_ubyte * len(packet)).from_buffer(packet) if isinstance(packet, bytearray)
                       else ctypes.create_string_buffer(packet, len(packet)) for packet in batch]
            vectors = (_IOVec * len(batch))(*(_IOVec(ctypes.addressof(buffer), len(packet))
                                               for buffer, packet in zip(buffers, batch)))
            messages = (_MMsgHdr * len(batch))()
            for index in range(len(batch)):
                messages[index].header.name = ctypes.addressof(self._destination)
                messages[index].header.name_length = ctypes.sizeof(self._destination)
                messages[index].header.iov = ctypes.pointer(vectors[index])
                messages[index].header.iov_length = 1
            done = 0
            while done < len(batch):
                pointer = ctypes.cast(ctypes.byref(messages, done * ctypes.sizeof(_MMsgHdr)),
                                      ctypes.POINTER(_MMsgHdr))
                count = _sendmmsg(self._socket.fileno(), pointer, len(batch) - done, 0)
                if count < 0:
                    error = ctypes.get_errno()
                    raise RtpSendError(error, sent_packets, sent_bytes)
                sent_bytes += sum(messages[index].length for index in range(done, done + count))
                sent_packets += count
                done += count
        return sent_bytes

    def close(self):
        self._socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class RedundantRtpUdpSender:
    """仅依据本机载波在帧边界从主路单向切换到备用路。"""

    def __init__(self, primary, backup):
        if primary[2] == backup[2]:
            raise ValueError("主路和备用路必须指定不同网卡")
        self._links = {"primary": primary, "backup": backup}
        self._senders = {}
        self.active = "primary"
        try:
            for name, (destination, source, interface) in self._links.items():
                self._senders[name] = RtpUdpSender(destination, bind=(source, 0), interface=interface)
        except Exception:
            self.close()
            raise

    def prepare_send(self):
        """发送前观察载波；返回切换信息，不判断目标接收状态。"""
        current = observe_interface(self._links[self.active][2])
        if current["linux_link_type"] != 1:
            raise OSError("视频主备接口不是以太网")
        if current["carrier"] is True:
            return None
        if current["carrier"] is None:
            raise OSError("视频活动链路载波状态未知")
        if self.active == "backup":
            raise OSError("视频备用链路无载波")
        backup = observe_interface(self._links["backup"][2])
        if backup["linux_link_type"] != 1 or backup["carrier"] is not True:
            raise OSError("视频主路无载波且备用链路不可用")
        self.active = "backup"
        return {"previous_channel": "primary", "active_channel": "backup",
                "primary_link": current, "backup_link": backup}

    def send(self, packets):
        return self._senders[self.active].send(packets)

    def close(self):
        for sender in self._senders.values():
            sender.close()
        self._senders.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
