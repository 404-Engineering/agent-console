import Foundation

// MARK: Pending actions (control, lifecycle)

/// The pending answer of Tier 2/3/3T actions (`202 {"pending": {...}}`, `GET /v1/pending`).
/// `id`, `hash`, `tier` and `expiresAt` are always present; the rest depends on the action.
public struct PendingActionInfo: Codable, Sendable, Equatable {
    public var id: String
    public var hash: String
    public var tier: Tier
    public var action: PendingAction?
    public var serverId: String?
    public var terminalId: String?
    public var createdAt: Double?
    public var expiresAt: Double
    public var confirmNotBefore: Double?
    public var typedNameRequired: Bool?
    public var departmentId: String?
    public var workspaceLabel: String?
    public var option: String?
    public var promptText: String?
    public var promptHash: String?
    /// Secret-cut text, for a text action or a session stop (`/exit`).
    public var text: String?
    public var keys: [String]?
    /// Lifecycle: the argv that will run (display form).
    public var argv: [String]?

    /// Memberwise-style init, public so app previews and tests can build one. Required properties
    /// are required here; every optional defaults to nil. Parameters follow declaration order.
    public init(id: String, hash: String, tier: Tier, action: PendingAction? = nil,
                serverId: String? = nil, terminalId: String? = nil, createdAt: Double? = nil,
                expiresAt: Double, confirmNotBefore: Double? = nil, typedNameRequired: Bool? = nil,
                departmentId: String? = nil, workspaceLabel: String? = nil, option: String? = nil,
                promptText: String? = nil, promptHash: String? = nil, text: String? = nil,
                keys: [String]? = nil, argv: [String]? = nil) {
        self.id = id
        self.hash = hash
        self.tier = tier
        self.action = action
        self.serverId = serverId
        self.terminalId = terminalId
        self.createdAt = createdAt
        self.expiresAt = expiresAt
        self.confirmNotBefore = confirmNotBefore
        self.typedNameRequired = typedNameRequired
        self.departmentId = departmentId
        self.workspaceLabel = workspaceLabel
        self.option = option
        self.promptText = promptText
        self.promptHash = promptHash
        self.text = text
        self.keys = keys
        self.argv = argv
    }

    enum CodingKeys: String, CodingKey {
        case id, hash, tier, action, option, text, keys, argv
        case serverId = "server_id", terminalId = "terminal_id", createdAt = "created_at"
        case expiresAt = "expires_at", confirmNotBefore = "confirm_not_before"
        case typedNameRequired = "typed_name_required", departmentId = "department_id"
        case workspaceLabel = "workspace_label", promptText = "prompt_text"
        case promptHash = "prompt_hash"
    }
}

/// The 202 answer: `{"pending": {...}}`.
public struct PendingEnvelope: Codable, Sendable, Equatable {
    public var pending: PendingActionInfo
}

/// `POST /v1/pending/<id>/cancel`: `200 {"cancelled": true, "pending_id": "..."}`.
public struct PendingCancelResult: Codable, Sendable, Equatable {
    public var cancelled: Bool
    public var pendingId: String
    public init(cancelled: Bool, pendingId: String) { self.cancelled = cancelled; self.pendingId = pendingId }
    enum CodingKeys: String, CodingKey { case cancelled; case pendingId = "pending_id" }
}

/// Body of the cancel call.
struct PendingCancelRequest: Codable, Sendable, Equatable { var hash: String }

/// `GET /v1/pending`.
public struct PendingList: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var total: Int
    public var pending: [PendingActionInfo]
    enum CodingKeys: String, CodingKey { case total, pending; case generatedAt = "generated_at" }
}

/// Tier 1 text send, or a confirmed key / approve / session-stop send: `200 {"sent": true, ...}`.
public struct SentResponse: Codable, Sendable, Equatable {
    public var sent: Bool
    public var tier: Tier?
    public var action: String?
    public var terminalId: String?
    public var pendingId: String?
    public var note: String?
    enum CodingKeys: String, CodingKey {
        case sent, tier, action, note
        case terminalId = "terminal_id", pendingId = "pending_id"
    }
}

/// Confirmed department start / stop: `200 {"done": true, ...}` (502/504 carry the same fields).
public struct LifecycleResult: Codable, Sendable, Equatable {
    public var done: Bool?
    public var action: String?
    public var departmentId: String?
    public var tier: Tier?
    public var pendingId: String?
    public var result: String?
    public var exitCode: Int?
    public var outputFirstLine: String?
    enum CodingKeys: String, CodingKey {
        case done, action, tier, result
        case departmentId = "department_id", pendingId = "pending_id", exitCode = "exit_code"
        case outputFirstLine = "output_first_line"
    }
}

// MARK: Waiting answer

