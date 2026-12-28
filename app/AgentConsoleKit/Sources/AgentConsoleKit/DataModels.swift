import Foundation

// MARK: Graph

/// One node of `GET /v1/graph`. Which extra fields appear depends on `kind`
/// (API.md section 2), so every kind-specific field is optional.
public struct GraphNode: Codable, Sendable, Equatable {
    public var id: String
    public var kind: GraphNodeKind
    public var label: String
    public var source: String?
    public var departmentId: String?
    public var serverId: String?
    public var folder: String?
    // session
    public var terminalId: String?
    public var paneId: String?
    public var workspaceLabel: String?
    public var agent: String?
    public var name: String?
    public var cwd: String?
    public var state: AgentState?
    // engineer
    public var engineerId: String?
    public var brief: String?
    public var model: String?
    public var pid: Int?
    public var engineerState: EngineerState?
    public var started: Double?
    public var ended: Double?
    public var exitCode: Int?
    public var sessionId: String?
    public var report: String?
    // subagent
    public var agentId: String?
    public var parentSessionId: String?
    // job
    public var jobKind: JobKind?
    // server
    public var reachable: Bool?

    enum CodingKeys: String, CodingKey {
        case id, kind, label, source, folder, agent, name, cwd, brief, model, pid, state
        case started, ended, report, reachable
        case departmentId = "department_id", serverId = "server_id", terminalId = "terminal_id"
        case paneId = "pane_id", workspaceLabel = "workspace_label", engineerId = "engineer_id"
        case exitCode = "exit_code", sessionId = "session_id", agentId = "agent_id"
        case parentSessionId = "parent_session_id", jobKind = "job_kind"
    }

    /// Public memberwise initializer for app previews and tests. Only `id`, `kind` and `label`
    /// are required; every other property defaults to `nil`.
    public init(id: String, kind: GraphNodeKind, label: String,
                source: String? = nil, departmentId: String? = nil, serverId: String? = nil,
                folder: String? = nil, terminalId: String? = nil, paneId: String? = nil,
                workspaceLabel: String? = nil, agent: String? = nil, name: String? = nil,
                cwd: String? = nil, state: AgentState? = nil, engineerId: String? = nil,
                brief: String? = nil, model: String? = nil, pid: Int? = nil,
                engineerState: EngineerState? = nil, started: Double? = nil, ended: Double? = nil,
                exitCode: Int? = nil, sessionId: String? = nil, report: String? = nil,
                agentId: String? = nil, parentSessionId: String? = nil, jobKind: JobKind? = nil,
                reachable: Bool? = nil) {
        self.id = id
        self.kind = kind
        self.label = label
        self.source = source
        self.departmentId = departmentId
        self.serverId = serverId
        self.folder = folder
        self.terminalId = terminalId
        self.paneId = paneId
        self.workspaceLabel = workspaceLabel
        self.agent = agent
        self.name = name
        self.cwd = cwd
        self.state = state
        self.engineerId = engineerId
        self.brief = brief
        self.model = model
        self.pid = pid
        self.engineerState = engineerState
        self.started = started
        self.ended = ended
        self.exitCode = exitCode
        self.sessionId = sessionId
        self.report = report
        self.agentId = agentId
        self.parentSessionId = parentSessionId
        self.jobKind = jobKind
        self.reachable = reachable
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        kind = try c.decode(GraphNodeKind.self, forKey: .kind)
        label = try c.decode(String.self, forKey: .label)
        source = try c.decodeIfPresent(String.self, forKey: .source)
        departmentId = try c.decodeIfPresent(String.self, forKey: .departmentId)
        serverId = try c.decodeIfPresent(String.self, forKey: .serverId)
        folder = try c.decodeIfPresent(String.self, forKey: .folder)
        terminalId = try c.decodeIfPresent(String.self, forKey: .terminalId)
        paneId = try c.decodeIfPresent(String.self, forKey: .paneId)
        workspaceLabel = try c.decodeIfPresent(String.self, forKey: .workspaceLabel)
        agent = try c.decodeIfPresent(String.self, forKey: .agent)
        name = try c.decodeIfPresent(String.self, forKey: .name)
        cwd = try c.decodeIfPresent(String.self, forKey: .cwd)
        // `state` is the session state on session nodes and running/finished/unknown on engineers.
        if kind == .engineer {
            engineerState = try c.decodeIfPresent(EngineerState.self, forKey: .state)
            state = nil
        } else {
            state = try c.decodeIfPresent(AgentState.self, forKey: .state)
            engineerState = nil
        }
        engineerId = try c.decodeIfPresent(String.self, forKey: .engineerId)
        brief = try c.decodeIfPresent(String.self, forKey: .brief)
        model = try c.decodeIfPresent(String.self, forKey: .model)
        pid = try c.decodeIfPresent(Int.self, forKey: .pid)
        started = try c.decodeIfPresent(Double.self, forKey: .started)
        ended = try c.decodeIfPresent(Double.self, forKey: .ended)
        exitCode = try c.decodeIfPresent(Int.self, forKey: .exitCode)
        sessionId = try c.decodeIfPresent(String.self, forKey: .sessionId)
        report = try c.decodeIfPresent(String.self, forKey: .report)
        agentId = try c.decodeIfPresent(String.self, forKey: .agentId)
        parentSessionId = try c.decodeIfPresent(String.self, forKey: .parentSessionId)
        jobKind = try c.decodeIfPresent(JobKind.self, forKey: .jobKind)
        reachable = try c.decodeIfPresent(Bool.self, forKey: .reachable)
    }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(id, forKey: .id)
        try c.encode(kind, forKey: .kind)
        try c.encode(label, forKey: .label)
        try c.encodeIfPresent(source, forKey: .source)
        try c.encodeIfPresent(departmentId, forKey: .departmentId)
        try c.encodeIfPresent(serverId, forKey: .serverId)
        try c.encodeIfPresent(folder, forKey: .folder)
        try c.encodeIfPresent(terminalId, forKey: .terminalId)
        try c.encodeIfPresent(paneId, forKey: .paneId)
        try c.encodeIfPresent(workspaceLabel, forKey: .workspaceLabel)
        try c.encodeIfPresent(agent, forKey: .agent)
        try c.encodeIfPresent(name, forKey: .name)
        try c.encodeIfPresent(cwd, forKey: .cwd)
        try c.encodeIfPresent(state, forKey: .state)
        try c.encodeIfPresent(engineerState, forKey: .state)
        try c.encodeIfPresent(engineerId, forKey: .engineerId)
        try c.encodeIfPresent(brief, forKey: .brief)
        try c.encodeIfPresent(model, forKey: .model)
        try c.encodeIfPresent(pid, forKey: .pid)
        try c.encodeIfPresent(started, forKey: .started)
        try c.encodeIfPresent(ended, forKey: .ended)
        try c.encodeIfPresent(exitCode, forKey: .exitCode)
        try c.encodeIfPresent(sessionId, forKey: .sessionId)
        try c.encodeIfPresent(report, forKey: .report)
        try c.encodeIfPresent(agentId, forKey: .agentId)
        try c.encodeIfPresent(parentSessionId, forKey: .parentSessionId)
        try c.encodeIfPresent(jobKind, forKey: .jobKind)
        try c.encodeIfPresent(reachable, forKey: .reachable)
    }
}

