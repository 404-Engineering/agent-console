import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// Why the stream is not running, as a typed error (API.md section 4).
public enum StreamError: Error, Sendable, Equatable {
    /// Close 1013 / `error too_many_sockets`: this device already has 4 stream sockets. The client
    /// does not retry quickly: it waits the longest backoff step (30 s), and a caller should close
    /// another stream first.
    case tooManySockets
    /// Close 1008: the device was removed or the socket was too slow. Retried at the longest step.
    case policy(reason: String?)
    /// Any other close code from the server.
    case closed(code: Int)
    /// The connection could not be opened, or broke. The text is the underlying error.
    case transport(String)
}

/// What `StreamClient.events` yields.
public enum StreamEvent: Sendable, Equatable {
    /// A connection attempt is starting.
    case connecting
    /// The socket is open. Open terminals were re-opened and a snapshot will follow.
    case connected
    /// A server message. Snapshots and changes always have `server_id` filled in on every session.
    case message(StreamMessage)
    /// The socket is gone. `retryIn` is the wait before the next attempt (nil after `stop()`).
    case disconnected(StreamError, retryIn: TimeInterval?)
}

/// Backoff: 1 s, doubling to 30 s. Reset by a message from the server.
public struct StreamBackoff: Sendable, Equatable {
    public static let initial: TimeInterval = 1
    public static let maximum: TimeInterval = 30
    public private(set) var next: TimeInterval = StreamBackoff.initial
    public init() {}
    /// The wait for this failure; the one after is double (capped).
    public mutating func advance() -> TimeInterval {
        let d = next
        next = min(next * 2, StreamBackoff.maximum)
        return d
    }
    /// A failure that must not be retried tightly: wait the longest step.
    public mutating func advanceToMaximum() -> TimeInterval {
        next = StreamBackoff.maximum
        return StreamBackoff.maximum
    }
    public mutating func reset() { next = StreamBackoff.initial }
}

