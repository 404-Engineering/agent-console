import Foundation

/// One bridge the app talks to. `name` is the key the store uses for the server (it must be unique
/// in a list); `hostName` is the name sent as `Host` (a `host_names` entry), nil to use the URL's host.
public struct ServerConfig: Sendable, Equatable, Hashable, Identifiable {
    public var name: String
    public var baseURL: URL
    public var hostName: String?
    public var id: String { name }
    public init(name: String, baseURL: URL, hostName: String? = nil) {
        self.name = name
        self.baseURL = baseURL
        self.hostName = hostName
    }
    public var endpoint: BridgeEndpoint { BridgeEndpoint(baseURL: baseURL, hostName: hostName) }
}

/// What the store needs from a per-server stream: events, and a way to start and stop it.
/// `StreamClient` conforms; tests use a fake.
public protocol ServerFeed: Sendable {
    var events: AsyncStream<StreamEvent> { get }
    func start() async
    func stop() async
}

extension StreamClient: ServerFeed {}

/// The key of a session in the merged store: the config's server name and the terminal id.
public struct SessionKey: Sendable, Hashable, Comparable {
    public var server: String
    public var terminalId: String
    public init(server: String, terminalId: String) {
        self.server = server
        self.terminalId = terminalId
    }
    public static func < (a: SessionKey, b: SessionKey) -> Bool {
        (a.server, a.terminalId) < (b.server, b.terminalId)
    }
}

/// How one server is doing, as the store sees it.
public struct ServerStatus: Sendable, Equatable {
    public var config: ServerConfig
    /// The socket is open now.
    public var connected: Bool
    /// When (injected clock) the last message of any kind arrived: snapshot, changes, heartbeat,
    /// frame, pong... nil if none yet. `connecting` / `connected` events do not count.
    public var lastMessageAt: Date?
    /// The latest `server` block from a snapshot or changes message.
    public var info: Server?
    /// Why the socket last went down; nil while connected.
    public var lastError: StreamError?
    /// Dim this server's sessions: not connected, never heard from, silent for longer than the
    /// limit, or the bridge itself says its herdr is unreachable.
    public var stale: Bool
    public var indicator: Indicator
    /// The bridge's read-only mode from the latest snapshot; nil until the first snapshot (or when an
    /// older bridge omits it). Kept after a disconnect: the mode only changes at a bridge restart.
    public var readOnly: Bool?
    public init(config: ServerConfig, connected: Bool, lastMessageAt: Date? = nil, info: Server? = nil,
                lastError: StreamError? = nil, stale: Bool, indicator: Indicator, readOnly: Bool? = nil) {
        self.readOnly = readOnly
        self.config = config
        self.connected = connected
        self.lastMessageAt = lastMessageAt
        self.info = info
        self.lastError = lastError
        self.stale = stale
        self.indicator = indicator
    }
}

/// One session in the merged view, with its LED.
public struct StoredSession: Sendable, Equatable {
    public var key: SessionKey
    public var session: Session
    /// The server's staleness (not the bridge's own `session.stale` flag; the indicator uses both).
    public var serverStale: Bool
    public var indicator: Indicator
    public init(key: SessionKey, session: Session, serverStale: Bool, indicator: Indicator) {
        self.key = key
        self.session = session
        self.serverStale = serverStale
        self.indicator = indicator
    }
}

