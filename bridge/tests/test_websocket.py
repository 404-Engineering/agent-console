import tests  # noqa: F401  (FX0: installs the kill tripwire before anything else)
import base64
import json
import os
import socket
import struct
import threading
import time
import unittest

from console_bridge import websocket as w
from console_bridge.websocket import (FrameParser, HandshakeError, ProtocolError, WebSocket,
                                      encode_frame)

MASK = b"\x11\x22\x33\x44"


class WSClient:
    """A small hand-written WebSocket client for tests (masks every frame it sends)."""

    def __init__(self, sock):
        self.sock = sock
        self.parser = FrameParser(max_message=64 * 1024 * 1024, require_mask=False)
        self.auto_pong = True
        self.pings = 0

    @classmethod
    def connect(cls, port, path="/v1/stream", headers=None, key=None):
        """Returns (client or None, status, raw response head)."""
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        key = key or base64.b64encode(os.urandom(16)).decode()
        h = {"Host": "127.0.0.1", "Upgrade": "websocket", "Connection": "Upgrade",
             "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"}
        h.update(headers or {})
        req = "GET %s HTTP/1.1\r\n" % path + "".join(
            "%s: %s\r\n" % (k, v) for k, v in h.items() if v is not None) + "\r\n"
        s.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(1)
            if not chunk:
                break
            head += chunk
        status = int(head.split(b" ", 2)[1]) if head else None
        if status != 101:
            rest = b""
            try:
                while True:
                    c = s.recv(65536)
                    if not c:
                        break
                    rest += c
            except OSError:
                pass
            s.close()
            return None, status, head + rest
        accept = [l for l in head.decode().split("\r\n") if l.lower().startswith("sec-websocket-accept:")]
        assert accept and accept[0].split(":", 1)[1].strip() == w.accept_key(key)
        return cls(s), status, head

    def send_frame(self, opcode, payload=b"", fin=True, mask=True, rsv=0):
        self.sock.sendall(encode_frame(opcode, payload, fin=fin, mask_key=MASK if mask else None, rsv=rsv))

    def send_json(self, obj):
        self.send_frame(w.OP_TEXT, json.dumps(obj).encode())

    def recv(self, timeout=5.0):
        """Next message (opcode, payload); answers pings. None on timeout; ('eof', b'') on EOF."""
        end = time.monotonic() + timeout
        while True:
            msg = self.parser.next_message()
            if msg is not None:
                op, payload = msg
                if op == w.OP_PING:
                    self.pings += 1
                    if self.auto_pong:
                        try:
                            self.send_frame(w.OP_PONG, payload)
                        except OSError:
                            pass
                    continue
                return msg
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                return None
            except OSError:
                return ("eof", b"")
            if not data:
                return ("eof", b"")
            self.parser.feed(data)

    def recv_json(self, timeout=5.0, type=None, skip=("heartbeat",)):
        """Next JSON message (of `type` if given). None on timeout/close."""
        end = time.monotonic() + timeout
        while True:
            msg = self.recv(max(0.0, end - time.monotonic()))
            if msg is None or msg[0] in ("eof", w.OP_CLOSE):
                self.last_close = msg
                return None
            if msg[0] != w.OP_TEXT:
                continue
            obj = json.loads(msg[1])
            if obj.get("type") in skip and obj.get("type") != type:
                continue
            if type is None or obj.get("type") == type:
                return obj

    def wait_close(self, timeout=5.0):
        """Read until a close frame; returns (code, reason) or None."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = self.recv(max(0.0, end - time.monotonic()))
            if msg is None:
                return None
            if msg[0] == "eof":
                return ("eof", "")
            if msg[0] == w.OP_CLOSE:
                return w.parse_close_payload(msg[1])
        return None

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class HandshakeTests(unittest.TestCase):
    def test_accept_key_rfc_example(self):
        self.assertEqual(w.accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def headers(self, **over):
        h = {"Upgrade": "websocket", "Connection": "keep-alive, Upgrade",
             "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
        h.update(over)
        h = {k: v for k, v in h.items() if v is not None}

        class H(dict):
            def get(self, k, d=None):
                for kk, v in self.items():
                    if kk.lower() == k.lower():
                        return v
                return d
        return H(h)

    def test_valid(self):
        self.assertEqual(w.check_handshake("GET", self.headers()), "dGhlIHNhbXBsZSBub25jZQ==")
        resp = w.handshake_response("dGhlIHNhbXBsZSBub25jZQ==")
        self.assertTrue(resp.startswith(b"HTTP/1.1 101 "))
        self.assertIn(b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n", resp)

    def test_refusals(self):
        cases = [("POST", {}, 405), ("GET", {"Upgrade": None}, 400),
                 ("GET", {"Upgrade": "h2c"}, 400), ("GET", {"Connection": "close"}, 400),
                 ("GET", {"Sec-WebSocket-Version": "8"}, 426),
                 ("GET", {"Sec-WebSocket-Key": None}, 400),
                 ("GET", {"Sec-WebSocket-Key": "short"}, 400),
                 ("GET", {"Sec-WebSocket-Key": base64.b64encode(b"x" * 15).decode()}, 400)]
        for method, over, status in cases:
            with self.subTest(over=over), self.assertRaises(HandshakeError) as cm:
                w.check_handshake(method, self.headers(**over))
            self.assertEqual(cm.exception.status, status)


class ParserTests(unittest.TestCase):
    def parse(self, data, **kw):
        p = FrameParser(**kw)
        p.feed(data)
        out = []
        while True:
            m = p.next_message()
            if m is None:
                return out
            out.append(m)

    def test_masked_text(self):
        self.assertEqual(self.parse(encode_frame(w.OP_TEXT, "héllo".encode(), mask_key=MASK)),
                         [(w.OP_TEXT, "héllo".encode())])

    def test_byte_at_a_time(self):
        data = encode_frame(w.OP_BINARY, bytes(range(256)) * 300, mask_key=MASK)  # 64-bit? no: 16-bit
        p = FrameParser(max_message=10 ** 6)
        got = None
        for i in range(len(data)):
            p.feed(data[i:i + 1])
            got = p.next_message() or got
        self.assertEqual(got, (w.OP_BINARY, bytes(range(256)) * 300))

    def test_64bit_length(self):
        payload = b"a" * 70000
        frame = encode_frame(w.OP_BINARY, payload, mask_key=MASK)
        self.assertEqual(frame[1] & 0x7F, 127)
        self.assertEqual(self.parse(frame, max_message=10 ** 6), [(w.OP_BINARY, payload)])

    def test_fragmentation_with_interleaved_ping(self):
        data = (encode_frame(w.OP_TEXT, b"ab", fin=False, mask_key=MASK)
                + encode_frame(w.OP_PING, b"p", mask_key=MASK)
                + encode_frame(w.OP_CONT, b"cd", fin=False, mask_key=MASK)
                + encode_frame(w.OP_CONT, b"ef", fin=True, mask_key=MASK))
        self.assertEqual(self.parse(data), [(w.OP_PING, b"p"), (w.OP_TEXT, b"abcdef")])

    def assertProto(self, data, code, **kw):
        with self.assertRaises(ProtocolError) as cm:
            self.parse(data, **kw)
        self.assertEqual(cm.exception.code, code)

    def test_errors(self):
        self.assertProto(encode_frame(w.OP_TEXT, b"x"), w.CLOSE_PROTOCOL_ERROR)          # unmasked
        self.assertProto(encode_frame(w.OP_TEXT, b"x", mask_key=MASK, rsv=4), w.CLOSE_PROTOCOL_ERROR)
        self.assertProto(encode_frame(0x3, b"x", mask_key=MASK), w.CLOSE_PROTOCOL_ERROR)
        self.assertProto(encode_frame(w.OP_PING, b"x", fin=False, mask_key=MASK), w.CLOSE_PROTOCOL_ERROR)
        self.assertProto(encode_frame(w.OP_PING, b"x" * 126, mask_key=MASK), w.CLOSE_PROTOCOL_ERROR)
        self.assertProto(encode_frame(w.OP_CONT, b"x", mask_key=MASK), w.CLOSE_PROTOCOL_ERROR)
        self.assertProto(encode_frame(w.OP_TEXT, b"a", fin=False, mask_key=MASK)
                         + encode_frame(w.OP_TEXT, b"b", mask_key=MASK), w.CLOSE_PROTOCOL_ERROR)
        self.assertProto(encode_frame(w.OP_TEXT, b"\xff\xfe", mask_key=MASK), w.CLOSE_INVALID_DATA)
        self.assertProto(encode_frame(w.OP_TEXT, b"x" * 101, mask_key=MASK), w.CLOSE_TOO_BIG,
                         max_message=100)
        # fragments add up past the limit
        self.assertProto(encode_frame(w.OP_TEXT, b"x" * 60, fin=False, mask_key=MASK)
                         + encode_frame(w.OP_CONT, b"x" * 60, mask_key=MASK), w.CLOSE_TOO_BIG,
                         max_message=100)
        # the length header alone is enough to refuse: no need to receive the body
        head = struct.pack("!BBQ", 0x82, 0x80 | 127, 10 ** 9) + MASK
        self.assertProto(head, w.CLOSE_TOO_BIG, max_message=100)

    def test_close_payload(self):
        self.assertEqual(w.parse_close_payload(b""), (w.CLOSE_NO_STATUS, ""))
        self.assertEqual(w.parse_close_payload(w.close_payload(1000, "bye")), (1000, "bye"))
        for bad in (b"\x03", struct.pack("!H", 1005), struct.pack("!H", 999), struct.pack("!H", 1000) + b"\xff"):
            with self.assertRaises(ProtocolError):
                w.parse_close_payload(bad)


class ConnTestCase(unittest.TestCase):
    """A WebSocket over a socketpair, its loop in a thread; the test is the client."""

    def start(self, on_message=None, on_tick=None, **opts):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        opts.setdefault("tick", 0.02)
        opts.setdefault("close_timeout", 0.2)
        self.ws = WebSocket(a, **opts)
        self.client = WSClient(b)
        self.result = []
        on_message = on_message or (lambda op, data: self.ws.send_text(data.decode()) if op == w.OP_TEXT
                                    else self.ws.send_binary(data))
        self.thread = threading.Thread(target=lambda: self.result.append(self.ws.run(on_message, on_tick)),
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 5)
        self.addCleanup(self.ws.close)
        return self.ws, self.client

    def ended(self, timeout=5):
        self.thread.join(timeout)
        self.assertFalse(self.thread.is_alive())
        return self.result[0]


class ConnectionTests(ConnTestCase):
    def test_echo_text_binary_fragmented(self):
        ws, c = self.start()
        c.send_frame(w.OP_TEXT, b"hi")
        self.assertEqual(c.recv(), (w.OP_TEXT, b"hi"))
        c.send_frame(w.OP_BINARY, b"\x00\x01")
        self.assertEqual(c.recv(), (w.OP_BINARY, b"\x00\x01"))
        c.send_frame(w.OP_TEXT, b"fr", fin=False)
        c.send_frame(w.OP_CONT, b"ag")
        self.assertEqual(c.recv(), (w.OP_TEXT, b"frag"))

    def test_initial_bytes_are_used(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        ws = WebSocket(a, initial=encode_frame(w.OP_TEXT, b"early", mask_key=MASK), tick=0.02)
        got = []
        t = threading.Thread(target=ws.run, args=(lambda op, d: (got.append(d), ws.close()),), daemon=True)
        t.start()
        c = WSClient(b)
        self.assertEqual(c.wait_close()[0], 1000)
        c.send_frame(w.OP_CLOSE, w.close_payload(1000))
        t.join(5)
        self.assertEqual(got, [b"early"])

    def test_ping_answered_with_pong(self):
        ws, c = self.start()
        c.send_frame(w.OP_PING, b"abc")
        self.assertEqual(c.recv(), (w.OP_PONG, b"abc"))

    def test_server_pings_and_counts_pongs(self):
        ws, c = self.start(ping_interval=0.1)
        c.recv(timeout=0.5)
        self.assertGreaterEqual(c.pings, 2)
        time.sleep(0.05)
        self.assertGreaterEqual(ws.pongs_received, 1)
        self.assertTrue(self.thread.is_alive())

    def test_dead_peer_dropped(self):
        ws, c = self.start(ping_interval=0.05, dead_timeout=0.3)
        c.auto_pong = False            # never answers and never sends
        code, reason = self.ended(3)
        self.assertEqual((code, reason), (w.CLOSE_ABNORMAL, "dead peer"))

    def test_live_peer_kept(self):
        ws, c = self.start(ping_interval=0.05, dead_timeout=0.3)
        c.recv(timeout=0.8)            # answers pings
        self.assertTrue(self.thread.is_alive())

    def test_client_close(self):
        ws, c = self.start()
        c.send_frame(w.OP_CLOSE, w.close_payload(1000, "bye"))
        self.assertEqual(c.wait_close(), (1000, ""))
        self.assertEqual(self.ended(), (1000, "bye"))

    def test_client_close_no_status(self):
        ws, c = self.start()
        c.send_frame(w.OP_CLOSE, b"")
        self.assertEqual(c.wait_close()[0], 1000)
        self.assertEqual(self.ended()[0], w.CLOSE_NO_STATUS)

    def test_server_close(self):
        ws, c = self.start()
        threading.Thread(target=ws.close, args=(1001, "going")).start()
        self.assertEqual(c.wait_close(), (1001, "going"))
        self.assertFalse(ws.send_text("late"))     # nothing after close
        c.send_frame(w.OP_CLOSE, w.close_payload(1001))
        self.assertEqual(self.ended()[0], 1001)

    def test_server_close_times_out_without_reply(self):
        ws, c = self.start(close_timeout=0.2)
        ws.close(1000)
        self.assertEqual(c.wait_close(), (1000, ""))
        self.assertEqual(self.ended()[0], 1000)

    def test_unmasked_frame_closes_1002(self):
        ws, c = self.start()
        c.send_frame(w.OP_TEXT, b"x", mask=False)
        self.assertEqual(c.wait_close()[0], w.CLOSE_PROTOCOL_ERROR)

    def test_too_big_closes_1009(self):
        ws, c = self.start(max_message=1000)
        c.send_frame(w.OP_TEXT, b"x" * 1001)
        self.assertEqual(c.wait_close()[0], w.CLOSE_TOO_BIG)

    def test_bad_utf8_closes_1007(self):
        ws, c = self.start()
        c.send_frame(w.OP_TEXT, b"\xc3\x28")
        self.assertEqual(c.wait_close()[0], w.CLOSE_INVALID_DATA)

    def test_peer_eof(self):
        ws, c = self.start()
        c.sock.shutdown(socket.SHUT_RDWR)
        self.assertEqual(self.ended()[0], w.CLOSE_ABNORMAL)

    def test_handler_exception_closes_1011(self):
        def boom(op, data):
            raise RuntimeError("x")
        ws, c = self.start(on_message=boom)
        c.send_frame(w.OP_TEXT, b"x")
        self.assertEqual(c.wait_close()[0], w.CLOSE_INTERNAL)

    def test_on_tick_runs(self):
        ticks = []
        ws, c = self.start(on_tick=ticks.append)
        time.sleep(0.2)
        self.assertGreaterEqual(len(ticks), 3)

    def test_backpressure_drop_then_hard_limit(self):
        ws, c = self.start(soft_limit=64 * 1024, hard_limit=1024 * 1024, ping_interval=100)
        c.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        chunk = "x" * 8192
        results = [ws.send_text(chunk, droppable=True) for _ in range(2000)]
        self.assertIn(False, results)              # some dropped
        self.assertGreater(ws.dropped, 0)
        self.assertLessEqual(ws.queued_bytes, 64 * 1024 + 8192 + 16)
        # non-droppable messages beyond the hard limit close the socket instead of growing
        for _ in range(400):
            if not ws.send_text(chunk):
                break
        self.assertLessEqual(ws.queued_bytes, 1024 * 1024)
        # the client now reads: it gets data, then the close frame
        self.assertEqual(c.wait_close(timeout=10)[0], w.CLOSE_POLICY)

    def test_write_stall_dropped(self):
        ws, c = self.start(write_timeout=0.3, ping_interval=100, dead_timeout=100,
                           soft_limit=10 ** 7, hard_limit=10 ** 8)
        for _ in range(200):               # far more than the socket buffers hold
            ws.send_text("y" * 65536)
        self.assertEqual(self.ended(5), (w.CLOSE_ABNORMAL, "write stalled"))

    def test_concurrent_senders(self):
        ws, c = self.start(ping_interval=100)
        def sender(n):
            for i in range(200):
                ws.send_text("%d:%d" % (n, i))
        ts = [threading.Thread(target=sender, args=(n,)) for n in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        got = []
        while len(got) < 800:
            m = c.recv(timeout=5)
            self.assertIsNotNone(m)
            got.append(m[1].decode())
        for n in range(4):   # per-sender order kept, every message whole
            self.assertEqual([g for g in got if g.startswith("%d:" % n)], ["%d:%d" % (n, i) for i in range(200)])

    def test_pipe_fds_closed(self):
        ws, c = self.start()
        r, wfd = ws._wake_r, ws._wake_w
        ws.close()
        c.wait_close()
        c.send_frame(w.OP_CLOSE, w.close_payload(1000))
        self.ended()
        for fd in (r, wfd):
            with self.assertRaises(OSError):
                os.fstat(fd)


if __name__ == "__main__":
    unittest.main()
