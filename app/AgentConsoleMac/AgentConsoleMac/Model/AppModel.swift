import Foundation
import Observation
import AgentConsoleKit

/// Whether a configured bridge is reachable.
nonisolated enum LinkState: Equatable {
    case up, down, notConfigured

    var label: String {
        switch self {
        case .up: "up"
        case .down: "down"
        case .notConfigured: "not configured"
        }
    }
}

struct ServerLink: Equatable, Identifiable {
    var name: String
    var state: LinkState
    var id: String { name }
}

/// One session of the merged list, with its LED (already dimmed when the server or the bridge says stale).
nonisolated struct SessionRow: Identifiable, Equatable, Sendable {
    var key: SessionKey
    var session: Session
    var serverStale: Bool
    var indicator: Indicator
    /// The workspace label of the session's graph node. A plain shell pane has no agent or session name,
    /// so this is what names it (instead of the terminal id).
    var workspaceLabel: String?
    var id: String { "\(key.server)/\(key.terminalId)" }

    var displayName: String {
        let name = [session.name, session.terminalTitle, workspaceLabel].compactMap { $0 }.first { !$0.isEmpty }
        return name ?? key.terminalId
    }

    /// Returns the rows with `workspaceLabel` filled from the graph's session nodes (matched by server and terminal id).
    static func applyingWorkspaceLabels(_ rows: [SessionRow], graph: GraphResponse?) -> [SessionRow] {
        guard let graph else { return rows }
        var labels: [String: String] = [:]
        for n in graph.nodes where n.kind == .session {
            guard let t = n.terminalId, let w = n.workspaceLabel, !w.isEmpty else { continue }
            labels["\((n.serverId ?? "").lowercased())/\(t)"] = w
        }
        return rows.map { r in
            var r = r
            r.workspaceLabel = labels["\(r.key.server.lowercased())/\(r.key.terminalId)"]
            return r
        }
    }
    var isStale: Bool { serverStale || session.stale }
}

enum AttentionCause: Int, CaseIterable, Comparable {
    case needsYou, stalled, failed, jobProblem, duplicate

    static func < (a: Self, b: Self) -> Bool { a.rawValue < b.rawValue }

    var title: String {
        switch self {
        case .needsYou: "Needs you"
        case .stalled: "Stalled, no output"
        case .failed: "Failed"
        case .jobProblem: "Job missed / late"
        case .duplicate: "Duplicate run"
        }
    }
    var icon: String {
        switch self {
        case .needsYou: "hand.raised.fill"
        case .stalled: "pause.circle"
        case .failed: "xmark.octagon"
        case .jobProblem: "clock.badge.exclamationmark"
        case .duplicate: "square.on.square"
        }
    }
}

struct AttentionItem: Identifiable, Equatable {
    var id: String
    var cause: AttentionCause
    var title: String
    var detail: String
    var indicator: Indicator
    var statusText: String
}

struct JobCounts: Equatable {
    var total = 0
    var fired = 0
    var missed = 0
}

/// The app's data store. Holds the server list, merges both servers through the Kit's `ServerStore`,
/// and exposes what the screens draw. Live polling and the stream stay off unless a server is configured.
@Observable
final class AppModel {
    // MARK: Published state
    var config: AppConfig
    var configError: String?
    var rows: [SessionRow] = []
    var links: [ServerLink] = []
    var jobs: [Job] = []
    var usage: Usage?
    /// The coordinator's replies from its outbox. The bridge has no route for it yet, so live data leaves this empty.
    var coordinatorOutbox: [CoordinatorMessage] = []
    /// The last 24 hours of readings and floor events (`GET /v1/usage/history`), for the Usage graph.
    var usageHistory: UsageHistory?
    var waiting: [WaitingRow] = []
    var serverDetails: [ServerDetail] = []
    var isPreview = false
    /// The session the Session screen shows (a `SessionRow.id`). Nil means the first waiting one, else the first.
    var selectedSessionID: String?
    /// The screen the shell shows (the Map's "Open session" switches it).
    var screen: Screen = .overview
    /// The merged `/v1/graph` of all configured bridges; nil until one answers.
    var graph: GraphResponse?
    /// The chip selected on the Map (a board item id).
    var selectedChipID: String?
    /// Map controls.
    var showFinished = true
    var pulsesPaused = false

    // MARK: Plumbing
    @ObservationIgnored private(set) var store: ServerStore?
    @ObservationIgnored private let makeFeed: @Sendable (ServerConfig) -> any ServerFeed
    @ObservationIgnored let now: @Sendable () -> Date
    @ObservationIgnored private var clients: [String: BridgeClient] = [:]
    @ObservationIgnored private var tasks: [Task<Void, Never>] = []

