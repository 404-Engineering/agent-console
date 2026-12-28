import Foundation

// Field names follow bridge/API.md; snake_case keys are mapped with explicit CodingKeys.

public struct Health: Codable, Sendable, Equatable {
    public var ok: Bool
    public var serverId: String
    public var version: String
    enum CodingKeys: String, CodingKey { case ok, version; case serverId = "server_id" }
}

public struct WhoAmI: Codable, Sendable, Equatable {
    public var device: String
    public var node: String
    public var role: String
    public var serverId: String
    enum CodingKeys: String, CodingKey { case device, node, role; case serverId = "server_id" }
}

public struct BridgeInfo: Codable, Sendable, Equatable {
    public var version: String
    public var serverId: String
    enum CodingKeys: String, CodingKey { case version; case serverId = "server_id" }
}

public struct Server: Codable, Sendable, Equatable {
    public var id: String
    public var name: String
    public var bridgeUrl: String?
    public var bridgeHost: String?
    public var herdrVersion: String?
    public var protocolVersion: Int?
    public var capabilities: JSONValue?
    public var reachable: Bool
    public var lastSeen: Double?
    public var loadNote: String?
    public init(id: String, name: String, bridgeUrl: String?, bridgeHost: String?, herdrVersion: String?,
                protocolVersion: Int?, capabilities: JSONValue?, reachable: Bool, lastSeen: Double?,
                loadNote: String?) {
        self.id = id
        self.name = name
        self.bridgeUrl = bridgeUrl
        self.bridgeHost = bridgeHost
        self.herdrVersion = herdrVersion
        self.protocolVersion = protocolVersion
        self.capabilities = capabilities
        self.reachable = reachable
        self.lastSeen = lastSeen
        self.loadNote = loadNote
    }
    enum CodingKeys: String, CodingKey {
        case id, name, capabilities, reachable
        case bridgeUrl = "bridge_url", bridgeHost = "bridge_host", herdrVersion = "herdr_version"
        case protocolVersion = "protocol", lastSeen = "last_seen", loadNote = "load_note"
    }
}

public struct Workspace: Codable, Sendable, Equatable {
    public var serverId: String
    public var workspaceId: String
    public var label: String
    public var number: Int?
    public var herdrStatus: HerdrStatus?
    public var paneCount: Int?
    public var tabCount: Int?
    public var focused: Bool?
    public var departmentId: String?
    enum CodingKeys: String, CodingKey {
        case label, number, focused
        case serverId = "server_id", workspaceId = "workspace_id", herdrStatus = "herdr_status"
        case paneCount = "pane_count", tabCount = "tab_count", departmentId = "department_id"
    }
}

public struct PromptOption: Codable, Sendable, Equatable {
    public var key: String
    public var label: String
    public var selected: Bool
    public init(key: String, label: String, selected: Bool) {
        self.key = key
        self.label = label
        self.selected = selected
    }
}

public struct PromptCard: Codable, Sendable, Equatable {
    public var kind: PromptKind
    public var title: String
    public var text: String
    public var options: [PromptOption]
    public var promptHash: String
    public var secretSuspected: Bool
    public init(kind: PromptKind, title: String, text: String, options: [PromptOption], promptHash: String,
                secretSuspected: Bool) {
        self.kind = kind
        self.title = title
        self.text = text
        self.options = options
        self.promptHash = promptHash
        self.secretSuspected = secretSuspected
    }
    enum CodingKeys: String, CodingKey {
        case kind, title, text, options
        case promptHash = "prompt_hash", secretSuspected = "secret_suspected"
    }
}

public struct Session: Codable, Sendable, Equatable {
    public var serverId: String
    public var terminalId: String
    public var paneId: String?
    public var tabId: String?
    public var workspaceId: String?
    public var agent: String?
    public var name: String?
    public var terminalTitle: String?
    public var cwd: String?
    public var foregroundCwd: String?
    public var herdrStatus: HerdrStatus?
    public var agentSession: String?
    public var stateChangeSeq: Int?
    public var completionSeq: Int?
    public var revision: Int?
    public var lastOutputAt: Double?
    public var promptCard: PromptCard?
    public var suggestionSuspected: Bool?
    public var lastSent: String?
    public var lastSentAt: Double?
    public var departmentId: String?
    public var pausedBanner: Bool
    public var state: AgentState
    public var mayBeWaiting: Bool
    public var idleQuestionShaped: Bool
    public var duplicate: Bool
    public var stale: Bool
    public var staleAgeS: Double?