public struct GraphEdge: Codable, Sendable, Equatable {
    public var from: String
    public var to: String
    public var kind: GraphEdgeKind
    public var source: EdgeSource
    public var confidence: EdgeConfidence
    public var firstSeen: Double?
    public var lastSeen: Double?
    public var candidates: Int?
    enum CodingKeys: String, CodingKey {
        case from, to, kind, source, confidence, candidates
        case firstSeen = "first_seen", lastSeen = "last_seen"
    }
}

public struct GraphCounts: Codable, Sendable, Equatable {
    public var nodes: [String: Int]
    /// Keys look like `"has_session/herdr"` (kind/source). Plain dictionary: keys are not converted.
    public var edges: [String: Int]
}

public struct GraphMeta: Codable, Sendable, Equatable {
    public var spawnLinesMalformed: Int
    public var spawnExitsWithoutStart: Int
    public var subagentsUnlinked: Int
    enum CodingKeys: String, CodingKey {
        case spawnLinesMalformed = "spawn_lines_malformed"
        case spawnExitsWithoutStart = "spawn_exits_without_start"
        case subagentsUnlinked = "subagents_unlinked"
    }
}

/// `GET /v1/graph`.
public struct GraphResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var windowS: Double
    public var finished24h: Bool
    public var nodes: [GraphNode]
    public var edges: [GraphEdge]
    public var counts: GraphCounts?
    public var meta: GraphMeta?
    enum CodingKeys: String, CodingKey {
        case nodes, edges, counts, meta
        case generatedAt = "generated_at", windowS = "window_s", finished24h = "finished_24h"
    }
}

// MARK: Kanban

