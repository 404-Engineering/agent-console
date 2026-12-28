"""WebSocket (RFC 6455), server side, standard library only.

What it does:

* Handshake: `check_handshake(method, headers)` validates an upgrade request and returns the
  client key; `handshake_response(key)` is the `101 Switching Protocols` reply with
  `Sec-WebSocket-Accept`. No extensions (no compression) and no subprotocols.
* Frames: text, binary, continuation (fragmentation), ping, pong, close. Client frames must be
  masked (1002 otherwise); server frames are never masked. RSV bits must be 0. Control frames
  must be final and at most 125 bytes. Text must be valid UTF-8 (1007). A message larger than
  `max_message` closes the socket with 1009.
* `WebSocket.run(on_message, on_tick)`: one I/O loop in the calling thread (non-blocking socket,
  a selector and a wake pipe). It reads and writes, sends a ping every `ping_interval`
  seconds, and drops the peer when nothing has arrived for `dead_timeout` seconds or when a
  queued write makes no progress for `write_timeout` seconds. Reads and writes happen only in
  this thread, so a TLS socket is never used from two threads at once.
* `send_text` / `send_binary` are thread-safe: they queue the encoded frame and wake the loop.
  Backpressure: a `droppable=True` message is refused (returns False) when more than
  `soft_limit` bytes are already queued; any message that would take the queue past
  `hard_limit` closes the connection (1008, "too slow") instead of growing memory.
* `close(code, reason)` is thread-safe and starts the closing handshake; the loop ends when
  the peer answers or after `close_timeout` seconds.
"""

import base64
import collections
import hashlib
import os
import selectors
import socket
import ssl
import struct
import threading
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA
_DATA_OPS = (OP_TEXT, OP_BINARY)
_CONTROL_OPS = (OP_CLOSE, OP_PING, OP_PONG)

CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL_ERROR = 1002
CLOSE_UNSUPPORTED = 1003
CLOSE_NO_STATUS = 1005
CLOSE_ABNORMAL = 1006
CLOSE_INVALID_DATA = 1007
CLOSE_POLICY = 1008
CLOSE_TOO_BIG = 1009
CLOSE_INTERNAL = 1011

# Codes a peer may legally send in a close frame.
_VALID_PEER_CODES = {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014}

DEFAULT_MAX_MESSAGE = 64 * 1024
DEFAULT_PING_INTERVAL = 20.0
DEFAULT_DEAD_TIMEOUT = 60.0
DEFAULT_WRITE_TIMEOUT = 30.0
DEFAULT_CLOSE_TIMEOUT = 2.0
DEFAULT_SOFT_LIMIT = 256 * 1024
DEFAULT_HARD_LIMIT = 4 * 1024 * 1024
_READ_CHUNK = 65536
_READ_BUDGET = 512 * 1024       # bytes read per loop pass before handling messages


class HandshakeError(Exception):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


