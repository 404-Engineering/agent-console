import XCTest
@testable import AgentConsoleKit

/// SK1f: decode the bridge's REAL JSON (Fixtures/real/, written by tools/dump_contract_fixtures.py
/// from the running app with a fake herdr), not the examples in API.md.
final class RealContractTests: XCTestCase {
    func data(_ name: String) throws -> Data {
        let url = try XCTUnwrap(
            Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures/real"),
            "missing real fixture \(name)")
        return try Data(contentsOf: url)
    }

    func decode<T: Decodable>(_ type: T.Type, _ name: String) throws -> T {
        do { return try JSONDecoder().decode(T.self, from: data(name)) }
        catch { XCTFail("\(name) as \(T.self): \(error)"); throw error }
    }

    // MARK: every file decodes with the model the Kit uses for that route

    func testEveryReadRouteDecodes() throws {
        _ = try decode(Health.self, "health")
        _ = try decode(WhoAmI.self, "whoami")
        _ = try decode(JobsResponse.self, "jobs")
        _ = try decode(WaitingResponse.self, "waiting")
        _ = try decode(Usage.self, "usage")
        _ = try decode(Usage.self, "usage_at_floor")
        _ = try decode(GraphResponse.self, "graph")
        _ = try decode(KanbanResponse.self, "kanban")
        _ = try decode(AlertsResponse.self, "alerts")
        _ = try decode(JournalList.self, "journal_list")
        _ = try decode(JournalDay.self, "journal_day")
        _ = try decode(DevicesResponse.self, "devices")
        _ = try decode(AuditPage.self, "audit")
        _ = try decode(AuditExport.self, "audit_export_json")
        _ = try decode(SearchResponse.self, "search")
        _ = try decode(TranscriptPage.self, "transcript")
        _ = try decode(PendingList.self, "pending_list")
        _ = try decode(FlowPage.self, "flow")
    }

    func testStateWithSessionsAndPrompt() throws {
        let s = try decode(StateResponse.self, "state")
        XCTAssertEqual(s.server.id, "linux")
        XCTAssertFalse(s.sessions.isEmpty)
        XCTAssertFalse(s.workspaces.isEmpty)
        XCTAssertTrue(s.sessions.allSatisfy { $0.serverId == "linux" })
        let blocked = try XCTUnwrap(s.sessions.first { $0.promptCard != nil })
        XCTAssertEqual(blocked.promptCard?.promptHash.count, 64)
        XCTAssertFalse(blocked.promptCard?.options.isEmpty ?? true)
    }

    func testControlAnswers() throws {
        let sent = try decode(SentResponse.self, "sent_text")
        XCTAssertTrue(sent.sent)
        _ = try decode(SentResponse.self, "confirm_sent")
        for name in ["pending_approve", "pending_keys", "pending_lifecycle_start", "pending_lifecycle_stop"] {
            let p = try decode(PendingEnvelope.self, name)
            XCTAssertFalse(p.pending.id.isEmpty, name)
        }
        _ = try decode(LifecycleResult.self, "lifecycle_done")
        _ = try decode(WaitingAnswerResponse.self, "waiting_answer")
        let ack = try decode(AckResponse.self, "alert_ack")
        XCTAssertTrue(ack.acknowledged)
    }

    /// SK4: the new waiting fields and usage history, from the real bridge.
    func testWaitingSeenAndUsageHistory() throws {
        let w = try decode(WaitingResponse.self, "waiting")
        let item = try XCTUnwrap(w.items.first)
        XCTAssertEqual(item.recommended, "A")
        XCTAssertTrue(item.isSeen)
        XCTAssertNotNil(item.seenAt)
        XCTAssertEqual(item.seenBy, "Mac")
        XCTAssertEqual(item.optionList.map(\.recommended), [true, false])
        let seen = try decode(WaitingSeenResult.self, "waiting_seen")
        XCTAssertTrue(seen.seen)
        XCTAssertFalse(seen.already)
        XCTAssertNotNil(seen.seenAt)
        XCTAssertEqual(seen.seenBy, "Mac")
        let h = try decode(UsageHistory.self, "usage_history")
        XCTAssertEqual(h.hours, 24)
        XCTAssertFalse(h.readings.isEmpty)
        XCTAssertEqual(h.events.map(\.kind), [.floorReached, .pauseSet])
        XCTAssertEqual(h.events[0].floor, "five_hour")
        XCTAssertNil(h.events[1].floor)
        XCTAssertEqual(h.skippedLines, 0)
    }

    func testErrorBodies() throws {
        let expected: [String: ErrorCode] = [
            "error_bad_request": .badRequest, "error_forbidden": .forbidden,
            "error_not_found": .notFound, "error_method_not_allowed": .methodNotAllowed,
            "error_not_open": .notOpen, "error_older_than_retention": .olderThanRetention,
            "error_rate_limited_search": .rateLimited, "error_rate_limited_control": .rateLimited,
            "error_prompt_changed": .promptChanged, "error_use_approve": .useApprove,
            "error_secret_text": .secretText, "error_agent_busy": .agentBusy,
            "error_unknown_pane": .unknownPane, "error_no_such_pending": .noSuchPending,
        ]
        for (name, code) in expected {
            let e = try decode(ErrorBody.self, name)
            XCTAssertEqual(e.effectiveCode, code, name)
        }
    }

