import Foundation

// Every enum below decodes an unrecognised value to `.unknown(String)`.
// `wire` is the exact string the bridge uses.

/// Derived session state (`Session.state`, `Department.state`).
public enum AgentState: WireEnum {
    case gone, blockedApproval, waiting, stalled, working, done, idle
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "gone": self = .gone
        case "blocked_approval": self = .blockedApproval
        case "waiting": self = .waiting
        case "stalled": self = .stalled
        case "working": self = .working
        case "done": self = .done
        case "idle": self = .idle
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .gone: "gone"
        case .blockedApproval: "blocked_approval"
        case .waiting: "waiting"
        case .stalled: "stalled"
        case .working: "working"
        case .done: "done"
        case .idle: "idle"
        case .unknown(let s): s
        }
    }
}

/// herdr's own status. Note the wire value "unknown" is a real herdr value and
/// decodes to `.unknown("unknown")`.
public enum HerdrStatus: WireEnum {
    case idle, working, blocked, done
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "idle": self = .idle
        case "working": self = .working
        case "blocked": self = .blocked
        case "done": self = .done
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .idle: "idle"
        case .working: "working"
        case .blocked: "blocked"
        case .done: "done"
        case .unknown(let s): s
        }
    }
}

public enum PromptKind: WireEnum {
    case permission, question
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "permission": self = .permission
        case "question": self = .question
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .permission: "permission"
        case .question: "question"
        case .unknown(let s): s
        }
    }
}

public enum PeerStatus: WireEnum {
    case up, unreachable, down, asleep
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "up": self = .up
        case "unreachable": self = .unreachable
        case "down": self = .down
        case "asleep": self = .asleep
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .up: "up"
        case .unreachable: "unreachable"
        case .down: "down"
        case .asleep: "asleep"
        case .unknown(let s): s
        }
    }
}

public enum JobKind: WireEnum {
    case systemd, launchd, sessionCron
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "systemd": self = .systemd
        case "launchd": self = .launchd
        case "session-cron": self = .sessionCron
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .systemd: "systemd"
        case .launchd: "launchd"
        case .sessionCron: "session-cron"
        case .unknown(let s): s
        }
    }
}

/// Job status and fire status. `pending` only appears on fires.
public enum JobStatus: WireEnum {
    case ok, running, late, missed, failed, pending
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "ok": self = .ok
        case "running": self = .running
        case "late": self = .late
        case "missed": self = .missed
        case "failed": self = .failed
        case "pending": self = .pending
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .ok: "ok"
        case .running: "running"
        case .late: "late"
        case .missed: "missed"
        case .failed: "failed"
        case .pending: "pending"
        case .unknown(let s): s
        }
    }
}

public enum WaitingKind: WireEnum {
    case question, decision, approval, fyi
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "question": self = .question
        case "decision": self = .decision
        case "approval": self = .approval
        case "fyi": self = .fyi
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .question: "question"
        case .decision: "decision"
        case .approval: "approval"
        case .fyi: "fyi"
        case .unknown(let s): s
        }
    }
}

public enum WaitingStatus: WireEnum {
    case open, answered
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "open": self = .open
        case "answered": self = .answered
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .open: "open"
        case .answered: "answered"
        case .unknown(let s): s
        }
    }
}

public enum UsageState: WireEnum {
    case ok, stale, noSource
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "ok": self = .ok
        case "stale": self = .stale
        case "no_source": self = .noSource
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .ok: "ok"
        case .stale: "stale"
        case .noSource: "no_source"
        case .unknown(let s): s
        }
    }
}

public enum UsageFloor: WireEnum {
    case weekly, fiveHour
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "weekly": self = .weekly
        case "five_hour": self = .fiveHour
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .weekly: "weekly"
        case .fiveHour: "five_hour"
        case .unknown(let s): s
        }
    }
}

public enum AlertSeverity: WireEnum {
    case urgent, normal
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "urgent": self = .urgent
        case "normal": self = .normal
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .urgent: "urgent"
        case .normal: "normal"
        case .unknown(let s): s
        }
    }
}

public enum GraphNodeKind: WireEnum {
    case coordinator, department, session, engineer, subagent, job, server
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "coordinator": self = .coordinator
        case "department": self = .department
        case "session": self = .session
        case "engineer": self = .engineer
        case "subagent": self = .subagent
        case "job": self = .job
        case "server": self = .server
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .coordinator: "coordinator"
        case .department: "department"
        case .session: "session"
        case .engineer: "engineer"
        case .subagent: "subagent"
        case .job: "job"
        case .server: "server"
        case .unknown(let s): s
        }
    }
}

