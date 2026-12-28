import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

// MARK: Query and outcome types

/// `GET /v1/search` parameters (API.md section 6). All optional.
public struct SearchQuery: Sendable, Equatable {
    public var q: String?
    public var department: String?
    public var session: String?
    public var from: String?
    public var to: String?
    public var role: String?
    public var cursor: String?
    public var limit: Int?
    public init(q: String? = nil, department: String? = nil, session: String? = nil,
                from: String? = nil, to: String? = nil, role: String? = nil,
                cursor: String? = nil, limit: Int? = nil) {
        self.q = q; self.department = department; self.session = session
        self.from = from; self.to = to; self.role = role; self.cursor = cursor; self.limit = limit
    }
}

/// `GET /v1/audit` and `/v1/audit/export` filters (API.md section 7). A name given several values is
/// sent repeated ("any of").
public struct AuditFilter: Sendable, Equatable {
    public var device: [String]
    public var server: [String]
    public var department: [String]
    public var session: [String]
    public var action: [String]
    public var tier: [String]
    public var result: [String]
    public var since: String?
    public var until: String?
    public var limit: Int?
    public var cursor: String?
    public init(device: [String] = [], server: [String] = [], department: [String] = [],
                session: [String] = [], action: [String] = [], tier: [String] = [],
                result: [String] = [], since: String? = nil, until: String? = nil,
                limit: Int? = nil, cursor: String? = nil) {
        self.device = device; self.server = server; self.department = department
        self.session = session; self.action = action; self.tier = tier; self.result = result
        self.since = since; self.until = until; self.limit = limit; self.cursor = cursor
    }
}

public enum AuditExportFormat: String, Sendable { case csv, json }

/// A control write that either went through (200) or is waiting for a confirm (202).
public enum ControlOutcome: Sendable, Equatable {
    case sent(SentResponse)
    case pending(PendingActionInfo)
}

/// A department start / stop: done (200) or waiting for a confirm (202).
public enum LifecycleOutcome: Sendable, Equatable {
    case done(LifecycleResult)
    case pending(PendingActionInfo)
}

/// `POST /v1/confirm` answers with the sent or the lifecycle result, depending on the pending action.
public enum ConfirmOutcome: Sendable, Equatable {
    case sent(SentResponse)
    case done(LifecycleResult)
}

// MARK: Client