    /// SK1g: the control 429 fixture now carries `retry_after` (CR1); the model reads it as `retryAfter`.
    func testControlRateLimitRetryAfter() throws {
        let e = try decode(ErrorBody.self, "error_rate_limited_control")
        XCTAssertEqual(e.retryAfter, 60)
        XCTAssertEqual(e.effectiveCode, .rateLimited)
    }

    // MARK: stream

    func testStreamMessages() throws {
        let decoder = JSONDecoder()
        func msg(_ name: String) throws -> StreamMessage {
            try decoder.decode(StreamMessage.self, from: data(name))
        }
        guard case .snapshot(let snap) = try msg("stream_snapshot") else { return XCTFail("snapshot") }
        XCTAssertEqual(snap.server.id, "linux")
        XCTAssertFalse(snap.sessions.isEmpty)
        XCTAssertTrue(snap.sessions.allSatisfy { $0.serverId == "linux" })
        guard case .changes(let ch) = try msg("stream_changes") else { return XCTFail("changes") }
        XCTAssertFalse(ch.sessions.isEmpty)
        guard case .heartbeat = try msg("stream_heartbeat") else { return XCTFail("heartbeat") }
        guard case .pong = try msg("stream_pong") else { return XCTFail("pong") }
        guard case .streamOpened = try msg("stream_opened") else { return XCTFail("opened") }
        guard case .frame(let frame) = try msg("stream_frame") else { return XCTFail("frame") }
        XCTAssertFalse(frame.bytes.isEmpty)
        guard case .streamClosed = try msg("stream_closed") else { return XCTFail("closed") }
        guard case .error = try msg("stream_error") else { return XCTFail("error") }
        guard case .flow = try msg("stream_flow") else { return XCTFail("flow") }
    }

    // MARK: no enum falls back to .unknown(...) on a value the real bridge sends

    /// Every `.unknown(payload)` found by reflection, other than the wire value "unknown" itself.
    func unknownCases(_ value: Any, path: String = "") -> [String] {
        let m = Mirror(reflecting: value)
        var out: [String] = []
        if m.displayStyle == .enum, let child = m.children.first, child.label == "unknown",
           let payload = child.value as? String, payload != "unknown" {
            out.append("\(path) = unknown(\(payload))")
        }
        for c in m.children {
            out += unknownCases(c.value, path: path + "/" + (c.label ?? "?"))
        }
        return out
    }

    // SK7b
    func testReadOnlyFreeTextAndCancelDecodeFromRealJSON() throws {
        guard case .snapshot(let snap) = try decode(StreamMessage.self, "stream_snapshot") else {
            return XCTFail("expected snapshot")
        }
        XCTAssertEqual(snap.readOnly, true)
        let w = try decode(WaitingResponse.self, "waiting")
        let item = try XCTUnwrap(w.items.first)
        XCTAssertEqual(item.freeText, false)
        XCTAssertFalse(item.takesTypedAnswer)
        _ = try decode(WaitingAnswerResponse.self, "waiting_answer")
        let c = try decode(PendingCancelResult.self, "pending_cancel")
        XCTAssertTrue(c.cancelled)
        XCTAssertFalse(c.pendingId.isEmpty)
    }

    func testNoUnknownEnumValuesInRealJSON() throws {
        var found: [String] = []
        func check<T: Decodable>(_ t: T.Type, _ name: String) throws {
            found += unknownCases(try decode(t, name), path: name)
        }
        try check(StateResponse.self, "state")
        try check(JobsResponse.self, "jobs")
        try check(WaitingResponse.self, "waiting")
        try check(Usage.self, "usage")
        try check(Usage.self, "usage_at_floor")
        try check(UsageHistory.self, "usage_history")
        try check(GraphResponse.self, "graph")
        try check(KanbanResponse.self, "kanban")
        try check(AlertsResponse.self, "alerts")
        try check(SearchResponse.self, "search")
        try check(TranscriptPage.self, "transcript")
        try check(PendingList.self, "pending_list")
        for n in ["pending_approve", "pending_keys", "pending_lifecycle_start", "pending_lifecycle_stop"] {
            try check(PendingEnvelope.self, n)
        }
        try check(SentResponse.self, "sent_text")
        try check(LifecycleResult.self, "lifecycle_done")
        try check(WaitingAnswerResponse.self, "waiting_answer")
        try check(FlowPage.self, "flow")
        for n in ["stream_snapshot", "stream_changes", "stream_opened", "stream_frame", "stream_closed", "stream_error", "stream_flow"] {
            try check(StreamMessage.self, n)
        }
        XCTAssertEqual(found, [])
    }
}