public struct BriefCard: Codable, Sendable, Equatable {
    public var id: String
    public var name: String
    public var title: String
    public var department: String?
    public var project: String?
    public var model: String?
    public var engineer: String?
    public var column: KanbanColumnName
    public var placementGuessed: Bool
    public var briefFile: String?
    public var progressFile: String?
    public var progressGuessed: Bool
    public var reportFile: String?
    public var reportGuessed: Bool
    /// ISO 8601 strings with a UTC offset (API.md "Times").
    public var startedAt: String?
    public var finishedAt: String?
    public var timesGuessed: Bool
    public var updatedAt: String?
    public var waitingItem: String?
    public var session: String?
    public var commit: String?
    public var exitCode: Int?
    public var malformed: String?
    public var reasons: [String]
    enum CodingKeys: String, CodingKey {
        case id, name, title, department, project, model, engineer, column, session, commit
        case malformed, reasons
        case placementGuessed = "placement_guessed", briefFile = "brief_file"
        case progressFile = "progress_file", progressGuessed = "progress_guessed"
        case reportFile = "report_file", reportGuessed = "report_guessed"
        case startedAt = "started_at", finishedAt = "finished_at", timesGuessed = "times_guessed"
        case updatedAt = "updated_at", waitingItem = "waiting_item", exitCode = "exit_code"
    }
}

public struct KanbanColumn: Codable, Sendable, Equatable {
    public var name: KanbanColumnName
    public var count: Int
    public var cards: [BriefCard]
}

public struct KanbanFilter: Codable, Sendable, Equatable {
    public var project: String?
    public var department: String?
}

/// `GET /v1/kanban`.
public struct KanbanResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var filter: KanbanFilter
    public var total: Int
    public var projects: [String]
    public var departments: [String]
    public var problems: [FileProblem]
    public var columns: [KanbanColumn]
    enum CodingKeys: String, CodingKey {
        case filter, total, projects, departments, problems, columns
        case generatedAt = "generated_at"
    }
}

// MARK: Alerts

public struct Alert: Codable, Sendable, Equatable {
    public var id: String
    public var key: [String]
    public var server: String
    public var kind: String
    public var subject: String
    public var severity: AlertSeverity
    public var openedAt: Double
    public var lastPushedAt: Double?
    public var pushCount: Int
    public var resolvedAt: Double?
    public var resolutionNote: String?
    public var acknowledgedBy: String?
    public var open: Bool
    public var text: String
    public var department: String?
    enum CodingKeys: String, CodingKey {
        case id, key, server, kind, subject, severity, open, text, department
        case openedAt = "opened_at", lastPushedAt = "last_pushed_at", pushCount = "push_count"
        case resolvedAt = "resolved_at", resolutionNote = "resolution_note"
        case acknowledgedBy = "acknowledged_by"
    }
}

/// `GET /v1/alerts`.
public struct AlertsResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var total: Int
    public var openCount: Int
    public var limit: Int
    public var offset: Int
    public var alerts: [Alert]
    enum CodingKeys: String, CodingKey {
        case total, limit, offset, alerts
        case generatedAt = "generated_at", openCount = "open_count"
    }
}

/// `POST /v1/alerts/<id>/ack`.
public struct AckResponse: Codable, Sendable, Equatable {
    public var acknowledged: Bool
    public var already: Bool
    public var alert: Alert
}

// MARK: Journal and devices

/// `GET /v1/journal`.
public struct JournalList: Codable, Sendable, Equatable {
    public var today: String
    public var total: Int
    public var limit: Int
    public var offset: Int
    public var days: [String]
}

/// `GET /v1/journal/<date>`.
public struct JournalDay: Codable, Sendable, Equatable {
    public var date: String
    public var today: Bool
    public var markdown: String
}

public struct Device: Codable, Sendable, Equatable {
    public var name: String
    public var lastSeen: Double?
    enum CodingKeys: String, CodingKey { case name; case lastSeen = "last_seen" }
}

/// `GET /v1/devices`.
public struct DevicesResponse: Codable, Sendable, Equatable {
    public var devices: [Device]
    public var problem: String?
}

// MARK: Search and transcripts

public struct SearchHit: Codable, Sendable, Equatable {
    public var sessionId: String
    public var department: String?
    public var time: String
    public var ts: Double
    public var role: MessageRole
    public var subagent: Bool
    public var agentId: String?
    public var snippet: String
    public var server: String
    enum CodingKeys: String, CodingKey {
        case department, time, ts, role, subagent, snippet, server
        case sessionId = "session_id", agentId = "agent_id"
    }
}