/// Talks to one bridge. Requests are built explicitly: the only headers are `Accept`, `Content-Type`
/// (writes) and, when configured, `Host`. **Never `Origin` or `Sec-Fetch-*`**: the bridge refuses
/// those with 403 (API.md section 1). Cookies are off.
///
/// Rate limits (429) are not waited out: the call throws `BridgeError.rateLimited(retryAfter:)`, and
/// further calls to the same route group throw the same error at once, without touching the network,
/// until the delay has passed on the injected clock.
public actor BridgeClient {
    public let endpoint: BridgeEndpoint
    private let transport: any HTTPTransport
    private let now: @Sendable () -> Date
    private let timeout: TimeInterval
    private var blockedUntil: [String: Date] = [:]

    public init(endpoint: BridgeEndpoint,
                transport: any HTTPTransport,
                timeout: TimeInterval = 15,
                now: @escaping @Sendable () -> Date = { Date() }) {
        self.endpoint = endpoint
        self.transport = transport
        self.timeout = timeout
        self.now = now
    }

    /// Uses `session` (default: an ephemeral one with cookies off).
    public init(endpoint: BridgeEndpoint, session: URLSession? = nil, timeout: TimeInterval = 15,
                now: @escaping @Sendable () -> Date = { Date() }) {
        let s: URLSession
        if let session { s = session } else {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.httpShouldSetCookies = false
            cfg.httpCookieStorage = nil
            s = URLSession(configuration: cfg)
        }
        self.init(endpoint: endpoint, transport: s, timeout: timeout, now: now)
    }

    // MARK: Reads

    public func health() async throws -> Health { try await get("/health") }
    public func whoami() async throws -> WhoAmI { try await get("/v1/whoami") }
    public func state() async throws -> StateResponse { try await get("/v1/state") }
    public func jobs() async throws -> JobsResponse { try await get("/v1/jobs") }
    public func waiting() async throws -> WaitingResponse { try await get("/v1/waiting") }
    public func usage() async throws -> Usage { try await get("/v1/usage") }

    /// `hours` is 1 to 168; anything else throws `invalidRequest` without sending a request.
    public func usageHistory(hours: Int = 24) async throws -> UsageHistory {
        guard (1...168).contains(hours) else { throw BridgeError.invalidRequest("hours must be 1 to 168") }
        return try await get("/v1/usage/history", [("hours", String(hours))])
    }
    public func devices() async throws -> DevicesResponse { try await get("/v1/devices") }
    public func pending() async throws -> PendingList { try await get("/v1/pending") }

    public func graph(finished24h: Bool? = nil) async throws -> GraphResponse {
        try await get("/v1/graph", [("finished_24h", finished24h.map { $0 ? "1" : "0" })])
    }

    /// Message-flow events from the last hour, oldest first. `since` is epoch seconds.
    public func flow(since: Double? = nil) async throws -> FlowPage {
        try await get("/v1/flow", [("since", since.map { String($0) })])
    }

    public func kanban(project: String? = nil, department: String? = nil) async throws -> KanbanResponse {
        try await get("/v1/kanban", [("project", project), ("department", department)])
    }

    public func alerts(includeResolved: Bool? = nil, limit: Int? = nil, offset: Int? = nil) async throws -> AlertsResponse {
        try await get("/v1/alerts", [("include_resolved", includeResolved.map { $0 ? "1" : "0" }),
                                      ("limit", limit.map(String.init)), ("offset", offset.map(String.init))])
    }

    public func journal(limit: Int? = nil, offset: Int? = nil) async throws -> JournalList {
        try await get("/v1/journal", [("limit", limit.map(String.init)), ("offset", offset.map(String.init))])
    }

    /// `date` is `YYYY-MM-DD`.
    public func journalDay(_ date: String) async throws -> JournalDay {
        try await get("/v1/journal/" + Self.segment(date))
    }

    public func search(_ query: SearchQuery) async throws -> SearchResponse {
        try await get("/v1/search", [
            ("q", query.q), ("department", query.department), ("session", query.session),
            ("from", query.from), ("to", query.to), ("role", query.role),
            ("cursor", query.cursor), ("limit", query.limit.map(String.init)),
        ])
    }

    /// One page of a transcript. Pass the returned page's `beforeCursor` as `before` for older
    /// messages, or its `afterCursor` as `after` for newer ones; the cursors are on the returned
    /// `TranscriptPage`. Giving both is refused locally (the bridge would answer 400).
    public func transcript(sessionId: String, subagents: Bool? = nil, before: String? = nil,
                           after: String? = nil, limit: Int? = nil) async throws -> TranscriptPage {
        if before != nil && after != nil {
            throw BridgeError.invalidRequest("give before or after, not both")
        }
        return try await get("/v1/transcripts/" + Self.segment(sessionId), [
            ("subagents", subagents.map { $0 ? "1" : "0" }),
            ("before", before), ("after", after), ("limit", limit.map(String.init)),
        ])
    }

    public func audit(_ filter: AuditFilter = AuditFilter()) async throws -> AuditPage {
        try await get("/v1/audit", Self.auditItems(filter))
    }

    public func auditExport(format: AuditExportFormat, filter: AuditFilter = AuditFilter()) async throws -> AuditExport {
        try await get("/v1/audit/export", [("format", format.rawValue)] + Self.auditItems(filter))
    }

    // MARK: Writes (read-write mode only; in read-only mode the bridge answers 404)

    public func inputText(terminalId: String, text: String) async throws -> ControlOutcome {
        try await control("/v1/input/text", InputTextRequest(terminalId: terminalId, text: text))
    }

    public func inputKeys(terminalId: String, keys: [String]) async throws -> ControlOutcome {
        try await control("/v1/input/keys", InputKeysRequest(terminalId: terminalId, keys: keys))
    }

    public func approve(terminalId: String, option: String, promptHash: String) async throws -> ControlOutcome {
        try await control("/v1/approve", ApproveRequest(terminalId: terminalId, option: option, promptHash: promptHash))
    }

    public func confirm(id: String, hash: String, typedName: String? = nil) async throws -> ConfirmOutcome {
        let (data, status) = try await post("/v1/confirm", ConfirmRequest(id: id, hash: hash, typedName: typedName))
        _ = status
        if let probe = try? JSONDecoder().decode([String: JSONValue].self, from: data), probe["done"] != nil {
            return .done(try decode(LifecycleResult.self, data))
        }
        return .sent(try decode(SentResponse.self, data))
    }

    /// Cancels a pending action (`POST /v1/pending/<id>/cancel`, body `{"hash": ...}`).
    ///
    /// The app treats 200, 404 (`no_such_pending`) and 410 (`expired`) all as "closed": the pending is
    /// gone either way. 409 (`hash_mismatch`) is a bug in the app. Errors are thrown as `BridgeError.http`
    /// with the decoded `ErrorBody`.
    public func cancelPending(id: String, hash: String) async throws -> PendingCancelResult {
        let (data, _) = try await post("/v1/pending/" + Self.segment(id) + "/cancel", PendingCancelRequest(hash: hash))
        return try decode(PendingCancelResult.self, data)
    }

    public func startDepartment(_ id: String) async throws -> LifecycleOutcome {
        try await lifecycle("/v1/departments/" + Self.segment(id) + "/start")
    }

    public func stopDepartment(_ id: String) async throws -> LifecycleOutcome {
        try await lifecycle("/v1/departments/" + Self.segment(id) + "/stop")
    }

    /// Sends the fixed prompt `/exit` to that agent pane (tier 2, or 3T).
    public func stopSession(terminalId: String) async throws -> ControlOutcome {
        let (data, status) = try await post("/v1/sessions/" + Self.segment(terminalId) + "/stop", nil as Empty?)
        return try controlOutcome(data, status)
    }

    public func answerWaiting(id: String, answer: String, tellSession: Bool = false,
                              expectedStatus: String = "open") async throws -> WaitingAnswerResponse {
        let (data, _) = try await post("/v1/waiting/" + Self.segment(id) + "/answer",
                                       WaitingAnswerRequest(answer: answer, tellSession: tellSession, expectedStatus: expectedStatus))
        return try decode(WaitingAnswerResponse.self, data)
    }

    /// Read-write mode only; in read-only mode the bridge answers 404 (thrown as `.http`, like `ackAlert`).
    public func markWaitingSeen(id: String) async throws -> WaitingSeenResult {
        let (data, _) = try await post("/v1/waiting/" + Self.segment(id) + "/seen", nil as Empty?)
        return try decode(WaitingSeenResult.self, data)
    }

    public func ackAlert(_ id: String) async throws -> AckResponse {
        let (data, _) = try await post("/v1/alerts/" + Self.segment(id) + "/ack", nil as Empty?)
        return try decode(AckResponse.self, data)
    }

    // MARK: Request building (internal, so tests can inspect the exact request)

    private struct Empty: Encodable {}

    /// Builds a request with only the headers this client allows.
    func makeRequest(method: String, path: String, query: [(String, String?)] = [], body: Data? = nil) throws -> URLRequest {
        let base = endpoint.baseURL.absoluteString
        let trimmed = base.hasSuffix("/") ? String(base.dropLast()) : base
        let pairs = query.compactMap { name, value in value.map { (name, $0) } }
        var text = trimmed + path
        if !pairs.isEmpty {
            text += "?" + pairs.map { Self.encodeQuery($0.0) + "=" + Self.encodeQuery($0.1) }.joined(separator: "&")
        }
        guard let url = URL(string: text) else { throw BridgeError.invalidRequest("bad URL: \(text)") }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        req.httpMethod = method
        req.httpShouldHandleCookies = false
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        if let host = endpoint.hostName { req.setValue(host, forHTTPHeaderField: "Host") }
        if method != "GET" {
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = body ?? Data()
        }
        return req
    }

    // MARK: Plumbing

    private func get<T: Decodable & Sendable>(_ path: String, _ query: [(String, String?)] = []) async throws -> T {
        let req = try makeRequest(method: "GET", path: path, query: query)
        let (data, _) = try await perform(req, group: Self.group(method: "GET", path: path))
        return try decode(T.self, data)
    }

    private func post<B: Encodable>(_ path: String, _ body: B?) async throws -> (Data, Int) {
        var payload: Data? = nil
        if let body {
            let enc = JSONEncoder()
            enc.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
            payload = try enc.encode(body)
        } else {
            payload = Data("{}".utf8)
        }
        let req = try makeRequest(method: "POST", path: path, body: payload)
        return try await perform(req, group: Self.group(method: "POST", path: path))
    }

    private func control<B: Encodable>(_ path: String, _ body: B) async throws -> ControlOutcome {
        let (data, status) = try await post(path, body)
        return try controlOutcome(data, status)
    }

    private func controlOutcome(_ data: Data, _ status: Int) throws -> ControlOutcome {
        if status == 202 { return .pending(try decode(PendingEnvelope.self, data).pending) }
        return .sent(try decode(SentResponse.self, data))
    }

    private func lifecycle(_ path: String) async throws -> LifecycleOutcome {
        let (data, status) = try await post(path, nil as Empty?)
        if status == 202 { return .pending(try decode(PendingEnvelope.self, data).pending) }
        return .done(try decode(LifecycleResult.self, data))
    }

    private func perform(_ request: URLRequest, group: String) async throws -> (Data, Int) {
        if let until = blockedUntil[group] {
            let wait = until.timeIntervalSince(now())
            if wait > 0 { throw BridgeError.rateLimited(retryAfter: wait, body: nil) }
            blockedUntil[group] = nil
        }
        let data: Data
        let response: HTTPURLResponse
        do {
            (data, response) = try await transport.send(request)
        } catch let e as BridgeError {
            throw e
        } catch {
            throw BridgeError.transport(String(describing: error))
        }
        let status = response.statusCode
        if (200..<300).contains(status) { return (data, status) }
        let body = data.isEmpty ? nil : try? JSONDecoder().decode(ErrorBody.self, from: data)
        if status == 429 {
            let delay = Self.retryAfter(header: response.value(forHTTPHeaderField: "Retry-After"), body: body)
            blockedUntil[group] = now().addingTimeInterval(delay)
            throw BridgeError.rateLimited(retryAfter: delay, body: body)
        }
        throw BridgeError.http(status: status, body: body)
    }

    private func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
        do { return try JSONDecoder().decode(type, from: data) }
        catch { throw BridgeError.decoding("\(type): \(error)") }
    }

    // MARK: Static helpers

    /// Header (whole seconds) first, then the body's `retry_after`, else 1 second.
    static func retryAfter(header: String?, body: ErrorBody?) -> TimeInterval {
        if let header, let s = Double(header.trimmingCharacters(in: .whitespaces)), s >= 0 { return max(s, 0) }
        if let s = body?.retryAfter, s >= 0 { return s }
        return 1
    }

    /// Search, transcripts and control have their own limits, so a 429 only pauses its own group.
    static func group(method: String, path: String) -> String {
        if path.hasPrefix("/v1/search") { return "search" }
        if path.hasPrefix("/v1/transcripts") { return "transcripts" }
        if method != "GET" { return "control" }
        return "read"
    }

    static func auditItems(_ f: AuditFilter) -> [(String, String?)] {
        var items: [(String, String?)] = []
        for (name, values) in [("device", f.device), ("server", f.server), ("department", f.department),
                               ("session", f.session), ("action", f.action), ("tier", f.tier),
                               ("result", f.result)] {
            for v in values { items.append((name, v)) }
        }
        items.append(("since", f.since)); items.append(("until", f.until))
        items.append(("limit", f.limit.map(String.init))); items.append(("cursor", f.cursor))
        return items
    }

    private static let unreserved = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")

    static func encodeQuery(_ s: String) -> String { s.addingPercentEncoding(withAllowedCharacters: unreserved) ?? s }
    static func segment(_ s: String) -> String { s.addingPercentEncoding(withAllowedCharacters: unreserved) ?? s }
}