    /// Memberwise initializer, public so the app can build previews and tests. Declared here because
    /// the custom `init(from:)` below suppresses the synthesized one.
    public init(serverId: String, terminalId: String, paneId: String?, tabId: String?, workspaceId: String?,
                agent: String?, name: String?, terminalTitle: String?, cwd: String?, foregroundCwd: String?,
                herdrStatus: HerdrStatus?, agentSession: String?, stateChangeSeq: Int?, completionSeq: Int?,
                revision: Int?, lastOutputAt: Double?, promptCard: PromptCard?, suggestionSuspected: Bool?,
                lastSent: String?, lastSentAt: Double?, departmentId: String?, pausedBanner: Bool,
                state: AgentState, mayBeWaiting: Bool, idleQuestionShaped: Bool, duplicate: Bool, stale: Bool,
                staleAgeS: Double?) {
        self.serverId = serverId
        self.terminalId = terminalId
        self.paneId = paneId
        self.tabId = tabId
        self.workspaceId = workspaceId
        self.agent = agent
        self.name = name
        self.terminalTitle = terminalTitle
        self.cwd = cwd
        self.foregroundCwd = foregroundCwd
        self.herdrStatus = herdrStatus
        self.agentSession = agentSession
        self.stateChangeSeq = stateChangeSeq
        self.completionSeq = completionSeq
        self.revision = revision
        self.lastOutputAt = lastOutputAt
        self.promptCard = promptCard
        self.suggestionSuspected = suggestionSuspected
        self.lastSent = lastSent
        self.lastSentAt = lastSentAt
        self.departmentId = departmentId
        self.pausedBanner = pausedBanner
        self.state = state
        self.mayBeWaiting = mayBeWaiting
        self.idleQuestionShaped = idleQuestionShaped
        self.duplicate = duplicate
        self.stale = stale
        self.staleAgeS = staleAgeS
    }

    enum CodingKeys: String, CodingKey {
        case agent, name, cwd, revision, state, duplicate, stale
        case serverId = "server_id", terminalId = "terminal_id", paneId = "pane_id"
        case tabId = "tab_id", workspaceId = "workspace_id", terminalTitle = "terminal_title"
        case foregroundCwd = "foreground_cwd", herdrStatus = "herdr_status"
        case agentSession = "agent_session", stateChangeSeq = "state_change_seq"
        case completionSeq = "completion_seq", lastOutputAt = "last_output_at"
        case promptCard = "prompt_card", suggestionSuspected = "suggestion_suspected"
        case lastSent = "last_sent", lastSentAt = "last_sent_at", departmentId = "department_id"
        case pausedBanner = "paused_banner", mayBeWaiting = "may_be_waiting"
        case idleQuestionShaped = "idle_question_shaped", staleAgeS = "stale_age_s"
    }

    /// `serverId` and `terminalId` are required; the derived flags default to false when a
    /// shortened payload leaves them out. `state` is required.
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        serverId = try c.decode(String.self, forKey: .serverId)
        terminalId = try c.decode(String.self, forKey: .terminalId)
        paneId = try c.decodeIfPresent(String.self, forKey: .paneId)
        tabId = try c.decodeIfPresent(String.self, forKey: .tabId)
        workspaceId = try c.decodeIfPresent(String.self, forKey: .workspaceId)
        agent = try c.decodeIfPresent(String.self, forKey: .agent)
        name = try c.decodeIfPresent(String.self, forKey: .name)
        terminalTitle = try c.decodeIfPresent(String.self, forKey: .terminalTitle)
        cwd = try c.decodeIfPresent(String.self, forKey: .cwd)
        foregroundCwd = try c.decodeIfPresent(String.self, forKey: .foregroundCwd)
        herdrStatus = try c.decodeIfPresent(HerdrStatus.self, forKey: .herdrStatus)
        agentSession = try c.decodeIfPresent(String.self, forKey: .agentSession)
        stateChangeSeq = try c.decodeIfPresent(Int.self, forKey: .stateChangeSeq)
        completionSeq = try c.decodeIfPresent(Int.self, forKey: .completionSeq)
        revision = try c.decodeIfPresent(Int.self, forKey: .revision)
        lastOutputAt = try c.decodeIfPresent(Double.self, forKey: .lastOutputAt)
        promptCard = try c.decodeIfPresent(PromptCard.self, forKey: .promptCard)
        suggestionSuspected = try c.decodeIfPresent(Bool.self, forKey: .suggestionSuspected)
        lastSent = try c.decodeIfPresent(String.self, forKey: .lastSent)
        lastSentAt = try c.decodeIfPresent(Double.self, forKey: .lastSentAt)
        departmentId = try c.decodeIfPresent(String.self, forKey: .departmentId)
        pausedBanner = try c.decodeIfPresent(Bool.self, forKey: .pausedBanner) ?? false
        state = try c.decode(AgentState.self, forKey: .state)
        mayBeWaiting = try c.decodeIfPresent(Bool.self, forKey: .mayBeWaiting) ?? false
        idleQuestionShaped = try c.decodeIfPresent(Bool.self, forKey: .idleQuestionShaped) ?? false
        duplicate = try c.decodeIfPresent(Bool.self, forKey: .duplicate) ?? false
        stale = try c.decodeIfPresent(Bool.self, forKey: .stale) ?? false
        staleAgeS = try c.decodeIfPresent(Double.self, forKey: .staleAgeS)
    }
}