public enum GraphEdgeKind: WireEnum {
    case started, reportsTo, jobFired, runsOn, canRouteTo, hasSession
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "started": self = .started
        case "reports_to": self = .reportsTo
        case "job_fired": self = .jobFired
        case "runs_on": self = .runsOn
        case "can_route_to": self = .canRouteTo
        case "has_session": self = .hasSession
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .started: "started"
        case .reportsTo: "reports_to"
        case .jobFired: "job_fired"
        case .runsOn: "runs_on"
        case .canRouteTo: "can_route_to"
        case .hasSession: "has_session"
        case .unknown(let s): s
        }
    }
}

public enum EdgeSource: WireEnum {
    case herdr, ps, transcript, launchd, systemd, spawns, fixed
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "herdr": self = .herdr
        case "ps": self = .ps
        case "transcript": self = .transcript
        case "launchd": self = .launchd
        case "systemd": self = .systemd
        case "spawns": self = .spawns
        case "fixed": self = .fixed
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .herdr: "herdr"
        case .ps: "ps"
        case .transcript: "transcript"
        case .launchd: "launchd"
        case .systemd: "systemd"
        case .spawns: "spawns"
        case .fixed: "fixed"
        case .unknown(let s): s
        }
    }
}

public enum EdgeConfidence: WireEnum {
    case reliable, heuristic
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "reliable": self = .reliable
        case "heuristic": self = .heuristic
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .reliable: "reliable"
        case .heuristic: "heuristic"
        case .unknown(let s): s
        }
    }
}

/// Engineer node state. The wire value "unknown" decodes to `.unknown("unknown")`.
public enum EngineerState: WireEnum {
    case running, finished
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "running": self = .running
        case "finished": self = .finished
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .running: "running"
        case .finished: "finished"
        case .unknown(let s): s
        }
    }
}

public enum StreamMode: WireEnum {
    case observe, fallback
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "observe": self = .observe
        case "fallback": self = .fallback
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .observe: "observe"
        case .fallback: "fallback"
        case .unknown(let s): s
        }
    }
}

public enum MessageRole: WireEnum {
    case user, assistant
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "user": self = .user
        case "assistant": self = .assistant
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .user: "user"
        case .assistant: "assistant"
        case .unknown(let s): s
        }
    }
}

/// Control tier. The wire values are the strings "1", "2", "3", "3T".
public enum Tier: WireEnum {
    case one, two, three, threeT
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "1": self = .one
        case "2": self = .two
        case "3": self = .three
        case "3T": self = .threeT
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .one: "1"
        case .two: "2"
        case .three: "3"
        case .threeT: "3T"
        case .unknown(let s): s
        }
    }
}

public enum PendingAction: WireEnum {
    case text, keys, approve, departmentStart, departmentStop, sessionStop
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "text": self = .text
        case "keys": self = .keys
        case "approve": self = .approve
        case "department_start": self = .departmentStart
        case "department_stop": self = .departmentStop
        case "session_stop": self = .sessionStop
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .text: "text"
        case .keys: "keys"
        case .approve: "approve"
        case .departmentStart: "department_start"
        case .departmentStop: "department_stop"
        case .sessionStop: "session_stop"
        case .unknown(let s): s
        }
    }
}

public enum KanbanColumnName: WireEnum {
    case briefWritten, running, waitingOnOwner, done, committedOrPushed
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "Brief written": self = .briefWritten
        case "Running": self = .running
        case "Waiting on you": self = .waitingOnOwner
        case "Done": self = .done
        case "Committed or pushed": self = .committedOrPushed
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .briefWritten: "Brief written"
        case .running: "Running"
        case .waitingOnOwner: "Waiting on you"
        case .done: "Done"
        case .committedOrPushed: "Committed or pushed"
        case .unknown(let s): s
        }
    }
}