public struct AnsweredItem: Codable, Sendable, Equatable {
    public var id: String
    public var status: WaitingStatus
    public var kind: WaitingKind
    public var from: String
    public var session: String?
    public var created: Double?
    public var options: [String]?
    public var freeText: Bool?
    public var answer: String?
    /// ISO 8601 with offset (a string, unlike most times).
    public var answeredAt: String?
    public var answeredBy: String?
    enum CodingKeys: String, CodingKey {
        case id, status, kind, from, session, created, options, answer
        case freeText = "free_text", answeredAt = "answered_at", answeredBy = "answered_by"
    }
}

public struct TellResult: Codable, Sendable, Equatable {
    public var requested: Bool
    public var sent: Bool
    public var code: ErrorCode?
    public var message: String?
    public var terminalId: String?
    public var session: String?
    enum CodingKeys: String, CodingKey {
        case requested, sent, code, message, session
        case terminalId = "terminal_id"
    }
}

/// `POST /v1/waiting/<id>/answer`. `tell` is null unless `tell_session` was true.
public struct WaitingAnswerResponse: Codable, Sendable, Equatable {
    public var answered: Bool
    public var item: AnsweredItem
    public var tell: TellResult?
}

// MARK: Request bodies

public struct InputTextRequest: Codable, Sendable, Equatable {
    public var terminalId: String
    public var text: String
    public init(terminalId: String, text: String) { self.terminalId = terminalId; self.text = text }
    enum CodingKeys: String, CodingKey { case text; case terminalId = "terminal_id" }
}

public struct InputKeysRequest: Codable, Sendable, Equatable {
    public var terminalId: String
    public var keys: [String]
    public init(terminalId: String, keys: [String]) { self.terminalId = terminalId; self.keys = keys }
    enum CodingKeys: String, CodingKey { case keys; case terminalId = "terminal_id" }
}

public struct ApproveRequest: Codable, Sendable, Equatable {
    public var terminalId: String
    public var option: String
    public var promptHash: String
    public init(terminalId: String, option: String, promptHash: String) {
        self.terminalId = terminalId; self.option = option; self.promptHash = promptHash
    }
    enum CodingKeys: String, CodingKey {
        case option
        case terminalId = "terminal_id", promptHash = "prompt_hash"
    }
}

public struct ConfirmRequest: Codable, Sendable, Equatable {
    public var id: String
    public var hash: String
    public var typedName: String?
    public init(id: String, hash: String, typedName: String? = nil) {
        self.id = id; self.hash = hash; self.typedName = typedName
    }
    enum CodingKeys: String, CodingKey { case id, hash; case typedName = "typed_name" }
}

public struct WaitingAnswerRequest: Codable, Sendable, Equatable {
    public var answer: String
    public var tellSession: Bool
    public var expectedStatus: String
    public init(answer: String, tellSession: Bool = false, expectedStatus: String = "open") {
        self.answer = answer; self.tellSession = tellSession; self.expectedStatus = expectedStatus
    }
    enum CodingKeys: String, CodingKey {
        case answer
        case tellSession = "tell_session", expectedStatus = "expected_status"
    }
}

// MARK: Errors

/// Any non-2xx body. HTTP-level errors use `error`; refusals use `error: "refused"` plus `code`;
/// control routes may send `code` alone. Use `effectiveCode` to get one code for all of them.
public struct ErrorBody: Codable, Sendable, Equatable {
    public var error: String?
    public var code: ErrorCode?
    public var message: String?
    /// The query or path name a 400 complains about.
    public var field: String?
    public var retryAfter: Double?
    public var retentionDays: Int?
    /// 409 `not_open` on a waiting answer.
    public var status: String?
    /// 422 `not_an_option`.
    public var options: [String]?
    /// 409 `prompt_changed`: the new, masked card.
    public var promptCard: PromptCard?
    /// 409 `duplicate` on a department start.
    public var liveTerminalIds: [String]?

    /// Every property is optional, so every parameter defaults to nil. Parameters follow declaration order.
    public init(error: String? = nil, code: ErrorCode? = nil, message: String? = nil, field: String? = nil,
                retryAfter: Double? = nil, retentionDays: Int? = nil, status: String? = nil,
                options: [String]? = nil, promptCard: PromptCard? = nil, liveTerminalIds: [String]? = nil) {
        self.error = error
        self.code = code
        self.message = message
        self.field = field
        self.retryAfter = retryAfter
        self.retentionDays = retentionDays
        self.status = status
        self.options = options
        self.promptCard = promptCard
        self.liveTerminalIds = liveTerminalIds
    }

    enum CodingKeys: String, CodingKey {
        case error, code, message, field, status, options
        case retryAfter = "retry_after", retentionDays = "retention_days"
        case promptCard = "prompt_card", liveTerminalIds = "live_terminal_ids"
    }

    /// `code` when the body has one; otherwise `error` with spaces turned into underscores
    /// ("bad request" is `.badRequest`, "not found" is `.notFound`); `error: "refused"` with no
    /// code stays `.refused`.
    public var effectiveCode: ErrorCode? {
        if let code { return code }
        guard let error else { return nil }
        return ErrorCode(wire: error.replacingOccurrences(of: " ", with: "_"))
    }
}
