import Foundation
import AgentConsoleKit

/// Canned writes for the "control live" previews: no network, nothing is sent anywhere.
extension BridgeWrites {
    nonisolated static func preview(now: Double) -> BridgeWrites {
        BridgeWrites(
            inputText: { _, terminalId, text in
                .sent(PreviewMB3b.decode(SentResponse.self, [
                    "sent": true, "tier": "1", "action": "text", "terminal_id": terminalId,
                    "pending_id": NSNull(), "note": "admitted to herdr's queue; watch the pane's revision"]))
            },
            inputKeys: { server, terminalId, keys in
                .pending(PreviewMB3b.pending(now: now, action: "keys", server: server, terminalId: terminalId,
                                             extra: ["keys": keys]))
            },
            approve: { server, terminalId, option, hash in
                .pending(PreviewMB3b.pending(now: now, action: "approve", server: server, terminalId: terminalId,
                                             extra: ["option": option, "prompt_hash": hash,
                                                     "prompt_text": "Bash command\n  git status --short\nDo you want to proceed?"]))
            },
            confirm: { _, id, _, _ in
                .sent(PreviewMB3b.decode(SentResponse.self, [
                    "sent": true, "tier": "2", "action": "approve", "terminal_id": "term_preview",
                    "pending_id": id, "note": "admitted to herdr's queue; watch the pane's revision"]))
            },
            cancelPending: { _, id, _ in PendingCancelResult(cancelled: true, pendingId: id) },
            answer: { _, id, answer, _ in
                PreviewMB3b.decode(WaitingAnswerResponse.self, [
                    "answered": true, "tell": NSNull(),
                    "item": ["id": id, "status": "answered", "kind": "decision", "from": "workshop",
                             "session": NSNull(), "created": now - 3600, "options": ["A", "B"],
                             "free_text": false, "answer": answer, "answered_at": "2026-12-19T10:00:00-05:00",
                             "answered_by": "Mac"]])
            },
            markSeen: { _, _ in WaitingSeenResult(seen: true, already: false, seenAt: now, seenBy: "Mac") },
            auditExport: { server, _ in
                let page = PreviewMB3a.audit(server: server, now: now)
                return PreviewMB3b.decode(AuditExport.self, [
                    "format": "json", "row_count": page.rows.count, "truncated": false, "max_rows": 10000,
                    "malformed_skipped": 0, "server_id": server.lowercased(),
                    "rows": page.rows.map { row in row.raw.mapValues(PreviewMB3b.plain) }])
            }
        )
    }
}

/// Says yes without asking. Previews only.
struct PreviewAuthenticator: Authenticator {
    func authenticate(reason: String) async -> AuthResult { .success }
}

nonisolated enum PreviewMB3b {
    static func decode<T: Decodable>(_ type: T.Type, _ object: Any) -> T {
        let data = try! JSONSerialization.data(withJSONObject: object)
        return try! JSONDecoder().decode(type, from: data)
    }

    static func pending(now: Double, action: String, server: String, terminalId: String,
                        extra: [String: Any]) -> PendingActionInfo {
        var o: [String: Any] = [
            "id": "pnd_preview_\(action)", "hash": String(repeating: "a", count: 64), "tier": "2",
            "action": action, "server_id": server.lowercased(), "terminal_id": terminalId,
            "created_at": now, "expires_at": now + 60, "confirm_not_before": now,
            "typed_name_required": false, "department_id": "workshop", "workspace_label": "workshop"]
        for (k, v) in extra { o[k] = v }
        return decode(PendingEnvelope.self, ["pending": o]).pending
    }

    /// JSONValue back to a JSONSerialization object.
    static func plain(_ v: JSONValue) -> Any {
        switch v {
        case .null: NSNull()
        case .bool(let b): b
        case .number(let n): n
        case .string(let s): s
        case .array(let a): a.map(plain)
        case .object(let o): o.mapValues(plain)
        }
    }
}
