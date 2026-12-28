import Foundation
import Network
import CryptoKit
import AgentConsoleKit

// MB6 (decision 14.32): the Mac app reads the Mac's own bridge through its local Unix socket.
// URLSession can't connect to a Unix socket, so this file carries HTTP/1.1 and the WebSocket
// stream over `NWConnection(to: .unix(path:), using: .tcp)`.
//
// Rules the bridge enforces, kept here on purpose:
// - `Host: localhost`, no port (the socket listener's only allowed Host);
// - never `Origin` or any `Sec-Fetch-*` header (403 on every path but /health);
// - one request per connection (`Connection: close`).
// The app reaches the socket folder through one sandbox exception:
// `com.apple.security.temporary-exception.files.home-relative-path.read-write` = `/.agent-console/bridge/`.

nonisolated enum UnixSocketError: Error, Equatable, CustomStringConvertible {
    case connect(String)
    case closed
    case timedOut
    case tooLarge
    case badResponse(String)
    case handshake(String)
    case badHeader(String)

    var description: String {
        switch self {
        case .connect(let why): "local socket: cannot connect: \(why)"
        case .closed: "local socket: connection closed"
        case .timedOut: "local socket: timed out"
        case .tooLarge: "local socket: answer too large"
        case .badResponse(let why): "local socket: bad answer: \(why)"
        case .handshake(let why): "local socket: WebSocket handshake failed: \(why)"
        case .badHeader(let name): "local socket: header \(name) not allowed"
        }
    }
}

// MARK: - One byte stream over a Unix socket

/// One `NWConnection` to a Unix socket, with buffered async reads.
actor UnixStream {
    private let connection: NWConnection
    private let queue = DispatchQueue(label: "agentconsole.unixstream")
    private var buffer = Data()
    private var atEOF = false
    private var cancelled = false

    init(path: String) {
        connection = NWConnection(to: .unix(path: path), using: .tcp)
    }

    /// Waits for the connection to be ready. A socket that is missing or refuses fails at once
    /// (Network's `.waiting` state is treated as a failure, not retried).
    func open() async throws {
        let conn = connection
        let q = queue
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            let once = ResumeOnce(cont)
            conn.stateUpdateHandler = { state in
                switch state {
                case .ready: once.resume(with: .success(()))
                case .failed(let e), .waiting(let e): once.resume(with: .failure(UnixSocketError.connect("\(e)")))
                case .cancelled: once.resume(with: .failure(UnixSocketError.closed))
                default: break
                }
            }
            conn.start(queue: q)
        }
    }

    func send(_ data: Data) async throws {
        let conn = connection
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            conn.send(content: data, completion: .contentProcessed { error in
                if let error { cont.resume(throwing: UnixSocketError.connect("send: \(error)")) }
                else { cont.resume() }
            })
        }
    }

    /// Reads more bytes into the buffer. Returns false at end of stream.
    private func fill() async throws -> Bool {
        if atEOF { return false }
        if cancelled { throw UnixSocketError.closed }
        let conn = connection
        let (data, done): (Data?, Bool) = try await withCheckedThrowingContinuation { cont in
            conn.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, isComplete, error in
                if let error, (data?.isEmpty ?? true) {
                    cont.resume(throwing: UnixSocketError.connect("receive: \(error)"))
                } else {
                    cont.resume(returning: (data, isComplete))
                }
            }
        }
        if let data, !data.isEmpty { buffer.append(data) }
        if done { atEOF = true }
        return !(data?.isEmpty ?? true) || !done
    }

    /// Bytes up to and including `delimiter`. Throws `tooLarge` past `limit`, `closed` at EOF.
    func read(through delimiter: Data, limit: Int) async throws -> Data {
        while true {
            if let r = buffer.range(of: delimiter) {
                let out = buffer.subdata(in: buffer.startIndex..<r.upperBound)
                buffer.removeSubrange(buffer.startIndex..<r.upperBound)
                return out
            }
            if buffer.count > limit { throw UnixSocketError.tooLarge }
            if try await !fill() { throw UnixSocketError.closed }
        }
    }

    /// Exactly `count` bytes. Throws `closed` if the stream ends first.
    func read(exactly count: Int) async throws -> Data {
        while buffer.count < count {
            if try await !fill() { throw UnixSocketError.closed }
        }
        let out = buffer.prefix(count)
        buffer.removeFirst(count)
        return Data(out)
    }

    /// Everything until the peer closes. Throws `tooLarge` past `limit`.
    func readToEnd(limit: Int) async throws -> Data {
        while try await fill() {
            if buffer.count > limit { throw UnixSocketError.tooLarge }
        }
        if buffer.count > limit { throw UnixSocketError.tooLarge }
        let out = buffer
        buffer.removeAll()
        return out
    }

    func cancel() {
        cancelled = true
        connection.cancel()
    }
}