/// Every error / refusal code in API.md (HTTP `error` strings with spaces use underscores,
/// e.g. "bad request" -> `.badRequest`; see `ErrorBody.effectiveCode`), the control, lifecycle and
/// waiting `code`s, and the stream `error.code`s.
public enum ErrorCode: WireEnum {
    // HTTP-level `error` strings
    case forbidden, badRequest, notFound, methodNotAllowed, notOpen, olderThanRetention
    case rateLimited, bodyTooLarge, uriTooLong, internalError, unavailable, refused
    // control (section 5)
    case secretText, useApprove, unparseablePrompt, promptChanged, unknownOption
    case unknownPane, unknownDepartment, agentBlocked, agentBusy, notAgent, notBlocked
    case notTier1, otherDepartment, noSuchPending, expired, hashMismatch, typedNameWrong
    case tooEarly, stateChanged, paneGone, herdrRefused, herdrUnavailable, tooManyPending
    // lifecycle (section 9)
    case recipeFailed, recipeTimeout, wrongServer, noRecipe, recipeNotArgv, recipeRefused
    case noFolder, paused, duplicate, busy
    // waiting answer (section 8)
    case badId, badAnswer, changed, symlink, notRegularFile, outsideFolder, duplicateId
    case malformed, tooLarge, notAnOption
    case noSession, otherServer, badSession, shellPane, sensitivePane, needsConfirmation
    // request-refused audit codes
    case hostNotAllowed, browserOrigin
    // stream `error.code`
    case badOp, unknownOp, unknownTerminal, terminalGone  // bad_request / not_open are shared
    case tooManyStreams, deviceBusy, serverBusy, tooManySockets
    case unknown(String)

    public init(wire: String) {
        if let c = ErrorCode.table[wire] { self = c } else { self = .unknown(wire) }
    }

    private static let pairs: [(String, ErrorCode)] = [
        ("forbidden", .forbidden), ("bad_request", .badRequest), ("not_found", .notFound),
        ("method_not_allowed", .methodNotAllowed), ("not_open", .notOpen),
        ("older_than_retention", .olderThanRetention), ("rate_limited", .rateLimited),
        ("body_too_large", .bodyTooLarge), ("uri_too_long", .uriTooLong),
        ("internal", .internalError), ("unavailable", .unavailable), ("refused", .refused),
        ("secret_text", .secretText), ("use_approve", .useApprove),
        ("unparseable_prompt", .unparseablePrompt), ("prompt_changed", .promptChanged),
        ("unknown_option", .unknownOption), ("unknown_pane", .unknownPane),
        ("unknown_department", .unknownDepartment), ("agent_blocked", .agentBlocked),
        ("agent_busy", .agentBusy), ("not_agent", .notAgent), ("not_blocked", .notBlocked),
        ("not_tier1", .notTier1), ("other_department", .otherDepartment),
        ("no_such_pending", .noSuchPending), ("expired", .expired),
        ("hash_mismatch", .hashMismatch), ("typed_name_wrong", .typedNameWrong),
        ("too_early", .tooEarly), ("state_changed", .stateChanged), ("pane_gone", .paneGone),
        ("herdr_refused", .herdrRefused), ("herdr_unavailable", .herdrUnavailable),
        ("too_many_pending", .tooManyPending),
        ("recipe_failed", .recipeFailed), ("recipe_timeout", .recipeTimeout),
        ("wrong_server", .wrongServer), ("no_recipe", .noRecipe),
        ("recipe_not_argv", .recipeNotArgv), ("recipe_refused", .recipeRefused),
        ("no_folder", .noFolder), ("paused", .paused), ("duplicate", .duplicate), ("busy", .busy),
        ("bad_id", .badId), ("bad_answer", .badAnswer), ("changed", .changed),
        ("symlink", .symlink), ("not_regular_file", .notRegularFile),
        ("outside_folder", .outsideFolder), ("duplicate_id", .duplicateId),
        ("malformed", .malformed), ("too_large", .tooLarge), ("not_an_option", .notAnOption),
        ("no_session", .noSession), ("other_server", .otherServer), ("bad_session", .badSession),
        ("shell_pane", .shellPane), ("sensitive_pane", .sensitivePane),
        ("needs_confirmation", .needsConfirmation),
        ("host_not_allowed", .hostNotAllowed), ("browser_origin", .browserOrigin),
        ("bad_op", .badOp), ("unknown_op", .unknownOp), ("unknown_terminal", .unknownTerminal),
        ("terminal_gone", .terminalGone), ("too_many_streams", .tooManyStreams),
        ("device_busy", .deviceBusy), ("server_busy", .serverBusy),
        ("too_many_sockets", .tooManySockets),
    ]
    private static let table: [String: ErrorCode] = Dictionary(uniqueKeysWithValues: pairs)
    private static let reverse: [ErrorCode: String] = {
        var r: [ErrorCode: String] = [:]
        for (k, v) in pairs { r[v] = k }
        return r
    }()

    public var wire: String {
        if case .unknown(let s) = self { return s }
        return ErrorCode.reverse[self] ?? "unknown"
    }
}