    /// `makeFeed` nil means the real streams: the local socket for socket entries (MB6), else URLSession.
    init(config: AppConfig = .default, configError: String? = nil,
         makeFeed: (@Sendable (ServerConfig) -> any ServerFeed)? = nil,
         now: @escaping @Sendable () -> Date = { Date() }) {
        self.config = config
        self.configError = configError
        let sockets = config.socketPaths
        self.makeFeed = makeFeed ?? { BridgeTransports.stream(for: $0.endpoint, socketPath: sockets[$0.name]) }
        self.now = now
        self.links = Self.links(for: config, statuses: [])
    }

    /// Loads (or creates) the config file.
    convenience init(configURL: URL = AppConfig.defaultFileURL()) {
        let loaded = AppConfig.load(from: configURL)
        self.init(config: loaded.config, configError: loaded.error)
    }

    /// The reads the MB3a screens make on demand (kanban, journal, search, transcripts, audit).
    /// Previews and tests set `readsOverride` to canned answers.
    @ObservationIgnored var readsOverride: BridgeReads?
    var reads: BridgeReads { readsOverride ?? .live(clients) }

    // MARK: Control (MB3b)

    /// The writes and the audit export. Previews and tests set `writesOverride`.
    @ObservationIgnored var writesOverride: BridgeWrites?
    var writes: BridgeWrites { writesOverride ?? .live(clients) }
    /// Tests and previews replace Touch ID with a fake.
    @ObservationIgnored var authenticatorOverride: Authenticator?
    /// A preview that shows the controls live (with canned writes). Never set on live data.
    var previewWritable = false

    @ObservationIgnored private var _control: ControlFlow?
    /// The one control flow of the app: one confirmation open at a time, whichever screen asked.
    var control: ControlFlow {
        if let c = _control { return c }
        let c = ControlFlow(writes: { [unowned self] in self.writes },
                            authenticator: authenticatorOverride ?? DeviceOwnerAuthenticator(),
                            now: { [unowned self] in self.now() })
        c.onReadOnly = { [weak self] server in self?.markReadOnly(server) }
        _control = c
        return c
    }

    /// Whether this session's controls are live. Only when its bridge said `read_only: false`.
    func gate(for row: SessionRow) -> ControlGate {
        ControlGate.decide(readOnly: detail(named: row.key.server).readOnly, link: link(named: row.key.server).state,
                           stale: row.isStale, preview: isPreview, previewWritable: previewWritable)
    }

    /// The gate for a server (Waiting answers, which have no session row).
    func gate(server: String) -> ControlGate {
        ControlGate.decide(readOnly: detail(named: server).readOnly, link: link(named: server).state,
                           stale: false, preview: isPreview, previewWritable: previewWritable)
    }

    /// A write route answered 404: the bridge is read-only now, so turn its controls off at once.
    func markReadOnly(_ server: String) { setReadOnly(true, for: server) }

    private func setReadOnly(_ value: Bool, for server: String) {
        if let i = serverDetails.firstIndex(where: { $0.name == server }) {
            serverDetails[i].readOnly = value
        } else {
            var d = detail(named: server); d.readOnly = value; serverDetails.append(d)
        }
    }

    /// The last `read_only` the stream told us, per server. A value is applied when it changes, so the
    /// 5-second refresh doesn't undo a 404-driven `markReadOnly`.
    @ObservationIgnored private var streamReadOnly: [String: Bool] = [:]

    /// SK7b: the stream snapshot carries `read_only`, so the control gate knows as soon as the stream
    /// connects, without waiting for the 30-second `/v1/state` poll (which stays as the fallback for a
    /// bridge whose snapshot omits it).
    func applyStreamReadOnly(_ statuses: [ServerStatus]) {
        for s in statuses {
            guard let value = s.readOnly, streamReadOnly[s.config.name] != value else { continue }
            streamReadOnly[s.config.name] = value
            setReadOnly(value, for: s.config.name)
        }
    }

    var configuredServers: [ServerConfig] { config.servers.compactMap(\.kitConfig) }
    /// The local socket of a server reached that way (MB6), else nil.
    func socketPath(for server: String) -> String? { config.socketPaths[server] }
    var isLiveEnabled: Bool { !isPreview && !configuredServers.isEmpty }
    var allNotConfigured: Bool { config.servers.allSatisfy { !$0.isConfigured } }

    // MARK: Live data (off unless a server is configured)