/// Resumes a continuation once, whatever calls it later (Network can report several states).
private nonisolated final class ResumeOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var cont: CheckedContinuation<Void, Error>?
    init(_ cont: CheckedContinuation<Void, Error>) { self.cont = cont }
    func resume(with result: Result<Void, Error>) {
        lock.lock()
        let c = cont
        cont = nil
        lock.unlock()
        c?.resume(with: result)
    }
}

/// Runs `work`; if it takes longer than `seconds`, calls `onTimeout` (which must make `work`
/// return, e.g. by cancelling its connection) and throws `timedOut`.
nonisolated func withUnixTimeout<T: Sendable>(_ seconds: TimeInterval,
                                              onTimeout: @escaping @Sendable () async -> Void,
                                              _ work: @escaping @Sendable () async throws -> T) async throws -> T {
    try await withThrowingTaskGroup(of: T?.self) { group in
        group.addTask { try await work() }
        group.addTask {
            try await Task.sleep(nanoseconds: UInt64(max(0.01, seconds) * 1_000_000_000))
            return nil
        }
        defer { group.cancelAll() }
        while let next = try await group.next() {
            if let value = next { return value }
            await onTimeout()
            throw UnixSocketError.timedOut
        }
        throw UnixSocketError.closed
    }
}

// MARK: - HTTP/1.1

