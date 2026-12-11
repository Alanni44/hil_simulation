"""外部 UDP/TCP 触发及可选软件运行控制草案。"""

import argparse
import hashlib
import hmac
import json
import select
import socket
import struct
import time
import uuid
from pathlib import Path


def canonical_payload(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


class ExternalTriggerServer:
    """单线程非阻塞接收；调用方在自己的调度线程调用 poll。"""

    def __init__(self, bind, *, key, client_id, run_id, transport="udp", control_handler=None):
        if type(key) is not bytes or len(key) < 32:
            raise ValueError("触发密钥至少需要 32 字节")
        if not client_id or not run_id:
            raise ValueError("触发客户端和试验 ID 不能为空")
        if transport not in ("udp", "tcp"):
            raise ValueError("触发传输仅支持 udp 或 tcp")
        self.key, self.client_id, self.run_id, self.transport = key, client_id, run_id, transport
        self.control_handler = control_handler
        self._seen = {}
        self._connections = {}
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if transport == "udp" else socket.SOCK_STREAM)
        try:
            self.socket.bind(bind)
            if transport == "tcp":
                self.socket.listen(8)
            self.socket.setblocking(False)
        except Exception:
            self.socket.close()
            raise

    @property
    def address(self):
        return self.socket.getsockname()

    def poll(self, run, model_step, *, model_observation=None, allow_trigger=True):
        if self.transport == "tcp":
            return self._poll_tcp(run, model_step, model_observation, allow_trigger)
        try:
            raw, peer = self.socket.recvfrom(8193)
        except BlockingIOError:
            return False
        response = self._handle(run, model_step, raw, peer, model_observation, allow_trigger)
        self.socket.sendto(canonical_payload(response), peer)
        return True

    def _handle(self, run, model_step, raw, peer, model_observation, allow_trigger):
        request_id = action = None
        result = "REJECTED"
        error = None
        try:
            if len(raw) > 8192:
                raise ValueError("消息过长")
            envelope = json.loads(raw.decode("utf-8"))
            if type(envelope) is not dict or set(envelope) != {"payload", "hmac_sha256"}:
                raise ValueError("消息结构无效")
            payload, signature = envelope["payload"], envelope["hmac_sha256"]
            if type(payload) is not dict or type(signature) is not str:
                raise ValueError("消息结构无效")
            expected = hmac.new(self.key, canonical_payload(payload), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, signature):
                raise ValueError("身份验证失败")
            if set(payload) != {"version", "client_id", "run_id", "request_id", "issued_at_ms", "action", "event"}:
                raise ValueError("触发字段无效")
            request_id = payload["request_id"]
            if (payload["version"] != 1 or payload["client_id"] != self.client_id or payload["run_id"] != self.run_id
                    or type(request_id) is not str or not 1 <= len(request_id) <= 128
                    or type(payload["issued_at_ms"]) is not int):
                raise ValueError("客户端、试验或请求标识无效")
            now_ms = time.time_ns() // 1_000_000
            if not now_ms - 5000 <= payload["issued_at_ms"] <= now_ms + 1000:
                raise ValueError("触发请求不在有效期内")
            self._seen = {item: expires for item, expires in self._seen.items() if expires >= now_ms}
            if request_id in self._seen:
                raise ValueError("重复请求")
            self._seen[request_id] = payload["issued_at_ms"] + 5000
            action, event = payload["action"], payload["event"]
            if action in ("PAUSE", "RESUME", "STOP") and event is None and self.control_handler is not None:
                result = self.control_handler(action)
            else:
                if not allow_trigger or run.state != "ARMED":
                    raise ValueError("当前运行未等待触发")
                if action == "TRIGGER" and event is None and run.policy["trigger_kind"] == "MANUAL":
                    run.advance(model_step, manual_trigger=True, model_observation=model_observation)
                elif (action == "EVENT" and type(event) is str and event == run.policy["trigger_value"]
                      and run.policy["trigger_kind"] == "EVENT"):
                    run.advance(model_step, event=event, model_observation=model_observation)
                else:
                    raise ValueError("触发动作与策略不匹配")
                result = "TRIGGERED"
        except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
            error = str(exc)
        response = {"version": 1, "request_id": request_id, "status": result, "error": error}
        kind = "CONTROL" if action in ("PAUSE", "RESUME", "STOP") else "TRIGGER"
        run._record("EXTERNAL_{}_{}".format(self.transport.upper(), kind), model_step, peer="{}:{}".format(*peer),
                    request_utf8=raw.decode("utf-8", errors="replace"), response=response)
        return response

    def _drop_connection(self, connection):
        self._connections.pop(connection)
        connection.close()

    def _poll_tcp(self, run, model_step, model_observation, allow_trigger):
        now = time.monotonic()
        for connection, state in list(self._connections.items()):
            if now - state["started"] > 3:
                self._drop_connection(connection)
        reading = [self.socket] + [connection for connection, state in self._connections.items()
                                   if state["response"] is None]
        writing = [connection for connection, state in self._connections.items() if state["response"] is not None]
        readable, writable, _ = select.select(reading, writing, [], 0)
        if self.socket in readable:
            connection, peer = self.socket.accept()
            connection.setblocking(False)
            if len(self._connections) >= 8:
                connection.close()
            else:
                self._connections[connection] = {"peer": peer, "started": now, "input": bytearray(), "response": None}
        processed = False
        for connection in readable:
            if connection is self.socket:
                continue
            state = self._connections[connection]
            try:
                chunk = connection.recv(8197 - len(state["input"]))
                if not chunk:
                    self._drop_connection(connection)
                    continue
                state["input"].extend(chunk)
                if len(state["input"]) >= 4:
                    length = struct.unpack_from("!I", state["input"])[0]
                    if not 1 <= length <= 8192 or len(state["input"]) > length + 4:
                        self._drop_connection(connection)
                    elif len(state["input"]) == length + 4:
                        result = self._handle(run, model_step, bytes(state["input"][4:]), state["peer"],
                                              model_observation, allow_trigger)
                        response = canonical_payload(result)
                        state["response"] = memoryview(struct.pack("!I", len(response)) + response)
                        processed = True
                        try:
                            state["response"] = state["response"][connection.send(state["response"]):]
                            if not state["response"]:
                                self._drop_connection(connection)
                        except BlockingIOError:
                            pass
                        if result["status"] == "STOP_REQUESTED":
                            return processed
            except (ConnectionError, OSError):
                self._drop_connection(connection)
        for connection in writable:
            try:
                state = self._connections[connection]
                state["response"] = state["response"][connection.send(state["response"]):]
                if not state["response"]:
                    self._drop_connection(connection)
            except (ConnectionError, OSError):
                self._drop_connection(connection)
        return processed

    def close(self):
        for connection in list(self._connections):
            self._drop_connection(connection)
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def main():
    parser = argparse.ArgumentParser(description="向软件试验发送 UDP/TCP 触发草案；响应未认证")
    parser.add_argument("--host", required=True, help="触发服务 IPv4 地址")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--key", type=Path, required=True, help="与服务端一致的原始密钥文件")
    parser.add_argument("--client", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--event", help="事件名称；省略则发送手动触发")
    parser.add_argument("--action", choices=("TRIGGER", "EVENT", "PAUSE", "RESUME", "STOP"), help="默认按事件参数选择触发方式")
    parser.add_argument("--transport", choices=("udp", "tcp"), default="udp")
    args = parser.parse_args()
    try:
        action = args.action or ("EVENT" if args.event is not None else "TRIGGER")
        if (action == "EVENT" and not args.event) or (action != "EVENT" and args.event is not None):
            raise ValueError("EVENT 需要事件名称，其他动作不能附带事件")
        key = args.key.read_bytes()
        if len(key) < 32:
            raise ValueError("触发密钥至少需要 32 字节")
        payload = {"version": 1, "client_id": args.client, "run_id": args.run_id,
                   "request_id": uuid.uuid4().hex, "issued_at_ms": time.time_ns() // 1_000_000,
                   "action": action, "event": args.event}
        signature = hmac.new(key, canonical_payload(payload), hashlib.sha256).hexdigest()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM if args.transport == "udp" else socket.SOCK_STREAM) as connection:
            connection.settimeout(3)
            connection.connect((args.host, args.port))
            request = canonical_payload({"payload": payload, "hmac_sha256": signature})
            if args.transport == "udp":
                connection.send(request)
                raw_response = connection.recv(8192)
            else:
                connection.sendall(struct.pack("!I", len(request)) + request)
                def read_exact(size):
                    data = bytearray()
                    while len(data) < size:
                        chunk = connection.recv(size - len(data))
                        if not chunk:
                            raise ValueError("TCP 响应不完整")
                        data.extend(chunk)
                    return bytes(data)
                length = struct.unpack("!I", read_exact(4))[0]
                if not 1 <= length <= 8192:
                    raise ValueError("TCP 响应长度无效")
                raw_response = read_exact(length)
            response = json.loads(raw_response.decode("utf-8"))
        print(json.dumps({"response_unverified": response}, ensure_ascii=False))
        expected_status = {"TRIGGER": "TRIGGERED", "EVENT": "TRIGGERED", "PAUSE": "PAUSED",
                           "RESUME": "RESUMED", "STOP": "STOP_REQUESTED"}[action]
        if response.get("status") != expected_status or response.get("request_id") != payload["request_id"]:
            raise ValueError("触发被拒绝或响应不对应本次请求")
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(1, "外部触发失败：{}\n".format(exc))


if __name__ == "__main__":
    main()
