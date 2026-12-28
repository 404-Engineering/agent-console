import Foundation
import AgentConsoleKit

/// The writes the control screens make (MB3b), and the audit export (a logged read). Every call names
/// the server it goes to. The live version goes to the configured bridges' `BridgeClient`s, which
/// send no `Origin` or `Sec-Fetch-*` header. Previews use `.preview` (canned answers, no network);
/// tests use the live version over a `URLProtocol` mock.
nonisolated struct BridgeWrites: Sendable {
    var inputText: @Sendable (_ server: String, _ terminalId: String, _ text: String) async throws -> ControlOutcome
    var inputKeys: @Sendable (_ server: String, _ terminalId: String, _ keys: [String]) async throws -> ControlOutcome
    var approve: @Sendable (_ server: String, _ terminalId: String, _ option: String, _ promptHash: String) async throws -> ControlOutcome
    var confirm: @Sendable (_ server: String, _ id: String, _ hash: String, _ typedName: String?) async throws -> ConfirmOutcome
    /// `POST /v1/pending/<id>/cancel`: ends an open pending at once (the confirm sheet's Cancel).
    var cancelPending: @Sendable (_ server: String, _ id: String, _ hash: String) async throws -> PendingCancelResult
    var answer: @Sendable (_ server: String, _ id: String, _ answer: String, _ tellSession: Bool) async throws -> WaitingAnswerResponse
    var markSeen: @Sendable (_ server: String, _ id: String) async throws -> WaitingSeenResult
    /// `GET /v1/audit/export?format=json`: the bridge writes an `audit_export` line first.
    var auditExport: @Sendable (_ server: String, _ filter: AuditFilter) async throws -> AuditExport

    static func live(_ clients: [String: BridgeClient]) -> BridgeWrites {
        let client: @Sendable (String) throws -> BridgeClient = { s in
            guard let c = clients[s] else { throw BridgeError.invalidRequest("\(s) is not configured.") }
            return c
        }
        return BridgeWrites(
            inputText: { try await client($0).inputText(terminalId: $1, text: $2) },
            inputKeys: { try await client($0).inputKeys(terminalId: $1, keys: $2) },
            approve: { try await client($0).approve(terminalId: $1, option: $2, promptHash: $3) },
            confirm: { try await client($0).confirm(id: $1, hash: $2, typedName: $3) },
            cancelPending: { try await client($0).cancelPending(id: $1, hash: $2) },
            answer: { try await client($0).answerWaiting(id: $1, answer: $2, tellSession: $3) },
            markSeen: { try await client($0).markWaitingSeen(id: $1) },
            auditExport: { try await client($0).auditExport(format: .json, filter: $1) }
        )
    }
}