/// `HTTPTransport` (AgentConsoleKit) over the bridge's local socket: one request per connection.
nonisolated struct UnixSocketHTTPTransport: HTTPTransport {
    let path: String
    var maxResponseBytes = 32 << 20
    static let maxHeaderBytes = 64 << 10

    init(path: String) { self.path = path }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let bytes = try Self.serialize(request)
        let timeout = request.timeoutInterval > 0 ? request.timeoutInterval : 15
        let stream = UnixStream(path: path)
        let limit = maxResponseBytes
        do {
            let (head, body) = try await withUnixTimeout(timeout, onTimeout: { await stream.cancel() }) {
                try await stream.open()
                try await stream.send(bytes)
                let head = try await stream.read(through: Data("\r\n\r\n".utf8), limit: Self.maxHeaderBytes)
                let parsed = try Self.parseHead(head)
                let body: Data
                if let n = parsed.contentLength {
                    guard n <= limit else { throw UnixSocketError.tooLarge }
                    body = try await stream.read(exactly: n)
                } else if parsed.chunked {
                    throw UnixSocketError.badResponse("chunked transfer encoding is not supported")
                } else {
                    body = try await stream.readToEnd(limit: limit)
                }
                return (parsed, body)
            }
            await stream.cancel()
            guard let url = request.url,
                  let response = HTTPURLResponse(url: url, statusCode: head.status, httpVersion: head.version,
                                                 headerFields: head.headers)
            else { throw UnixSocketError.badResponse("no URL") }
            return (body, response)
        } catch {
            await stream.cancel()
            throw error
        }
    }

    // MARK: Building and parsing (static, so tests can check the exact bytes)

    /// Headers never sent, whatever the request carries.
    static func isForbidden(_ name: String) -> Bool {
        let n = name.lowercased()
        return n == "origin" || n.hasPrefix("sec-fetch-") || n == "host" || n == "content-length"
            || n == "connection" || n == "upgrade" || n == "transfer-encoding"
    }

    /// `METHOD target HTTP/1.1`, the request's own headers minus the forbidden ones, then
    /// `Host: localhost`, `Content-Length` (when there is a body or it is not a GET) and `Connection: close`.
    static func serialize(_ request: URLRequest) throws -> Data {
        guard let url = request.url, let comps = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            throw UnixSocketError.badResponse("request has no URL")
        }
        let method = request.httpMethod ?? "GET"
        var target = comps.percentEncodedPath.isEmpty ? "/" : comps.percentEncodedPath
        if let q = comps.percentEncodedQuery, !q.isEmpty { target += "?" + q }
        var lines = ["\(method) \(target) HTTP/1.1", "Host: localhost"]
        for (name, value) in (request.allHTTPHeaderFields ?? [:]).sorted(by: { $0.key < $1.key }) {
            if isForbidden(name) { continue }
            guard Self.isToken(name), !value.contains("\r"), !value.contains("\n") else {
                throw UnixSocketError.badHeader(name)
            }
            lines.append("\(name): \(value)")
        }
        let body = request.httpBody ?? Data()
        if !body.isEmpty || method != "GET" { lines.append("Content-Length: \(body.count)") }
        lines.append("Connection: close")
        var out = Data((lines.joined(separator: "\r\n") + "\r\n\r\n").utf8)
        out.append(body)
        return out
    }

    struct Head: Sendable, Equatable {
        var status: Int
        var version: String
        var headers: [String: String]
        var contentLength: Int? {
            headers.first { $0.key.lowercased() == "content-length" }.flatMap { Int($0.value.trimmingCharacters(in: .whitespaces)) }
        }
        var chunked: Bool {
            headers.first { $0.key.lowercased() == "transfer-encoding" }?.value.lowercased().contains("chunked") ?? false
        }
    }

    /// Parses `HTTP/1.x NNN reason` and the header lines (the block ends with an empty line).
    static func parseHead(_ data: Data) throws -> Head {
        guard let text = String(data: data, encoding: .isoLatin1) else { throw UnixSocketError.badResponse("head") }
        var lines = text.components(separatedBy: "\r\n")
        while lines.last == "" { lines.removeLast() }
        guard let first = lines.first else { throw UnixSocketError.badResponse("empty") }
        let parts = first.split(separator: " ", maxSplits: 2, omittingEmptySubsequences: true)
        guard parts.count >= 2, parts[0].hasPrefix("HTTP/1."), let status = Int(parts[1]),
              (100...599).contains(status)
        else { throw UnixSocketError.badResponse("status line") }
        var headers: [String: String] = [:]
        for line in lines.dropFirst() {
            guard let colon = line.firstIndex(of: ":") else { throw UnixSocketError.badResponse("header line") }
            let name = String(line[..<colon]).trimmingCharacters(in: .whitespaces)
            let value = String(line[line.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
            if let old = headers[name] { headers[name] = old + ", " + value } else { headers[name] = value }
        }
        return Head(status: status, version: String(parts[0]), headers: headers)
    }

    private static let tokenChars = CharacterSet(charactersIn: "!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
    static func isToken(_ s: String) -> Bool {
        !s.isEmpty && s.unicodeScalars.allSatisfy { tokenChars.contains($0) }
    }
}

// MARK: - WebSocket (RFC 6455, client side)

/// `WebSocketTransport` (AgentConsoleKit) over the bridge's local socket.
nonisolated struct UnixSocketWebSocketTransport: WebSocketTransport {
    let path: String
    var handshakeTimeout: TimeInterval = 15
    var maxMessageBytes = 8 << 20

    init(path: String) { self.path = path }

    static let magic = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    static func acceptValue(for key: String) -> String {
        Data(Insecure.SHA1.hash(data: Data((key + magic).utf8))).base64EncodedString()
    }

    /// The upgrade request: only these headers, nothing taken from `request` but its path and query.
    static func handshake(target: String, key: String) -> Data {
        Data(("GET \(target) HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
              + "Sec-WebSocket-Key: \(key)\r\nSec-WebSocket-Version: 13\r\n\r\n").utf8)
    }

    func connect(_ request: URLRequest) async throws -> any WebSocketConnection {
        guard let url = request.url, let comps = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            throw UnixSocketError.handshake("request has no URL")
        }
        var target = comps.percentEncodedPath.isEmpty ? "/" : comps.percentEncodedPath
        if let q = comps.percentEncodedQuery, !q.isEmpty { target += "?" + q }
        var nonce = [UInt8](repeating: 0, count: 16)
        for i in nonce.indices { nonce[i] = UInt8.random(in: 0...255) }
        let key = Data(nonce).base64EncodedString()
        let request = Self.handshake(target: target, key: key)
        let stream = UnixStream(path: path)
        do {
            try await withUnixTimeout(handshakeTimeout, onTimeout: { await stream.cancel() }) {
                try await stream.open()
                try await stream.send(request)
                let head = try UnixSocketHTTPTransport.parseHead(
                    try await stream.read(through: Data("\r\n\r\n".utf8), limit: UnixSocketHTTPTransport.maxHeaderBytes))
                guard head.status == 101 else { throw UnixSocketError.handshake("HTTP \(head.status)") }
                let accept = head.headers.first { $0.key.lowercased() == "sec-websocket-accept" }?.value
                guard accept == Self.acceptValue(for: key) else { throw UnixSocketError.handshake("bad Sec-WebSocket-Accept") }
            }
        } catch {
            await stream.cancel()
            throw error
        }
        return UnixWebSocketConnection(stream: stream, maxMessageBytes: maxMessageBytes)
    }
}

/// One open WebSocket over a `UnixStream`. Client frames are masked; text frames in and out.
actor UnixWebSocketConnection: WebSocketConnection {
    private let stream: UnixStream
    private let maxMessageBytes: Int
    private var closed = false

    init(stream: UnixStream, maxMessageBytes: Int) {
        self.stream = stream
        self.maxMessageBytes = maxMessageBytes
    }

    func send(text: String) async throws {
        guard !closed else { throw UnixSocketError.closed }
        try await stream.send(Self.frame(opcode: 0x1, payload: Data(text.utf8)))
    }

    func receive() async throws -> String {
        var message = Data()
        var inMessage = false
        while true {
            if closed { throw WebSocketClosure(code: 1006) }
            let frame: (fin: Bool, opcode: UInt8, payload: Data)
            do {
                frame = try await readFrame()
            } catch UnixSocketError.closed {
                await shut()
                throw WebSocketClosure(code: 1006, reason: "connection closed without a close frame")
            }
            switch frame.opcode {
            case 0x1, 0x2, 0x0:
                if frame.opcode != 0x0 { message = Data(); inMessage = true }
                guard inMessage else { await fail(1002); throw WebSocketClosure(code: 1002, reason: "unexpected continuation") }
                message.append(frame.payload)
                if message.count > maxMessageBytes {
                    await fail(1009)
                    throw WebSocketClosure(code: 1009, reason: "message too big")
                }
                if frame.fin { return String(decoding: message, as: UTF8.self) }
            case 0x8:
                let (code, reason) = Self.parseClose(frame.payload)
                try? await stream.send(Self.frame(opcode: 0x8, payload: Self.closePayload(code == 1005 ? 1000 : code)))
                await shut()
                throw WebSocketClosure(code: code, reason: reason)
            case 0x9:
                try? await stream.send(Self.frame(opcode: 0xA, payload: frame.payload))
            case 0xA:
                continue
            default:
                await fail(1002)
                throw WebSocketClosure(code: 1002, reason: "unknown opcode \(frame.opcode)")
            }
        }
    }

    func close(code: Int) async {
        guard !closed else { return }
        try? await stream.send(Self.frame(opcode: 0x8, payload: Self.closePayload(code)))
        await shut()
    }

    private func fail(_ code: Int) async {
        try? await stream.send(Self.frame(opcode: 0x8, payload: Self.closePayload(code)))
        await shut()
    }

    private func shut() async {
        closed = true
        await stream.cancel()
    }

    private func readFrame() async throws -> (fin: Bool, opcode: UInt8, payload: Data) {
        let h = try await stream.read(exactly: 2)
        let b0 = h[h.startIndex], b1 = h[h.startIndex + 1]
        var length = UInt64(b1 & 0x7F)
        if length == 126 {
            length = try await stream.read(exactly: 2).reduce(0) { $0 << 8 | UInt64($1) }
        } else if length == 127 {
            length = try await stream.read(exactly: 8).reduce(0) { $0 << 8 | UInt64($1) }
        }
        guard length <= UInt64(maxMessageBytes) else {
            await fail(1009)
            throw WebSocketClosure(code: 1009, reason: "frame too big")
        }
        var mask: Data? = nil
        if b1 & 0x80 != 0 { mask = try await stream.read(exactly: 4) }   // servers shouldn't, but cope
        var payload = try await stream.read(exactly: Int(length))
        if let mask { payload = Self.applyMask(payload, mask) }
        return (b0 & 0x80 != 0, b0 & 0x0F, payload)
    }

    // MARK: Frames (static, so tests can check them)

    static func frame(opcode: UInt8, payload: Data, mask: [UInt8]? = nil) -> Data {
        var out = Data([0x80 | opcode])
        let n = payload.count
        if n < 126 {
            out.append(0x80 | UInt8(n))
        } else if n <= 0xFFFF {
            out.append(0x80 | 126)
            out.append(contentsOf: [UInt8(n >> 8 & 0xFF), UInt8(n & 0xFF)])
        } else {
            out.append(0x80 | 127)
            for shift in stride(from: 56, through: 0, by: -8) { out.append(UInt8(UInt64(n) >> UInt64(shift) & 0xFF)) }
        }
        let key = mask ?? (0..<4).map { _ in UInt8.random(in: 0...255) }
        out.append(contentsOf: key)
        out.append(applyMask(payload, Data(key)))
        return out
    }

    static func applyMask(_ payload: Data, _ mask: Data) -> Data {
        let m = [UInt8](mask)
        var bytes = [UInt8](payload)
        for i in bytes.indices { bytes[i] ^= m[i % 4] }
        return Data(bytes)
    }

    static func closePayload(_ code: Int) -> Data {
        Data([UInt8(code >> 8 & 0xFF), UInt8(code & 0xFF)])
    }

    /// (code, reason) from a close frame's payload; 1005 when it has no code.
    static func parseClose(_ payload: Data) -> (Int, String?) {
        let b = [UInt8](payload)
        guard b.count >= 2 else { return (1005, nil) }
        let code = Int(b[0]) << 8 | Int(b[1])
        let reason = b.count > 2 ? String(decoding: b[2...], as: UTF8.self) : nil
        return (code, reason)
    }
}

// MARK: - Choosing a transport for a server

nonisolated enum BridgeTransports {
    /// The read/write client for one server: the local socket when it has a socket path, else URLSession.
    static func client(for server: ServerConfig, socketPath: String?) -> BridgeClient {
        if let socketPath {
            return BridgeClient(endpoint: server.endpoint, transport: UnixSocketHTTPTransport(path: socketPath))
        }
        return BridgeClient(endpoint: server.endpoint)
    }

    /// The stream for one server, likewise.
    static func stream(for endpoint: BridgeEndpoint, socketPath: String?) -> StreamClient {
        if let socketPath {
            return StreamClient(endpoint: endpoint, transport: UnixSocketWebSocketTransport(path: socketPath))
        }
        return StreamClient(endpoint: endpoint)
    }
}