public struct SearchFilter: Codable, Sendable, Equatable {
    public var qTerms: Int
    public var department: String?
    public var session: String?
    public var role: MessageRole?
    public var from: String?
    public var to: String?
    enum CodingKeys: String, CodingKey {
        case department, session, role, from, to
        case qTerms = "q_terms"
    }
}

/// `GET /v1/search`.
public struct SearchResponse: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var hits: [SearchHit]
    /// Hits dropped because they failed the secret filter at read time.
    public var hidden: Int
    public var total: Int
    public var offset: Int
    public var limit: Int
    public var nextOffset: Int?
    public var truncated: Bool
    public var indexedAt: String?
    public var cursor: String?
    public var nextCursor: String?
    public var filter: SearchFilter?
    enum CodingKeys: String, CodingKey {
        case hits, hidden, total, offset, limit, truncated, cursor, filter
        case generatedAt = "generated_at", nextOffset = "next_offset", indexedAt = "indexed_at"
        case nextCursor = "next_cursor"
    }
}

public struct TranscriptMessage: Codable, Sendable, Equatable {
    public var time: String
    public var ts: Double
    public var role: MessageRole
    public var agentId: String?
    public var subagent: Bool
    public var text: String
    enum CodingKeys: String, CodingKey {
        case time, ts, role, subagent, text
        case agentId = "agent_id"
    }
}

/// `GET /v1/transcripts/<session_id>`: one page, with opaque cursors for older and newer.
public struct TranscriptPage: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var sessionId: String
    public var department: String?
    public var server: String
    public var hiddenLines: Int
    public var olderMessagesCut: Int
    public var limit: Int
    public var beforeCursor: String?
    public var afterCursor: String?
    public var partial: Bool
    public var subagentFilesSkipped: Int
    public var messages: [TranscriptMessage]
    enum CodingKeys: String, CodingKey {
        case server, limit, partial, messages, department
        case generatedAt = "generated_at", sessionId = "session_id", hiddenLines = "hidden_lines"
        case olderMessagesCut = "older_messages_cut", beforeCursor = "before_cursor"
        case afterCursor = "after_cursor", subagentFilesSkipped = "subagent_files_skipped"
    }
}

// MARK: Audit

/// One audit record. API.md lists the fields by event; they vary, so the common ones are typed
/// and the full record is kept in `raw`.
public struct AuditRow: Codable, Sendable, Equatable {
    public var raw: [String: JSONValue]
    public init(from decoder: Decoder) throws {
        raw = try decoder.singleValueContainer().decode([String: JSONValue].self)
    }
    public func encode(to encoder: Encoder) throws {
        var c = encoder.singleValueContainer()
        try c.encode(raw)
    }
    public var ts: Double? { raw["ts"]?.numberValue }
    public var event: String? { raw["event"]?.stringValue }
    public var device: String? { raw["device"]?.stringValue }
    public var server: String? { raw["server"]?.stringValue }
    public var action: String? { raw["action"]?.stringValue }
    public var result: String? { raw["result"]?.stringValue }
    public var terminalId: String? { raw["terminal_id"]?.stringValue }
    public var departmentId: String? { raw["department_id"]?.stringValue }
    public var tier: Tier? { raw["tier"]?.stringValue.map(Tier.init(wire:)) }
}

/// `GET /v1/audit`.
public struct AuditPage: Codable, Sendable, Equatable {
    public var rows: [AuditRow]
    public var count: Int
    public var nextCursor: String?
    public var malformedSkipped: Int
    public var limit: Int
    public var maxPage: Int
    public var filter: JSONValue?
    public var serverId: String
    enum CodingKeys: String, CodingKey {
        case rows, count, limit, filter
        case nextCursor = "next_cursor", malformedSkipped = "malformed_skipped"
        case maxPage = "max_page", serverId = "server_id"
    }
}

/// `GET /v1/audit/export`. JSON format has `rows`; CSV has `content` and `filename`.
public struct AuditExport: Codable, Sendable, Equatable {
    public var format: String
    public var rowCount: Int
    public var truncated: Bool
    public var maxRows: Int
    public var malformedSkipped: Int
    public var filter: JSONValue?
    public var serverId: String
    public var rows: [AuditRow]?
    public var content: String?
    public var filename: String?
    enum CodingKeys: String, CodingKey {
        case format, truncated, filter, rows, content, filename
        case rowCount = "row_count", maxRows = "max_rows", malformedSkipped = "malformed_skipped"
        case serverId = "server_id"
    }
}
