import Foundation

// Message-flow events (API.md: `flow` stream message and `GET /v1/flow`, FL1). An event holds no text:
// only graph node ids (plus `owner`, who is not a graph node), a kind, a source and a time.

public enum FlowKind: WireEnum {
    case spawn, input, waitingNew, waitingAnswer, jobFire
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "spawn": self = .spawn
        case "input": self = .input
        case "waiting_new": self = .waitingNew
        case "waiting_answer": self = .waitingAnswer
        case "job_fire": self = .jobFire
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .spawn: "spawn"
        case .input: "input"
        case .waitingNew: "waiting_new"
        case .waitingAnswer: "waiting_answer"
        case .jobFire: "job_fire"
        case .unknown(let s): s
        }
    }
}

public struct FlowEvent: Codable, Sendable, Equatable {
    public var id: String
    /// Epoch seconds.
    public var at: Double
    public var from: String
    public var to: String
    public var kind: FlowKind
    public var source: String

    public init(id: String, at: Double, from: String, to: String, kind: FlowKind, source: String) {
        self.id = id; self.at = at; self.from = from; self.to = to; self.kind = kind; self.source = source
    }

    enum CodingKeys: String, CodingKey { case id, at, from, to, kind, source }
}

/// `GET /v1/flow?since=<epoch>`: the last hour of events, oldest first.
public struct FlowPage: Codable, Sendable, Equatable {
    public var generatedAt: Double
    public var since: Double?
    public var total: Int?
    public var events: [FlowEvent]

    public init(generatedAt: Double, since: Double? = nil, total: Int? = nil, events: [FlowEvent]) {
        self.generatedAt = generatedAt; self.since = since; self.total = total; self.events = events
    }

    enum CodingKeys: String, CodingKey {
        case since, total, events
        case generatedAt = "generated_at"
    }
}