public struct Peer: Codable, Sendable, Equatable {
    public var serverId: String
    public var status: PeerStatus
    public var alert: Bool
    public var downSince: Double?
    public var text: String?
    /// Public so the app can build previews and tests. `PeerStatus` is public with a public `init(wire:)`.
    public init(serverId: String, status: PeerStatus, alert: Bool, downSince: Double? = nil,
                text: String? = nil) {
        self.serverId = serverId
        self.status = status
        self.alert = alert
        self.downSince = downSince
        self.text = text
    }
    enum CodingKeys: String, CodingKey {
        case status, alert, text
        case serverId = "server_id", downSince = "down_since"
    }
}

public struct Department: Codable, Sendable, Equatable {
    public var id: String
    public var name: String
    public var folder: String?
    public var serverId: String
    public var workspaces: [String]
    public var sensitive: Bool
    public var stallMinutes: Double?
    public var state: AgentState
    public var sessionCount: Int
    public var jobs: Int
    public var waitingCount: Int
    public var openAlerts: Int
    enum CodingKeys: String, CodingKey {
        case id, name, folder, workspaces, sensitive, state, jobs
        case serverId = "server_id", stallMinutes = "stall_minutes", sessionCount = "session_count"
        case waitingCount = "waiting_count", openAlerts = "open_alerts"
    }
}

public struct Attention: Codable, Sendable, Equatable {
    public var needsApproval: Int
    public var questions: Int
    public var stalled: Int
    public var gone: Int
    public var duplicates: Int
    public var jobsMissed: Int
    public var jobsFailed: Int
    public var jobsLate: Int
    public var waitingItems: Int
    public var serversDown: Int
    public var usageFloors: Int
    public var openAlerts: Int
    public var urgentAlerts: Int
    public var total: Int
    enum CodingKeys: String, CodingKey {
        case questions, stalled, gone, duplicates, total
        case needsApproval = "needs_approval", jobsMissed = "jobs_missed"
        case jobsFailed = "jobs_failed", jobsLate = "jobs_late", waitingItems = "waiting_items"
        case serversDown = "servers_down", usageFloors = "usage_floors"
        case openAlerts = "open_alerts", urgentAlerts = "urgent_alerts"
    }
}

/// `GET /v1/state`.
public struct StateResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var bridge: BridgeInfo
    public var readOnly: Bool
    public var paused: Bool
    public var server: Server
    public var peers: [Peer]
    public var counter: Int
    public var workspaces: [Workspace]
    public var sessions: [Session]
    public var departments: [Department]
    public var unassignedSessions: Int
    public var attention: Attention
    public var problems: [String]
    enum CodingKeys: String, CodingKey {
        case bridge, paused, server, peers, counter, workspaces, sessions, departments
        case attention, problems
        case generatedAt = "generated_at", readOnly = "read_only"
        case unassignedSessions = "unassigned_sessions"
    }
}

// MARK: Jobs