class ProtocolError(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.reason = reason


# ---------------------------------------------------------------------------
# Handshake
# ---------------------------------------------------------------------------

def accept_key(key):
    digest = hashlib.sha1((key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _tokens(value):
    return {t.strip().lower() for t in (value or "").split(",") if t.strip()}


def check_handshake(method, headers):
    """Validate an upgrade request. `headers` supports .get(name) (case-insensitive).

    Returns the Sec-WebSocket-Key. Raises HandshakeError(status, reason).
    """
    if method != "GET":
        raise HandshakeError(405, "upgrade needs GET")
    if "websocket" not in _tokens(headers.get("Upgrade")):
        raise HandshakeError(400, "no Upgrade: websocket")
    if "upgrade" not in _tokens(headers.get("Connection")):
        raise HandshakeError(400, "no Connection: upgrade")
    if (headers.get("Sec-WebSocket-Version") or "").strip() != "13":
        raise HandshakeError(426, "unsupported Sec-WebSocket-Version")
    key = (headers.get("Sec-WebSocket-Key") or "").strip()
    try:
        raw = base64.b64decode(key, validate=True)
    except (ValueError, TypeError):
        raise HandshakeError(400, "bad Sec-WebSocket-Key")
    if len(raw) != 16:
        raise HandshakeError(400, "bad Sec-WebSocket-Key")
    return key


def handshake_response(key):
    return ("HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n"
            "\r\n" % accept_key(key)).encode("ascii")


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

def _apply_mask(payload, mask):
    if not payload:
        return b""
    n = len(payload)
    m = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return (int.from_bytes(payload, "big") ^ m).to_bytes(n, "big")


def encode_frame(opcode, payload=b"", fin=True, mask_key=None, rsv=0):
    """One frame. The server never masks; `mask_key` (4 bytes) is for test clients."""
    payload = bytes(payload)
    b0 = (0x80 if fin else 0) | (rsv << 4) | opcode
    n = len(payload)
    mask_bit = 0x80 if mask_key is not None else 0
    if n < 126:
        head = struct.pack("!BB", b0, mask_bit | n)
    elif n < 65536:
        head = struct.pack("!BBH", b0, mask_bit | 126, n)
    else:
        head = struct.pack("!BBQ", b0, mask_bit | 127, n)
    if mask_key is not None:
        return head + mask_key + _apply_mask(payload, mask_key)
    return head + payload


def close_payload(code, reason=""):
    if code is None or code == CLOSE_NO_STATUS:
        return b""
    data = reason.encode("utf-8")[:120]
    return struct.pack("!H", code) + data


def parse_close_payload(payload):
    """(code, reason) from a close frame. Raises ProtocolError on a bad payload."""
    if not payload:
        return CLOSE_NO_STATUS, ""
    if len(payload) == 1:
        raise ProtocolError(CLOSE_PROTOCOL_ERROR, "bad close payload")
    code = struct.unpack("!H", payload[:2])[0]
    if code not in _VALID_PEER_CODES and not (3000 <= code <= 4999):
        raise ProtocolError(CLOSE_PROTOCOL_ERROR, "bad close code")
    try:
        reason = payload[2:].decode("utf-8")
    except UnicodeDecodeError:
        raise ProtocolError(CLOSE_INVALID_DATA, "close reason not UTF-8")
    return code, reason


class FrameParser:
    """Incremental frame parser and message assembler.

    feed(bytes); then call next_message() until it returns None. It returns
    (opcode, payload) for whole data messages and for each control frame.
    """

    def __init__(self, max_message=DEFAULT_MAX_MESSAGE, require_mask=True):
        self.max_message = max_message
        self.require_mask = require_mask
        self._buf = bytearray()
        self._frag_op = None
        self._frag = bytearray()

    def feed(self, data):
        self._buf += data

    def _frame(self):
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        rsv = (b0 >> 4) & 0x7
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        n = b1 & 0x7F
        if rsv:
            raise ProtocolError(CLOSE_PROTOCOL_ERROR, "reserved bits set")
        if opcode not in (OP_CONT,) + _DATA_OPS + _CONTROL_OPS:
            raise ProtocolError(CLOSE_PROTOCOL_ERROR, "unknown opcode")
        if self.require_mask and not masked:
            raise ProtocolError(CLOSE_PROTOCOL_ERROR, "client frames must be masked")
        if not self.require_mask and masked:
            raise ProtocolError(CLOSE_PROTOCOL_ERROR, "server frames must not be masked")
        pos = 2
        if n == 126:
            if len(buf) < 4:
                return None
            n = struct.unpack_from("!H", buf, 2)[0]
            pos = 4
        elif n == 127:
            if len(buf) < 10:
                return None
            n = struct.unpack_from("!Q", buf, 2)[0]
            if n >> 63:
                raise ProtocolError(CLOSE_PROTOCOL_ERROR, "bad length")
            pos = 10
        if opcode in _CONTROL_OPS:
            if not fin:
                raise ProtocolError(CLOSE_PROTOCOL_ERROR, "fragmented control frame")
            if n > 125:
                raise ProtocolError(CLOSE_PROTOCOL_ERROR, "control frame too long")
        elif n + len(self._frag) > self.max_message:
            raise ProtocolError(CLOSE_TOO_BIG, "message too big")
        mask = None
        if masked:
            if len(buf) < pos + 4:
                return None
            mask = bytes(buf[pos:pos + 4])
            pos += 4
        if len(buf) < pos + n:
            return None
        payload = bytes(buf[pos:pos + n])
        del buf[:pos + n]
        if mask is not None:
            payload = _apply_mask(payload, mask)
        return fin, opcode, payload

    def next_message(self):
        while True:
            fr = self._frame()
            if fr is None:
                return None
            fin, opcode, payload = fr
            if opcode in _CONTROL_OPS:
                return opcode, payload
            if opcode == OP_CONT:
                if self._frag_op is None:
                    raise ProtocolError(CLOSE_PROTOCOL_ERROR, "continuation without start")
                self._frag += payload
                if not fin:
                    continue
                op, data = self._frag_op, bytes(self._frag)
                self._frag_op, self._frag = None, bytearray()
            else:
                if self._frag_op is not None:
                    raise ProtocolError(CLOSE_PROTOCOL_ERROR, "new message inside a fragmented one")
                if not fin:
                    self._frag_op, self._frag = opcode, bytearray(payload)
                    continue
                op, data = opcode, payload
            if op == OP_TEXT:
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    raise ProtocolError(CLOSE_INVALID_DATA, "text not UTF-8")
            return op, data


# ---------------------------------------------------------------------------
# Connection
# ---------------------------------------------------------------------------

_OPEN, _CLOSING, _CLOSED = "open", "closing", "closed"


class WebSocket:
    """A server-side WebSocket on an already-upgraded socket (plain or TLS)."""

    def __init__(self, sock, *, initial=b"", max_message=DEFAULT_MAX_MESSAGE,
                 ping_interval=DEFAULT_PING_INTERVAL, dead_timeout=DEFAULT_DEAD_TIMEOUT,
                 write_timeout=DEFAULT_WRITE_TIMEOUT, close_timeout=DEFAULT_CLOSE_TIMEOUT,
                 soft_limit=DEFAULT_SOFT_LIMIT, hard_limit=DEFAULT_HARD_LIMIT,
                 tick=0.25, clock=time.monotonic):
        self.sock = sock
        self.parser = FrameParser(max_message=max_message, require_mask=True)
        if initial:
            self.parser.feed(initial)
        self.ping_interval = ping_interval
        self.dead_timeout = dead_timeout
        self.write_timeout = write_timeout
        self.close_timeout = close_timeout
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        self.tick = tick
        self.clock = clock
        self._lock = threading.Lock()
        self._out = collections.deque()   # bytes objects, whole frames
        self._out_bytes = 0
        self._head_sent = 0               # bytes of _out[0] already written
        self._state = _OPEN
        self._close_sent = False
        self._close_received = False
        self._closing_since = None
        self._pending_close = None        # (code, reason) asked for by another thread
        self.close_code = None            # how it ended
        self.close_reason = ""
        self.dropped = 0                  # droppable messages refused
        self.pings_sent = 0
        self.pongs_received = 0
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._has_initial = bool(initial)

    # -- thread-safe API ------------------------------------------------------
    @property
    def closed(self):
        return self._state != _OPEN

    @property
    def queued_bytes(self):
        with self._lock:
            return self._out_bytes

    def _wake(self):
        try:
            os.write(self._wake_w, b"x")
        except (BlockingIOError, OSError):
            pass

    def _enqueue(self, frame, droppable, control=False):
        with self._lock:
            if self._state != _OPEN and not control:
                return False
            if droppable and self._out_bytes > self.soft_limit:
                self.dropped += 1
                return False
            if self._out_bytes + len(frame) > self.hard_limit:
                if self._pending_close is None:
                    self._pending_close = (CLOSE_POLICY, "too slow")
                wake = True
                ok = False
            else:
                self._out.append(frame)
                self._out_bytes += len(frame)
                wake, ok = True, True
        if wake:
            self._wake()
        return ok

    def send_text(self, text, droppable=False):
        return self._enqueue(encode_frame(OP_TEXT, text.encode("utf-8")), droppable)

    def send_binary(self, data, droppable=False):
        return self._enqueue(encode_frame(OP_BINARY, data), droppable)

    def close(self, code=CLOSE_NORMAL, reason=""):
        with self._lock:
            if self._pending_close is None and self._state == _OPEN:
                self._pending_close = (code, reason)
        self._wake()

    # -- I/O loop (one thread) ---------------------------------------------------
    def _start_close(self, code, reason, now):
        """Queue our close frame (once) and enter CLOSING."""
        with self._lock:
            if self._close_sent:
                return
            self._close_sent = True
            self._state = _CLOSING
            frame = encode_frame(OP_CLOSE, close_payload(code, reason))
            self._out.append(frame)
            self._out_bytes += len(frame)
        if self.close_code is None:
            self.close_code, self.close_reason = code, reason
        self._closing_since = now

    def _send_control(self, opcode, payload):
        frame = encode_frame(opcode, payload)
        with self._lock:
            self._out.append(frame)
            self._out_bytes += len(frame)

    def _write_some(self):
        """Write as much as the socket takes. Returns True if any bytes went out."""
        progress = False
        while True:
            with self._lock:
                if not self._out:
                    return progress
                head = self._out[0]
                offset = self._head_sent
            try:
                n = self.sock.send(memoryview(head)[offset:])
            except (BlockingIOError, InterruptedError, ssl.SSLWantWriteError, ssl.SSLWantReadError):
                return progress
            if n <= 0:
                return progress
            progress = True
            with self._lock:
                self._head_sent += n
                if self._head_sent >= len(head):
                    self._out.popleft()
                    self._out_bytes -= len(head)
                    self._head_sent = 0

    def _read_some(self):
        """Read what is available. Returns (bytes_read, eof, more_pending)."""
        total = 0
        while total < _READ_BUDGET:
            try:
                data = self.sock.recv(_READ_CHUNK)
            except (BlockingIOError, InterruptedError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return total, False, False
            if not data:
                return total, True, False
            total += len(data)
            self.parser.feed(data)
        pending = self.sock.pending() if isinstance(self.sock, ssl.SSLSocket) else 0
        return total, False, True if pending or total >= _READ_BUDGET else False

    def _finish(self, code=None, reason=""):
        if self.close_code is None:
            self.close_code, self.close_reason = (code if code is not None else CLOSE_ABNORMAL), reason
        self._state = _CLOSED
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def run(self, on_message, on_tick=None):
        """Serve until closed. on_message(opcode, payload) gets whole text/binary messages;
        on_tick(now) runs about every `tick` seconds. Both run in this thread.
        Returns (close_code, close_reason)."""
        sel = selectors.DefaultSelector()
        try:
            self.sock.setblocking(False)
            sel.register(self.sock, selectors.EVENT_READ)
            sel.register(self._wake_r, selectors.EVENT_READ)
            want_write = False
            now = self.clock()
            last_rx = last_ping = last_tick = last_tx = now
            more = self._has_initial
            while True:
                now = self.clock()
                # requests from other threads
                with self._lock:
                    pending, self._pending_close = self._pending_close, None
                    has_out = bool(self._out)
                if pending is not None and not self._close_sent:
                    self._start_close(pending[0], pending[1], now)
                    has_out = True

                if has_out != want_write:
                    sel.modify(self.sock, selectors.EVENT_READ | (selectors.EVENT_WRITE if has_out else 0))
                    want_write = has_out
                if not has_out:
                    last_tx = now

                timeout = 0 if more else self.tick
                events = sel.select(timeout)
                now = self.clock()
                readable = more
                writable = False
                for key, mask in events:
                    if key.fileobj == self._wake_r:
                        try:
                            while os.read(self._wake_r, 4096):
                                pass
                        except (BlockingIOError, OSError):
                            pass
                    else:
                        readable = readable or bool(mask & selectors.EVENT_READ)
                        writable = writable or bool(mask & selectors.EVENT_WRITE)

                eof = False
                more = False
                try:
                    if readable:
                        n, eof, more = self._read_some()
                        if n:
                            last_rx = now
                    if self._handle_input(on_message, now):
                        self._finish()
                        return self.close_code, self.close_reason
                    if writable or want_write:
                        if self._write_some():
                            last_tx = now
                except ProtocolError as e:
                    self._start_close(e.code, e.reason, now)
                    self.parser = FrameParser(max_message=0)  # ignore anything further
                    more = False
                    continue
                except (ConnectionError, OSError) as e:
                    self._finish(CLOSE_ABNORMAL, type(e).__name__)
                    return self.close_code, self.close_reason

                if eof:
                    self._finish(CLOSE_ABNORMAL if not self._close_received else self.close_code,
                                 "peer closed")
                    return self.close_code, self.close_reason

                with self._lock:
                    drained = not self._out
                if self._state == _CLOSING:
                    if drained and self._close_received:
                        self._finish()
                        return self.close_code, self.close_reason
                    if now - self._closing_since > self.close_timeout:
                        self._finish()
                        return self.close_code, self.close_reason
                    continue

                # liveness
                if now - last_rx > self.dead_timeout:
                    self._finish(CLOSE_ABNORMAL, "dead peer")
                    return self.close_code, self.close_reason
                if not drained and now - last_tx > self.write_timeout:
                    self._finish(CLOSE_ABNORMAL, "write stalled")
                    return self.close_code, self.close_reason
                if now - last_ping >= self.ping_interval:
                    last_ping = now
                    self.pings_sent += 1
                    self._send_control(OP_PING, struct.pack("!Q", self.pings_sent))
                if on_tick is not None and now - last_tick >= self.tick:
                    last_tick = now
                    try:
                        on_tick(now)
                    except Exception:
                        self._start_close(CLOSE_INTERNAL, "internal error", now)
        finally:
            try:
                sel.close()
            except Exception:
                pass
            if self._state != _CLOSED:
                self._finish(CLOSE_ABNORMAL, "loop ended")

    def _handle_input(self, on_message, now):
        """Process parsed messages. Returns True when the connection should end now."""
        while True:
            msg = self.parser.next_message()
            if msg is None:
                return False
            opcode, payload = msg
            if opcode == OP_PING:
                if not self._close_sent:
                    self._send_control(OP_PONG, payload)
            elif opcode == OP_PONG:
                self.pongs_received += 1
            elif opcode == OP_CLOSE:
                self._close_received = True
                try:
                    code, reason = parse_close_payload(payload)
                except ProtocolError as e:
                    self._start_close(e.code, e.reason, now)
                    return False
                if not self._close_sent:
                    self.close_code, self.close_reason = code, reason
                    reply = CLOSE_NORMAL if code == CLOSE_NO_STATUS else code
                    self._start_close(reply, "", now)
                    self.close_code, self.close_reason = code, reason
                return False
            elif self._state == _OPEN:
                try:
                    on_message(opcode, payload)
                except Exception:
                    self._start_close(CLOSE_INTERNAL, "internal error", now)
                    return False