/// Merges the live streams of several bridges into one list, keyed by `(server, terminal_id)`.
///
/// Staleness is per server. There is no timer: it is worked out from the injected clock whenever
/// you ask (`isStale`, `sessions()`, `status(of:)`), so a caller refreshes on a tick of its own and
/// on `updates`. A server is stale when its socket is down, when nothing at all has arrived from it
/// within `staleAfter` seconds (the client has no silence watchdog of its own: the bridge sends a
/// heartbeat after 15 s of quiet, so the default of 45 s is three missed beats), or when its last
/// snapshot said `reachable: false`. Sessions of a stale server stay in the list, dimmed, with their
/// last known state; the other servers are not touched. A fresh snapshot replaces that server's
/// sessions, so ones that vanished while it was down are dropped then.
public actor ServerStore {
    public nonisolated let servers: [ServerConfig]
    /// Yields a counter each time stored data changes. Does not fire when time merely passes.
    public nonisolated let updates: AsyncStream<Int>

    private let updatesContinuation: AsyncStream<Int>.Continuation
    private let makeFeed: @Sendable (ServerConfig) -> any ServerFeed
    private let now: @Sendable () -> Date
    private let staleAfter: TimeInterval

    private struct State {
        var connected = false
        var lastMessageAt: Date?
        var info: Server?
        var lastError: StreamError?
        var sessions: [String: Session] = [:]   // by terminal_id
        var serverId: String?
        var readOnly: Bool?
    }
    private var states: [String: State] = [:]
    private var feeds: [String: any ServerFeed] = [:]
    private var tasks: [String: Task<Void, Never>] = [:]
    private var revision = 0
    private var started = false

    /// - Parameters:
    ///   - makeFeed: builds the stream for a server; defaults to a real `StreamClient`.
    ///   - now: the clock; inject one in tests.
    ///   - staleAfter: silence limit in seconds (default `IndicatorRules.defaultServerStaleAfter`).
    public init(servers: [ServerConfig],
                makeFeed: @escaping @Sendable (ServerConfig) -> any ServerFeed = { StreamClient(endpoint: $0.endpoint) },
                now: @escaping @Sendable () -> Date = { Date() },
                staleAfter: TimeInterval = IndicatorRules.defaultServerStaleAfter) {
        // First entry wins if a name is repeated.
        var seen = Set<String>()
        self.servers = servers.filter { seen.insert($0.name).inserted }
        self.makeFeed = makeFeed
        self.now = now
        self.staleAfter = staleAfter
        var cont: AsyncStream<Int>.Continuation!
        self.updates = AsyncStream(bufferingPolicy: .bufferingNewest(1)) { cont = $0 }
        self.updatesContinuation = cont
        for s in self.servers { states[s.name] = State() }
    }

    // MARK: Control

    /// Starts every server's feed and reads its events. Calling it twice does nothing.
    public func start() async {
        guard !started else { return }
        started = true
        for config in servers {
            let feed = makeFeed(config)
            feeds[config.name] = feed
            let name = config.name
            let events = feed.events
            tasks[name] = Task { [weak self] in
                for await event in events {
                    guard let self else { return }
                    await self.apply(event, from: name)
                }
            }
            await feed.start()
        }
    }

    /// Stops every feed and ends `updates`.
    public func stop() async {
        for t in tasks.values { t.cancel() }
        tasks = [:]
        for f in feeds.values { await f.stop() }
        feeds = [:]
        started = false
        updatesContinuation.finish()
    }

    // MARK: Input

    /// Applies one event from the named server. `start()` calls this; tests may call it directly.
    /// Events for a name not in `servers` are ignored.
    public func apply(_ event: StreamEvent, from server: String) {
        guard var st = states[server] else { return }
        switch event {
        case .connecting:
            return
        case .connected:
            st.connected = true
            st.lastError = nil
        case .disconnected(let error, _):
            st.connected = false
            st.lastError = error
        case .message(let message):
            st.lastMessageAt = now()
            Self.merge(message, into: &st)
        }
        states[server] = st
        revision += 1
        updatesContinuation.yield(revision)
    }

    private static func merge(_ message: StreamMessage, into st: inout State) {
        switch message {
        case .snapshot(let s):
            st.info = s.server
            st.readOnly = s.readOnly
            st.serverId = s.server.id
            st.sessions = Dictionary(s.sessions.map { ($0.terminalId, $0) }, uniquingKeysWith: { _, b in b })
        case .changes(let c):
            if let server = c.server { st.info = server }
            for s in c.sessions { st.sessions[s.terminalId] = s }
            for id in c.removed { st.sessions[id] = nil }
        default:
            break   // heartbeat, frame, pong, ...: they only prove the link is alive
        }
    }

    // MARK: Output

    /// True when this server's data should be dimmed. Unknown names are stale.
    public func isStale(server: String) -> Bool {
        guard let st = states[server] else { return true }
        return Self.stale(st, now: now(), limit: staleAfter)
    }

    private static func stale(_ st: State, now: Date, limit: TimeInterval) -> Bool {
        if !st.connected { return true }
        if st.info?.reachable == false { return true }
        guard let last = st.lastMessageAt else { return true }
        return now.timeIntervalSince(last) > limit
    }

    /// Status of one server.
    public func status(of server: String) -> ServerStatus? {
        guard let config = servers.first(where: { $0.name == server }), let st = states[server] else { return nil }
        return makeStatus(config, st, now: now())
    }

    /// Status of every server, in the order of `servers`.
    public func statuses() -> [ServerStatus] {
        let t = now()
        return servers.compactMap { c in states[c.name].map { makeStatus(c, $0, now: t) } }
    }

    private func makeStatus(_ config: ServerConfig, _ st: State, now t: Date) -> ServerStatus {
        let stale = Self.stale(st, now: t, limit: staleAfter)
        let indicator: Indicator
        if !st.connected || st.info?.reachable == false {
            indicator = Indicator(role: .red, dimmed: true)
        } else if stale {
            indicator = Indicator(role: .green, dimmed: true)
        } else {
            indicator = Indicator(role: .green)
        }
        return ServerStatus(config: config, connected: st.connected, lastMessageAt: st.lastMessageAt,
                            info: st.info, lastError: st.lastError, stale: stale, indicator: indicator, readOnly: st.readOnly)
    }

    /// Every session of every server (stale ones too, dimmed), sorted by server order then terminal id.
    public func sessions() -> [StoredSession] {
        let t = now()
        var out: [StoredSession] = []
        for config in servers {
            guard let st = states[config.name] else { continue }
            let serverStale = Self.stale(st, now: t, limit: staleAfter)
            for id in st.sessions.keys.sorted() {
                out.append(stored(config.name, st.sessions[id]!, serverStale))
            }
        }
        return out
    }

    /// Sessions of one server.
    public func sessions(of server: String) -> [StoredSession] {
        sessions().filter { $0.key.server == server }
    }

    /// One session by key.
    public func session(_ key: SessionKey) -> StoredSession? {
        guard let st = states[key.server], let s = st.sessions[key.terminalId] else { return nil }
        return stored(key.server, s, Self.stale(st, now: now(), limit: staleAfter))
    }

    private func stored(_ server: String, _ s: Session, _ serverStale: Bool) -> StoredSession {
        StoredSession(key: SessionKey(server: server, terminalId: s.terminalId), session: s,
                      serverStale: serverStale,
                      indicator: IndicatorRules.indicator(state: s.state, mayBeWaiting: s.mayBeWaiting,
                                                          stale: s.stale || serverStale))
    }
}
