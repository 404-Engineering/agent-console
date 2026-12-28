import Foundation
import AgentConsoleKit

/// What a read of one bridge can fail with, in the words the screens show.
nonisolated enum ReadFailure: Equatable, Sendable {
    /// 429: wait this many whole seconds (the bridge's Retry-After).
    case rateLimited(seconds: Int)
    /// 410: the transcript has nothing inside the retention window.
    case olderThanRetention(days: Int)
    case notFound
    case unavailable
    case other(String)

    static func from(_ error: Error) -> ReadFailure {
        guard let e = error as? BridgeError else { return .other(String(describing: error)) }
        switch e {
        case .rateLimited(let retryAfter, let body):
            return .rateLimited(seconds: max(1, Int((body?.retryAfter ?? retryAfter).rounded(.up))))
        case .http(let status, let body):
            switch status {
            case 410: return .olderThanRetention(days: body?.retentionDays ?? 90)
            case 404: return .notFound
            case 503: return .unavailable
            default: return .other("The bridge answered \(status).")
            }
        case .transport: return .other("The bridge could not be reached.")
        case .decoding: return .other("The bridge's answer could not be read.")
        case .invalidRequest(let m): return .other(m)
        }
    }

    var text: String {
        switch self {
        case .rateLimited(let s): "Too many requests. Try again in \(s) s."
        case .olderThanRetention(let d): "This transcript is older than \(d) days and is no longer kept."
        case .notFound: "Not found on this server."
        case .unavailable: "The bridge could not write its audit line, so it returned nothing. Try again soon."
        case .other(let m): m
        }
    }
}

/// The on-demand reads the MB3a screens make. Every call names the server it goes to. The live version
/// goes to the configured bridges' clients; previews and tests use `.preview` (canned answers).
nonisolated struct BridgeReads: Sendable {
    var servers: @Sendable () -> [String]
    var kanban: @Sendable (_ server: String) async throws -> KanbanResponse
    var journalList: @Sendable (_ server: String) async throws -> JournalList
    var journalDay: @Sendable (_ server: String, _ date: String) async throws -> JournalDay
    var search: @Sendable (_ server: String, _ query: SearchQuery) async throws -> SearchResponse
    /// Opens one page through the **logged** transcript route.
    var transcript: @Sendable (_ server: String, _ session: String, _ before: String?, _ after: String?, _ limit: Int) async throws -> TranscriptPage
    var audit: @Sendable (_ server: String, _ filter: AuditFilter) async throws -> AuditPage

    static func live(_ clients: [String: BridgeClient]) -> BridgeReads {
        let client: @Sendable (String) throws -> BridgeClient = { s in
            guard let c = clients[s] else { throw BridgeError.invalidRequest("\(s) is not configured.") }
            return c
        }
        return BridgeReads(
            servers: { clients.keys.sorted() },
            kanban: { try await client($0).kanban() },
            journalList: { try await client($0).journalList() },
            journalDay: { try await client($0).journalDay($1) },
            search: { try await client($0).search($1) },
            transcript: { try await client($0).transcript(sessionId: $1, subagents: nil, before: $2, after: $3, limit: $4) },
            audit: { try await client($0).audit($1) }
        )
    }
}

private extension BridgeClient {
    func journalList() async throws -> JournalList { try await journal(limit: 60) }
}