public struct Fire: Codable, Sendable, Equatable {
    public var expectedAt: Double
    public var status: JobStatus
    public var detail: String?
    public var startedAt: Double?
    public var endedAt: Double?
    public var exitCode: Int?
    enum CodingKeys: String, CodingKey {
        case status, detail
        case expectedAt = "expected_at", startedAt = "started_at", endedAt = "ended_at"
        case exitCode = "exit_code"
    }
}

public struct Job: Codable, Sendable, Equatable {
    public var id: String
    public var label: String
    public var serverId: String
    public var departmentId: String?
    public var kind: JobKind
    public var schedule: String?
    public var nextExpectedAt: Double?
    public var expiresAt: Double?
    public var graceS: Double?
    public var duplicateRuns: Int
    public var status: JobStatus
    public var statusDetail: String?
    public var expectedAt: Double?
    public var fires: [Fire]
    enum CodingKeys: String, CodingKey {
        case id, label, kind, schedule, status, fires
        case serverId = "server_id", departmentId = "department_id"
        case nextExpectedAt = "next_expected_at", expiresAt = "expires_at", graceS = "grace_s"
        case duplicateRuns = "duplicate_runs", statusDetail = "status_detail"
        case expectedAt = "expected_at"
    }
}

/// `GET /v1/jobs`.
public struct JobsResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var jobs: [Job]
    public var problems: [String]
    enum CodingKeys: String, CodingKey { case jobs, problems; case generatedAt = "generated_at" }
}

// MARK: Waiting

public struct WaitingItem: Codable, Sendable, Equatable {
    public var id: String
    public var status: WaitingStatus
    public var kind: WaitingKind
    public var from: String
    public var session: String?
    public var created: Double?
    public var options: [String]?
    /// The recommended option, one of `options`, or nil (older bridges omit it).
    public var recommended: String?
    /// Epoch seconds of the first "seen" mark from any device; nil until then.
    public var seenAt: Double?
    public var seenBy: String?
    public var body: String?
    public var bodyTruncated: Bool?
    /// True when the item accepts a typed (free-text) answer; nil from older bridges.
    public var freeText: Bool?
    enum CodingKeys: String, CodingKey {
        case id, status, kind, from, session, created, options, recommended, body
        case freeText = "free_text"
        case seenAt = "seen_at", seenBy = "seen_by"
        case bodyTruncated = "body_truncated"
    }

    public init(id: String, status: WaitingStatus, kind: WaitingKind, from: String, session: String? = nil,
                created: Double? = nil, options: [String]? = nil, recommended: String? = nil,
                seenAt: Double? = nil, seenBy: String? = nil, body: String? = nil, bodyTruncated: Bool? = nil,
                freeText: Bool? = nil) {
        self.freeText = freeText
        self.id = id; self.status = status; self.kind = kind; self.from = from; self.session = session
        self.created = created; self.options = options; self.recommended = recommended
        self.seenAt = seenAt; self.seenBy = seenBy; self.body = body; self.bodyTruncated = bodyTruncated
    }

    /// `options` with the recommended one flagged. Empty when there are no options.
    public var optionList: [WaitingOption] {
        (options ?? []).map { WaitingOption(id: $0, recommended: $0 == recommended) }
    }

    /// Whether a typed answer is accepted (`freeText ?? false`).
    public var takesTypedAnswer: Bool { freeText ?? false }

    /// True once any device has marked the item seen.
    public var isSeen: Bool { seenAt != nil }
}

/// One answer choice of a waiting item.
public struct WaitingOption: Sendable, Equatable {
    public var id: String
    public var recommended: Bool
    public init(id: String, recommended: Bool) { self.id = id; self.recommended = recommended }
}

/// `POST /v1/waiting/<id>/seen`.
public struct WaitingSeenResult: Codable, Sendable, Equatable {
    public var seen: Bool
    public var already: Bool
    public var seenAt: Double?
    public var seenBy: String?
    enum CodingKeys: String, CodingKey { case seen, already; case seenAt = "seen_at", seenBy = "seen_by" }
    public init(seen: Bool, already: Bool, seenAt: Double? = nil, seenBy: String? = nil) {
        self.seen = seen; self.already = already; self.seenAt = seenAt; self.seenBy = seenBy
    }
}

// MARK: Usage history