    /// Starts the stream store and polling for the configured servers. Does nothing with none configured.
    func start() async {
        guard isLiveEnabled, store == nil else { return }
        // Tap each feed for `flow` messages and reconnects (the Kit's store keeps neither).
        let inner = makeFeed
        let owner = WeakModel(self)
        let tapped: @Sendable (ServerConfig) -> any ServerFeed = { config in
            FlowTappingFeed(inner(config)) { tap in
                Task { @MainActor in await owner.model?.handle(tap, server: config.name) }
            }
        }
        let store = ServerStore(servers: configuredServers, makeFeed: tapped, now: now)
        self.store = store
        await store.start()
        let sockets = config.socketPaths
        for entry in configuredServers {
            clients[entry.name] = BridgeTransports.client(for: entry, socketPath: sockets[entry.name])
        }
        tasks.append(Task { [weak self] in
            for await _ in store.updates {
                await self?.refresh()
            }
        })
        // Staleness depends on the clock, so refresh on a tick too.
        tasks.append(Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(for: .seconds(5))
            }
        })
        tasks.append(Task { [weak self] in
            while !Task.isCancelled {
                await self?.pollOnce()
                try? await Task.sleep(for: .seconds(30))
            }
        })
    }

    func stop() async {
        tasks.forEach { $0.cancel() }
        tasks = []
        await store?.stop()
        store = nil
        clients = [:]
    }

    /// Re-reads the merged sessions and server status from the store.
    func refresh() async {
        guard let store else { return }
        let stored = await store.sessions()
        let statuses = await store.statuses()
        rows = SessionRow.applyingWorkspaceLabels(stored.map {
            SessionRow(key: $0.key, session: $0.session, serverStale: $0.serverStale, indicator: $0.indicator)
        }, graph: graph)
        links = Self.links(for: config, statuses: statuses)
        applyStreamReadOnly(statuses)
    }

    // MARK: Flow events (FL1)

    /// The last hour of message-flow events, from the stream and the backfill. Drives the Map's pulses.
    var flowLog = FlowLog()
    /// Servers known to send flow events (their backfill answered). Other servers keep the old inference.
    var flowServers: Set<String> = []
    @ObservationIgnored private var flowBackfilled: Set<String> = []

    func handle(_ tap: FlowTappingFeed.Tap, server: String) async {
        switch tap {
        case .flow(let e):
            flowLog.add([e], now: now())
            flowServers.insert(server)
        case .connected:
            flowBackfilled.remove(server)
            await backfillFlow(server: server)
        case .disconnected:
            flowBackfilled.remove(server)
        }
    }

    /// `GET /v1/flow?since=` once per connection. A server with no such route (older bridge) answers an
    /// error and stays on the inference; it is asked again on the next poll or reconnect.
    func backfillFlow(server: String) async {
        guard !flowBackfilled.contains(server), let client = clients[server] else { return }
        guard let page = try? await client.flow(since: nil) else { return }
        flowBackfilled.insert(server)
        flowServers.insert(server)
        flowLog.add(page.events, now: now())
    }

    /// One poll of jobs and usage from each configured bridge. A failing bridge keeps its last data.
    func pollOnce() async {
        var allJobs: [Job] = []
        var gotJobs = false
        var newUsage: Usage?
        var newHistory: UsageHistory?
        var allWaiting: [WaitingRow] = []
        var gotWaiting = false
        var details: [ServerDetail] = []
        for (name, client) in clients.sorted(by: { $0.key < $1.key }) {
            if let r = try? await client.jobs() { allJobs += r.jobs; gotJobs = true }
            if newUsage == nil, let u = try? await client.usage() { newUsage = u }
            if newHistory == nil, let h = try? await client.usageHistory(hours: 24) { newHistory = h }
            if let w = try? await client.waiting() {
                allWaiting += w.items.map { WaitingRow(server: name, item: $0) }
                gotWaiting = true
            }
            let health = try? await client.health()
            let state = try? await client.state()
            details.append(ServerDetail(name: name, link: link(named: name).state, healthOK: health?.ok,
                                        version: health?.version ?? state?.bridge.version,
                                        // A failed /v1/state keeps what the stream (or a 404) already said.
                                        readOnly: state?.readOnly ?? serverDetails.first { $0.name == name }?.readOnly,
                                        lastContact: (health != nil || state != nil) ? now() : nil,
                                        peers: state?.peers ?? []))
        }
        if gotJobs { jobs = allJobs }
        if gotWaiting { waiting = allWaiting }
        if let newUsage { usage = newUsage }
        if let newHistory { usageHistory = newHistory }
        if !details.isEmpty { serverDetails = details }
        for name in clients.keys.sorted() { await backfillFlow(server: name) }   // the stream may have connected first
        flowLog.prune(now: now())
        await pollGraph()
    }

    /// One read of `/v1/graph` from each configured bridge, merged. A failing bridge keeps the last graph.
    func pollGraph() async {
        var graphs: [GraphResponse] = []
        for (_, client) in clients.sorted(by: { $0.key < $1.key }) {
            if let g = try? await client.graph(finished24h: showFinished) { graphs.append(g) }
        }
        if let merged = BoardBuilder.merge(graphs) {
            graph = merged
            rows = SessionRow.applyingWorkspaceLabels(rows, graph: merged)
        }
    }

    /// Details for one server, or an empty entry for one with no data yet (so the Servers view always lists it).
    func detail(named name: String) -> ServerDetail {
        var d = serverDetails.first { $0.name == name }
            ?? ServerDetail(name: name, link: link(named: name).state, healthOK: nil, version: nil,
                            readOnly: nil, lastContact: nil, peers: [])
        d.link = link(named: name).state
        return d
    }

    var waitingCount: Int { waiting.filter { $0.item.status == .open }.count }

    static func links(for config: AppConfig, statuses: [ServerStatus]) -> [ServerLink] {
        config.servers.map { entry in
            guard entry.isConfigured else { return ServerLink(name: entry.name, state: .notConfigured) }
            let up = statuses.first { $0.config.name == entry.name }.map { $0.connected && !$0.stale } ?? false
            return ServerLink(name: entry.name, state: up ? .up : .down)
        }
    }

    func link(named name: String) -> ServerLink {
        links.first { $0.name == name } ?? ServerLink(name: name, state: .notConfigured)
    }

    // MARK: Derived values for the Overview

    var sessionCount: Int { rows.count }
    var workingCount: Int { rows.filter { $0.session.state == .working }.count }
    var failedCount: Int { rows.filter { $0.session.state == .gone }.count }
    var needYouCount: Int { rows.filter { Self.needsYou($0.session) }.count }

    static func needsYou(_ s: Session) -> Bool {
        IndicatorRules.base(for: s.state, mayBeWaiting: s.mayBeWaiting).blinking
    }

    var jobCountsToday: JobCounts {
        let cal = Calendar.current
        var c = JobCounts()
        for fire in jobs.flatMap(\.fires) {
            guard cal.isDate(Date(timeIntervalSince1970: fire.expectedAt), inSameDayAs: now()) else { continue }
            c.total += 1
            switch fire.status {
            case .missed: c.missed += 1
            case .ok, .running, .failed, .late: c.fired += 1
            default: break
            }
        }
        return c
    }

    var paused: Bool { usage?.paused ?? false }

    /// A usage reading that is stale (state `stale`, or older than 30 minutes) is dimmed.
    var usageDimmed: Bool { usage.map { IndicatorRules.indicator(for: $0, now: now()).dimmed } ?? false }

    /// The first session that is waiting on a prompt card.
    var pendingPrompt: SessionRow? {
        rows.first { $0.session.promptCard != nil && Self.needsYou($0.session) }
    }

    var attention: [AttentionItem] {
        var items: [AttentionItem] = []
        for row in rows {
            let s = row.session
            let who = "\(row.displayName) · \(row.key.server)"
            func add(_ cause: AttentionCause, _ detail: String, _ text: String, _ ind: Indicator) {
                items.append(AttentionItem(id: "\(row.id)#\(cause.rawValue)", cause: cause, title: who,
                                           detail: detail, indicator: row.isStale ? ind.dimmedCopy() : ind,
                                           statusText: text))
            }
            switch s.state {
            case .blockedApproval:
                add(.needsYou, s.promptCard?.title ?? "permission prompt", "Needs you",
                    IndicatorRules.base(for: s.state))
            case .waiting:
                add(.needsYou, s.promptCard?.title ?? "question waiting", "Needs you",
                    IndicatorRules.base(for: s.state))
            case .idle where s.mayBeWaiting:
                add(.needsYou, "idle, may be waiting", "Needs you", IndicatorRules.base(for: s.state, mayBeWaiting: true))
            case .stalled:
                let mins = s.staleAgeS.map { " · \(Int($0 / 60)) min" } ?? ""
                add(.stalled, "no output" + mins, "Stalled", IndicatorRules.base(for: s.state))
            case .gone:
                add(.failed, "agent lost", "Failed", IndicatorRules.base(for: s.state))
            default: break
            }
            if s.duplicate { add(.duplicate, "running twice", "Dup", Indicator(role: .red)) }
        }
        for job in jobs {
            switch job.status {
            case .missed, .late, .failed:
                let text = job.status == .late ? "Late" : (job.status == .failed ? "Failed" : "Missed")
                items.append(AttentionItem(id: "job/\(job.id)", cause: .jobProblem, title: job.label,
                                           detail: job.statusDetail ?? job.schedule ?? "",
                                           indicator: IndicatorRules.indicator(for: job.status), statusText: text))
            default: break
            }
            if job.duplicateRuns > 0 {
                items.append(AttentionItem(id: "job/\(job.id)#dup", cause: .duplicate, title: job.label,
                                           detail: "ran \(job.duplicateRuns + 1) times",
                                           indicator: Indicator(role: .red), statusText: "Dup"))
            }
        }
        return items.sorted { ($0.cause, $0.id) < ($1.cause, $1.id) }
    }
}