/// The live stream from one bridge: `GET /v1/stream` over a WebSocket.
///
/// ```
/// let stream = StreamClient(endpoint: ..., transport: URLSessionWebSocketTransport())
/// await stream.start()
/// for await event in stream.events { ... }
/// ```
/// It reconnects by itself (1 s doubling to 30 s, on the injected `sleep`), re-opens the terminals
/// that were open, and never sends `Origin` or `Sec-Fetch-*`. The stream is read-only: the client ops
/// are `open`, `close`, `ping` and `resnapshot`, nothing else.
public actor StreamClient {
    public let endpoint: BridgeEndpoint
    /// Server events, in order. Finishes after `stop()`.
    public nonisolated let events: AsyncStream<StreamEvent>

    private let continuation: AsyncStream<StreamEvent>.Continuation
    private let transport: any WebSocketTransport
    private let sleep: @Sendable (TimeInterval) async throws -> Void
    private var backoff = StreamBackoff()
    private var runTask: Task<Void, Never>?
    private var connection: (any WebSocketConnection)?
    private var stopped = false
    /// From the last snapshot: fills `server_id` on changes that lack both it and a `server` block.
    private var serverId: String?
    /// Terminals the caller wants open: re-sent on every reconnect. Order kept.
    private var open: [(id: String, cols: Int, rows: Int)] = []

    public init(endpoint: BridgeEndpoint,
                transport: any WebSocketTransport = URLSessionWebSocketTransport(),
                sleep: @escaping @Sendable (TimeInterval) async throws -> Void = { seconds in
                    try await Task.sleep(nanoseconds: UInt64(max(0, seconds) * 1_000_000_000))
                }) {
        self.endpoint = endpoint
        self.transport = transport
        self.sleep = sleep
        var cont: AsyncStream<StreamEvent>.Continuation!
        self.events = AsyncStream(bufferingPolicy: .unbounded) { cont = $0 }
        self.continuation = cont
    }

    // MARK: Control

    /// Starts connecting. Calling it twice does nothing.
    public func start() {
        guard runTask == nil, !stopped else { return }
        runTask = Task { await self.run() }
    }

    /// Closes the socket and ends `events`. A stopped client cannot be started again.
    public func stop() async {
        stopped = true
        runTask?.cancel()
        let c = connection
        connection = nil
        await c?.close(code: 1000)
        runTask = nil
        continuation.finish()
    }

    // MARK: Ops

    /// Watches a terminal (read-only view). cols 20...500 and rows 5...200 are the bridge's limits,
    /// and it clamps; the value is passed as given. Remembered, and re-sent after a reconnect.
    public func open(terminalId: String, cols: Int, rows: Int) async {
        if let i = open.firstIndex(where: { $0.id == terminalId }) {
            open[i] = (terminalId, cols, rows)
        } else {
            open.append((terminalId, cols, rows))
        }
        await send(.open(terminalId: terminalId, cols: cols, rows: rows))
    }

    public func close(terminalId: String) async {
        open.removeAll { $0.id == terminalId }
        await send(.close(terminalId: terminalId))
    }

    public func ping(id: String) async { await send(.ping(id: id)) }

    /// Asks for a fresh snapshot.
    public func resnapshot() async { await send(.resnapshot) }

    /// The terminals that will be re-opened after a reconnect.
    public var openTerminals: [String] { open.map(\.id) }

    /// The next wait the backoff would use (for tests and status lines).
    public var nextBackoff: TimeInterval { backoff.next }

    // MARK: Request

    /// `ws://` / `wss://` URL of `/v1/stream`, with `Host` when the endpoint names one.
    /// No `Origin`, no `Sec-Fetch-*`.
    nonisolated func makeRequest() -> URLRequest {
        var comps = URLComponents(url: endpoint.baseURL, resolvingAgainstBaseURL: false)!
        comps.scheme = (comps.scheme == "https" || comps.scheme == "wss") ? "wss" : "ws"
        let base = comps.path.hasSuffix("/") ? String(comps.path.dropLast()) : comps.path
        comps.path = base + "/v1/stream"
        var req = URLRequest(url: comps.url!)
        if let host = endpoint.hostName { req.setValue(host, forHTTPHeaderField: "Host") }
        return req
    }

    // MARK: Run loop

    private func send(_ op: StreamOp) async {
        guard let c = connection,
              let data = try? JSONEncoder().encode(op),
              let text = String(data: data, encoding: .utf8) else { return }
        try? await c.send(text: text)
    }

    private func run() async {
        while !Task.isCancelled && !stopped {
            continuation.yield(.connecting)
            let failure: StreamError
            let wait: TimeInterval
            do {
                let c = try await transport.connect(makeRequest())
                connection = c
                continuation.yield(.connected)
                for t in open {
                    await send(.open(terminalId: t.id, cols: t.cols, rows: t.rows))
                }
                failure = await pump(c)
            } catch let thrown {
                connection = nil
                if Task.isCancelled || stopped { break }
                failure = .transport(String(describing: thrown))
            }
            connection = nil
            if Task.isCancelled || stopped { break }
            switch failure {
            case .tooManySockets, .policy: wait = backoff.advanceToMaximum()
            default: wait = backoff.advance()
            }
            continuation.yield(.disconnected(failure, retryIn: wait))
            do { try await sleep(wait) } catch { break }
        }
        continuation.finish()
    }

    /// Reads until the socket ends; returns why.
    private func pump(_ c: any WebSocketConnection) async -> StreamError {
        while true {
            let text: String
            do {
                text = try await c.receive()
            } catch let closure as WebSocketClosure {
                switch closure.code {
                case 1013: return .tooManySockets
                case 1008: return .policy(reason: closure.reason)
                default: return .closed(code: closure.code)
                }
            } catch {
                return .transport(String(describing: error))
            }
            // A frame that is not JSON, has no `type`, or does not decode is skipped; the stream goes on.
            guard let message = Self.decode(text, defaultServerId: serverId) else { continue }
            if case .snapshot(let s) = message { serverId = s.server.id }
            backoff.reset()
            // An `error too_many_sockets` frame comes just before the 1013 close; pass it on as a
            // message, and let the close decide the typed error.
            continuation.yield(.message(message))
        }
    }

    // MARK: Decoding

    /// Decodes one text frame. A snapshot or changes message whose sessions lack `server_id` gets it
    /// from the message's `server.id` (SK1a report, item 2); a changes message without a `server`
    /// block needs the id from an earlier snapshot, which `StreamClient` remembers.
    nonisolated static func decode(_ text: String, defaultServerId: String? = nil) -> StreamMessage? {
        guard let data = text.data(using: .utf8) else { return nil }
        let decoder = JSONDecoder()
        if let msg = try? decoder.decode(StreamMessage.self, from: data) { return msg }
        // Fall back: fill server_id and retry.
        guard var obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              obj["type"] is String else { return nil }
        var server = obj["server"] as? [String: Any]
        let serverId = (server?["id"] as? String) ?? defaultServerId
        guard let serverId, var sessions = obj["sessions"] as? [[String: Any]] else { return nil }
        for i in sessions.indices where sessions[i]["server_id"] == nil { sessions[i]["server_id"] = serverId }
        obj["sessions"] = sessions
        if var workspaces = obj["workspaces"] as? [[String: Any]] {
            for i in workspaces.indices where workspaces[i]["server_id"] == nil { workspaces[i]["server_id"] = serverId }
            obj["workspaces"] = workspaces
        }
        // The shortened snapshot example has `server` without `name`: use the id.
        if server != nil, server?["name"] == nil { server?["name"] = serverId; obj["server"] = server }
        if server?["reachable"] == nil, server != nil { server?["reachable"] = true; obj["server"] = server }
        guard let fixed = try? JSONSerialization.data(withJSONObject: obj) else { return nil }
        return try? decoder.decode(StreamMessage.self, from: fixed)
    }
}