public enum UsageEventKind: WireEnum {
    case floorReached, floorCleared, pauseSet, pauseCleared
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "floor_reached": self = .floorReached
        case "floor_cleared": self = .floorCleared
        case "pause_set": self = .pauseSet
        case "pause_cleared": self = .pauseCleared
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .floorReached: "floor_reached"
        case .floorCleared: "floor_cleared"
        case .pauseSet: "pause_set"
        case .pauseCleared: "pause_cleared"
        case .unknown(let s): s
        }
    }
}

public struct UsageReading: Codable, Sendable, Equatable {
    public var t: Double
    public var fiveHourPct: Double?
    public var weeklyPct: Double?
    enum CodingKeys: String, CodingKey { case t; case fiveHourPct = "five_hour_pct", weeklyPct = "weekly_pct" }
    public init(t: Double, fiveHourPct: Double? = nil, weeklyPct: Double? = nil) {
        self.t = t; self.fiveHourPct = fiveHourPct; self.weeklyPct = weeklyPct
    }
}

public struct UsageEvent: Codable, Sendable, Equatable {
    public var t: Double
    public var kind: UsageEventKind
    /// `weekly` or `five_hour`; nil for pause events.
    public var floor: String?
    public var fiveHourPct: Double?
    public var weeklyPct: Double?
    enum CodingKeys: String, CodingKey {
        case t, kind, floor
        case fiveHourPct = "five_hour_pct", weeklyPct = "weekly_pct"
    }
    public init(t: Double, kind: UsageEventKind, floor: String? = nil,
                fiveHourPct: Double? = nil, weeklyPct: Double? = nil) {
        self.t = t; self.kind = kind; self.floor = floor; self.fiveHourPct = fiveHourPct; self.weeklyPct = weeklyPct
    }
}

/// `GET /v1/usage/history`.
public struct UsageHistory: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var hours: Int
    public var readings: [UsageReading]
    public var events: [UsageEvent]
    public var skippedLines: Int
    enum CodingKeys: String, CodingKey {
        case hours, readings, events
        case generatedAt = "generated_at", skippedLines = "skipped_lines"
    }
    public init(generatedAt: Double, hours: Int, readings: [UsageReading] = [], events: [UsageEvent] = [],
                skippedLines: Int = 0) {
        self.generatedAt = generatedAt; self.hours = hours; self.readings = readings
        self.events = events; self.skippedLines = skippedLines
    }
}

public struct FileProblem: Codable, Sendable, Equatable {
    public var file: String?
    public var path: String?
    public var reason: String
}

/// `GET /v1/waiting`.
public struct WaitingResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var total: Int
    public var problems: [FileProblem]
    public var items: [WaitingItem]
    enum CodingKeys: String, CodingKey { case total, problems, items; case generatedAt = "generated_at" }
}

// MARK: Usage

public struct UsagePause: Codable, Sendable, Equatable {
    public var reason: String
    public var readingTime: Double?
    public var floors: [UsageFloor]
    public var setAt: Double?
    enum CodingKeys: String, CodingKey {
        case reason, floors
        case readingTime = "reading_time", setAt = "set_at"
    }
}

public struct UsageFloors: Codable, Sendable, Equatable {
    public var weeklyPct: Double
    public var fiveHourPct: Double
    enum CodingKeys: String, CodingKey { case weeklyPct = "weekly_pct", fiveHourPct = "five_hour_pct" }
}

/// `GET /v1/usage`.
public struct Usage: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var state: UsageState
    public var problem: String?
    public var ageS: Double?
    public var takenAt: Double?
    public var fiveHourPct: Double?
    public var weeklyPct: Double?
    /// "passed through as the recorder wrote them (may be a number, a string or null)"
    public var fiveHourResetsAt: JSONValue?
    public var weeklyResetsAt: JSONValue?
    public var source: String?
    public var atFloor: [UsageFloor]
    public var pauseRecommended: Bool
    public var pauseFlag: Bool?
    public var paused: Bool
    public var pause: UsagePause?
    public var floors: UsageFloors
    enum CodingKeys: String, CodingKey {
        case state, problem, source, paused, pause, floors
        case generatedAt = "generated_at", ageS = "age_s", takenAt = "taken_at"
        case fiveHourPct = "five_hour_pct", weeklyPct = "weekly_pct"
        case fiveHourResetsAt = "five_hour_resets_at", weeklyResetsAt = "weekly_resets_at"
        case atFloor = "at_floor", pauseRecommended = "pause_recommended", pauseFlag = "pause_flag"
    }
}
