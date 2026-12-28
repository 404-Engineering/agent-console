import Foundation

// WebSocket `/v1/stream` messages (API.md section 4). Every server message has `"v":1`.

public struct SnapshotMessage: Codable, Sendable, Equatable {
    public var counter: Int
    public var ts: Double
    public var server: Server
    public var workspaces: [Workspace]
    public var sessions: [Session]
    /// True when the bridge runs in read-only mode. Absent from older bridges.
    public var readOnly: Bool?
    enum CodingKeys: String, CodingKey {
        case counter, ts, server, workspaces, sessions
        case readOnly = "read_only"
    }
}

public struct ChangesMessage: Codable, Sendable, Equatable {
    public var counter: Int
    public var ts: Double
    public var sessions: [Session]
    /// Terminal ids that no longer exist.
    public var removed: [String]
    public var server: Server?
    public var workspaces: [Workspace]?
}

public struct HeartbeatMessage: Codable, Sendable, Equatable {
    public var counter: Int
    public var ts: Double
}

public struct PongMessage: Codable, Sendable, Equatable {
    public var id: String
}

public struct StreamOpenedMessage: Codable, Sendable, Equatable {
    public var terminalId: String
    public var cols: Int
    public var rows: Int
    public var mode: StreamMode
    enum CodingKeys: String, CodingKey { case cols, rows, mode; case terminalId = "terminal_id" }
}

/// A terminal frame. `bytes` is base64 on the wire and decoded to `Data` here.
public struct FrameMessage: Codable, Sendable, Equatable {
    public var terminalId: String
    public var seq: Int
    public var full: Bool
    public var cols: Int
    public var rows: Int
    public var mode: StreamMode
    public var encoding: String
    public var bytes: Data
    enum CodingKeys: String, CodingKey {
        case seq, full, cols, rows, mode, encoding, bytes
        case terminalId = "terminal_id"
    }
    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        terminalId = try c.decode(String.self, forKey: .terminalId)
        seq = try c.decode(Int.self, forKey: .seq)
        full = try c.decode(Bool.self, forKey: .full)
        cols = try c.decode(Int.self, forKey: .cols)
        rows = try c.decode(Int.self, forKey: .rows)
        mode = try c.decode(StreamMode.self, forKey: .mode)
        encoding = try c.decode(String.self, forKey: .encoding)
        let b64 = try c.decode(String.self, forKey: .bytes)
        guard let data = Data(base64Encoded: b64) else {
            throw DecodingError.dataCorruptedError(forKey: .bytes, in: c, debugDescription: "bytes is not base64")
        }
        bytes = data
    }
    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(terminalId, forKey: .terminalId)
        try c.encode(seq, forKey: .seq)
        try c.encode(full, forKey: .full)
        try c.encode(cols, forKey: .cols)
        try c.encode(rows, forKey: .rows)
        try c.encode(mode, forKey: .mode)
        try c.encode(encoding, forKey: .encoding)
        try c.encode(bytes.base64EncodedString(), forKey: .bytes)
    }
}

public struct ResyncMessage: Codable, Sendable, Equatable {
    public var terminalId: String
    enum CodingKeys: String, CodingKey { case terminalId = "terminal_id" }
}

public struct StreamModeMessage: Codable, Sendable, Equatable {
    public var terminalId: String
    public var mode: StreamMode
    public var reason: String
    enum CodingKeys: String, CodingKey { case mode, reason; case terminalId = "terminal_id" }
}

public enum StreamCloseReason: WireEnum {
    case closedByClient, terminalClosed, terminalGone
    case unknown(String)
    public init(wire: String) {
        switch wire {
        case "closed by client": self = .closedByClient
        case "terminal closed": self = .terminalClosed
        case "terminal gone": self = .terminalGone
        default: self = .unknown(wire)
        }
    }
    public var wire: String {
        switch self {
        case .closedByClient: "closed by client"
        case .terminalClosed: "terminal closed"
        case .terminalGone: "terminal gone"
        case .unknown(let s): s
        }
    }
}

public struct StreamClosedMessage: Codable, Sendable, Equatable {
    public var terminalId: String
    public var reason: StreamCloseReason
    enum CodingKeys: String, CodingKey { case reason; case terminalId = "terminal_id" }
}

public struct StreamErrorMessage: Codable, Sendable, Equatable {
    public var code: ErrorCode
    public var message: String?
    public var op: String?
    public var terminalId: String?
    enum CodingKeys: String, CodingKey { case code, message, op; case terminalId = "terminal_id" }
}

/// One server-to-client message. An unrecognised `type` decodes to `.unknown(type)`.
public enum StreamMessage: Decodable, Sendable, Equatable {
    case snapshot(SnapshotMessage)
    case changes(ChangesMessage)
    case heartbeat(HeartbeatMessage)
    case pong(PongMessage)
    case streamOpened(StreamOpenedMessage)
    case frame(FrameMessage)
    case resync(ResyncMessage)
    case streamMode(StreamModeMessage)
    case streamClosed(StreamClosedMessage)
    case error(StreamErrorMessage)
    /// Optional (FL1): a message-flow event. Live only; backfill with `BridgeClient.flow(since:)`.
    case flow(FlowEvent)
    case unknown(type: String)

    private enum TypeKey: String, CodingKey { case type }

    public init(from decoder: Decoder) throws {
        let type = try decoder.container(keyedBy: TypeKey.self).decode(String.self, forKey: .type)
        switch type {
        case "snapshot": self = .snapshot(try SnapshotMessage(from: decoder))
        case "changes": self = .changes(try ChangesMessage(from: decoder))
        case "heartbeat": self = .heartbeat(try HeartbeatMessage(from: decoder))
        case "pong": self = .pong(try PongMessage(from: decoder))
        case "stream_opened": self = .streamOpened(try StreamOpenedMessage(from: decoder))
        case "frame": self = .frame(try FrameMessage(from: decoder))
        case "resync": self = .resync(try ResyncMessage(from: decoder))
        case "stream_mode": self = .streamMode(try StreamModeMessage(from: decoder))
        case "stream_closed": self = .streamClosed(try StreamClosedMessage(from: decoder))
        case "error": self = .error(try StreamErrorMessage(from: decoder))
        case "flow": self = .flow(try FlowEvent(from: decoder))
        default: self = .unknown(type: type)
        }
    }
}

/// Client-to-server ops. There are no others.
public enum StreamOp: Encodable, Sendable, Equatable {
    case open(terminalId: String, cols: Int, rows: Int)
    case close(terminalId: String)
    case ping(id: String)
    case resnapshot

    private enum Keys: String, CodingKey { case op, terminalId = "terminal_id", cols, rows, id }

    public func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: Keys.self)
        switch self {
        case .open(let t, let cols, let rows):
            try c.encode("open", forKey: .op); try c.encode(t, forKey: .terminalId)
            try c.encode(cols, forKey: .cols); try c.encode(rows, forKey: .rows)
        case .close(let t):
            try c.encode("close", forKey: .op); try c.encode(t, forKey: .terminalId)
        case .ping(let id):
            try c.encode("ping", forKey: .op); try c.encode(id, forKey: .id)
        case .resnapshot:
            try c.encode("resnapshot", forKey: .op)
        }
    }
}
