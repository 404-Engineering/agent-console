import XCTest
@testable import AgentConsoleKit

final class DecodeTests: XCTestCase {
    // MARK: helpers

    func fixtureData(_ name: String) throws -> Data {
        let url = try XCTUnwrap(
            Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures"),
            "missing fixture \(name)")
        return try Data(contentsOf: url)
    }

    func decode<T: Decodable>(_ type: T.Type, _ name: String) throws -> T {
        try JSONDecoder().decode(T.self, from: fixtureData(name))
    }

    /// Fixture as a mutable dictionary, so tests can remove or change fields and re-encode.
    func mutated(_ name: String, _ change: (inout [String: Any]) -> Void) throws -> Data {
        var obj = try XCTUnwrap(JSONSerialization.jsonObject(with: fixtureData(name)) as? [String: Any])
        change(&obj)
        return try JSONSerialization.data(withJSONObject: obj)
    }

    // MARK: models, one per route

    func testHealthAndWhoami() throws {
        let h = try decode(Health.self, "health")
        XCTAssertEqual(h, Health(ok: true, serverId: "linux", version: "0.1.0"))
        let w = try decode(WhoAmI.self, "whoami")
        XCTAssertEqual(w.device, "Mac")
        XCTAssertEqual(w.serverId, "linux")
    }

    func testState() throws {
        let s = try decode(StateResponse.self, "state")
        XCTAssertEqual(s.generatedAt, 1797606000.0)
        XCTAssertEqual(s.bridge.serverId, "linux")
        XCTAssertTrue(s.readOnly)
        XCTAssertEqual(s.server.id, "linux")
        XCTAssertEqual(s.server.protocolVersion, 1)
        XCTAssertNil(s.server.loadNote)
        XCTAssertEqual(s.peers.first?.status, .up)
        XCTAssertEqual(s.workspaces.first?.herdrStatus, .working)
        XCTAssertEqual(s.sessions.count, 2)
        XCTAssertEqual(s.sessions[0].state, .blockedApproval)
        XCTAssertEqual(s.sessions[0].herdrStatus, .blocked)
        XCTAssertEqual(s.sessions[0].promptCard?.kind, .permission)
        XCTAssertEqual(s.sessions[0].promptCard?.options.first?.selected, true)
        XCTAssertEqual(s.sessions[0].promptCard?.promptHash.count, 64)
        XCTAssertNil(s.sessions[1].promptCard)
        XCTAssertEqual(s.departments.first?.state, .working)
        XCTAssertEqual(s.departments.first?.stallMinutes, 30)
        XCTAssertEqual(s.unassignedSessions, 1)
        XCTAssertEqual(s.attention.needsApproval, 1)
        XCTAssertEqual(s.attention.total, 3)
        XCTAssertTrue(s.problems.isEmpty)
    }

    func testJobs() throws {
        let j = try decode(JobsResponse.self, "jobs")
        let job = try XCTUnwrap(j.jobs.first)
        XCTAssertEqual(job.kind, .systemd)
        XCTAssertEqual(job.status, .missed)
        XCTAssertEqual(job.graceS, 600)
        XCTAssertNil(job.expiresAt)
        XCTAssertEqual(job.fires.first?.status, .missed)
        XCTAssertNil(job.fires.first?.exitCode)
    }

    func testWaiting() throws {
        let w = try decode(WaitingResponse.self, "waiting")
        let item = try XCTUnwrap(w.items.first)
        XCTAssertEqual(item.kind, .decision)
        XCTAssertEqual(item.status, .open)
        XCTAssertEqual(item.from, "workshop")
        XCTAssertEqual(item.options, ["A", "B"])
        XCTAssertEqual(item.bodyTruncated, false)
    }

    func testUsageIncludingPaused() throws {
        let u = try decode(Usage.self, "usage")
        XCTAssertEqual(u.state, .ok)
        XCTAssertEqual(u.weeklyPct, 25.0)
        XCTAssertFalse(u.paused)
        XCTAssertNil(u.pause)
        XCTAssertNil(u.fiveHourResetsAt)
        XCTAssertEqual(u.floors.weeklyPct, 85.0)
        let p = try decode(Usage.self, "usage_paused")
        XCTAssertTrue(p.paused)
        XCTAssertEqual(p.atFloor, [.weekly])
        XCTAssertEqual(p.pause?.floors, [.weekly])
        XCTAssertEqual(p.weeklyResetsAt, .string("2026-12-21T00:00:00Z"))
        XCTAssertEqual(p.fiveHourResetsAt, .number(1797620000.0))
    }

    func testGraph() throws {
        let g = try decode(GraphResponse.self, "graph")
        XCTAssertEqual(g.nodes.count, 7)
        XCTAssertFalse(g.finished24h)
        let session = try XCTUnwrap(g.nodes.first { $0.kind == .session })
        XCTAssertEqual(session.state, .working)
        XCTAssertEqual(session.terminalId, "term_aaa1")
        let engineer = try XCTUnwrap(g.nodes.first { $0.kind == .engineer })
        XCTAssertEqual(engineer.engineerState, .running)
        XCTAssertNil(engineer.state)
        XCTAssertEqual(engineer.model, "claude-opus-5-5")
        XCTAssertEqual(g.nodes.first { $0.kind == .job }?.jobKind, .systemd)
        XCTAssertEqual(g.nodes.first { $0.kind == .server }?.reachable, true)
        XCTAssertEqual(g.edges[0].kind, .hasSession)
        XCTAssertEqual(g.edges[0].confidence, .reliable)
        XCTAssertEqual(g.edges[1].confidence, .heuristic)
        XCTAssertEqual(g.edges[1].candidates, 2)
        XCTAssertEqual(g.counts?.edges["has_session/herdr"], 3)
        XCTAssertEqual(g.meta?.subagentsUnlinked, 0)
    }

    func testGraphNodeRoundTrip() throws {
        let g = try decode(GraphResponse.self, "graph")
        let data = try JSONEncoder().encode(g)
        XCTAssertEqual(try JSONDecoder().decode(GraphResponse.self, from: data), g)
    }

    func testKanban() throws {
        let k = try decode(KanbanResponse.self, "kanban")
        XCTAssertEqual(k.columns.map(\.name), [.briefWritten, .running, .waitingOnOwner, .done, .committedOrPushed])
        let card = try XCTUnwrap(k.columns[0].cards.first)
        XCTAssertEqual(card.column, .briefWritten)
        XCTAssertEqual(card.updatedAt, "2026-12-18T18:11:46.173573+00:00")
        XCTAssertNil(card.progressFile)
        XCTAssertEqual(card.reasons, ["brief file only"])
        XCTAssertEqual(k.problems.first?.path, "briefs/bad.md")
        XCTAssertNil(k.filter.project)
    }

    func testAlerts() throws {
        let a = try decode(AlertsResponse.self, "alerts")
        let alert = try XCTUnwrap(a.alerts.first)
        XCTAssertEqual(alert.key, ["linux", "missed_job", "sensitive-morning"])
        XCTAssertEqual(alert.severity, .urgent)
        XCTAssertTrue(alert.open)
        XCTAssertNil(alert.resolvedAt)
        XCTAssertEqual(a.openCount, 1)
        let ack = try decode(AckResponse.self, "alert_ack")
        XCTAssertTrue(ack.acknowledged)
        XCTAssertFalse(ack.already)
        XCTAssertEqual(ack.alert.acknowledgedBy, "Mac")
    }

    func testJournalAndDevices() throws {
        let l = try decode(JournalList.self, "journal_list")
        XCTAssertEqual(l.days, ["2026-12-18", "2026-12-10"])
        let d = try decode(JournalDay.self, "journal_day")
        XCTAssertTrue(d.today)
        XCTAssertTrue(d.markdown.hasPrefix("# Journal"))
        let dev = try decode(DevicesResponse.self, "devices")
        XCTAssertEqual(dev.devices.count, 2)
        XCTAssertNil(dev.devices[1].lastSeen)
        XCTAssertNil(dev.problem)
    }

    func testSearch() throws {
        let s = try decode(SearchResponse.self, "search")
        XCTAssertEqual(s.hits.count, 1)
        XCTAssertEqual(s.hits[0].role, .user)
        XCTAssertEqual(s.hits[0].sessionId, "aaaaaaaa-1111-2222-3333-444444444444")
        XCTAssertEqual(s.hidden, 0)
        XCTAssertEqual(s.nextOffset, 2)
        XCTAssertEqual(s.nextCursor, "2")
        XCTAssertEqual(s.filter?.qTerms, 1)
    }

    func testTranscriptPage() throws {
        let t = try decode(TranscriptPage.self, "transcript")
        XCTAssertEqual(t.hiddenLines, 1)
        XCTAssertEqual(t.beforeCursor, "c1.eyJtIjoxMjM0NX0")
        XCTAssertEqual(t.afterCursor, "c1.eyJtIjo5ODc2NX0")
        XCTAssertFalse(t.partial)
        XCTAssertEqual(t.messages.first?.text, "find the zebra")
        XCTAssertEqual(t.messages.first?.role, .user)
    }

    func testAudit() throws {
        let a = try decode(AuditPage.self, "audit")
        XCTAssertEqual(a.nextCursor, "2026-12:4096")
        let row = try XCTUnwrap(a.rows.first)
        XCTAssertEqual(row.event, "control")
        XCTAssertEqual(row.tier, .two)
        XCTAssertEqual(row.terminalId, "term_bbb1")
        XCTAssertEqual(row.raw["option"], .string("1"))
        let j = try decode(AuditExport.self, "audit_export_json")
        XCTAssertEqual(j.rows?.count, 1)
        XCTAssertNil(j.content)
        let c = try decode(AuditExport.self, "audit_export_csv")
        XCTAssertNil(c.rows)
        XCTAssertEqual(c.filename, "audit-2026-12.csv")
        XCTAssertTrue(try XCTUnwrap(c.content).contains("\r\n"))
    }

    func testPendingAction() throws {
        let p = try decode(PendingEnvelope.self, "pending").pending
        XCTAssertEqual(p.id, "r4nd0m")
        XCTAssertEqual(p.tier, .two)
        XCTAssertEqual(p.action, .approve)
        XCTAssertEqual(p.expiresAt, 1797606060.0)
        XCTAssertEqual(p.option, "1")
        XCTAssertNil(p.keys)
        XCTAssertNil(p.argv)
        let l = try decode(PendingList.self, "pending_list")
        XCTAssertEqual(l.pending.count, 1)
        let life = try decode(PendingEnvelope.self, "pending_lifecycle").pending
        XCTAssertEqual(life.tier, .threeT)
        XCTAssertEqual(life.action, .departmentStart)
        XCTAssertEqual(life.typedNameRequired, true)
        XCTAssertEqual(life.argv?.last, "--name=[hidden]")
    }

    func testSentAndLifecycleAndWaitingAnswer() throws {
        let s = try decode(SentResponse.self, "sent")
        XCTAssertTrue(s.sent)
        XCTAssertNil(s.pendingId)
        let d = try decode(LifecycleResult.self, "lifecycle_done")
        XCTAssertEqual(d.done, true)
        XCTAssertEqual(d.exitCode, 0)
        let w = try decode(WaitingAnswerResponse.self, "waiting_answer")
        XCTAssertTrue(w.answered)
        XCTAssertEqual(w.item.status, .answered)
        XCTAssertEqual(w.item.answeredAt, "2026-12-18T10:00:00-05:00")
        XCTAssertEqual(w.tell?.code, .otherDepartment)
        XCTAssertEqual(w.tell?.sent, false)
    }

    // MARK: errors

    func testErrorBodies() throws {
        XCTAssertEqual(try decode(ErrorBody.self, "error_forbidden").effectiveCode, .forbidden)
        let bad = try decode(ErrorBody.self, "error_bad_request")
        XCTAssertEqual(bad.effectiveCode, .badRequest)
        XCTAssertEqual(bad.field, "limit")
        let rl = try decode(ErrorBody.self, "error_rate_limited")
        XCTAssertEqual(rl.effectiveCode, .rateLimited)
        XCTAssertEqual(rl.retryAfter, 12)
        XCTAssertEqual(try decode(ErrorBody.self, "error_retention").retentionDays, 90)
        XCTAssertEqual(try decode(ErrorBody.self, "error_retention").effectiveCode, .olderThanRetention)
        let ua = try decode(ErrorBody.self, "error_use_approve")
        XCTAssertEqual(ua.error, "refused")
        XCTAssertEqual(ua.effectiveCode, .useApprove)
        let pc = try decode(ErrorBody.self, "error_prompt_changed")
        XCTAssertEqual(pc.effectiveCode, .promptChanged)
        XCTAssertEqual(pc.promptCard?.kind, .permission)
        XCTAssertEqual(try decode(ErrorBody.self, "error_control_code_only").effectiveCode, .rateLimited)
    }

    func testEveryErrorCodeInApiMdRoundTrips() {
        let wires = [
            "forbidden", "bad_request", "not_found", "method_not_allowed", "not_open", "older_than_retention",
            "rate_limited", "body_too_large", "uri_too_long", "internal", "unavailable", "refused",
            "secret_text", "use_approve", "unparseable_prompt", "prompt_changed", "unknown_option",
            "unknown_pane", "unknown_department", "agent_blocked", "agent_busy", "not_agent", "not_blocked",
            "not_tier1", "other_department", "no_such_pending", "expired", "hash_mismatch", "typed_name_wrong",
            "too_early", "state_changed", "pane_gone", "herdr_refused", "herdr_unavailable", "too_many_pending",
            "recipe_failed", "recipe_timeout", "wrong_server", "no_recipe", "recipe_not_argv", "recipe_refused",
            "no_folder", "paused", "duplicate", "busy",
            "bad_id", "bad_answer", "changed", "symlink", "not_regular_file", "outside_folder", "duplicate_id",
            "malformed", "too_large", "not_an_option", "no_session", "other_server", "bad_session",
            "shell_pane", "sensitive_pane", "needs_confirmation", "host_not_allowed", "browser_origin",
            "bad_op", "unknown_op", "unknown_terminal", "terminal_gone", "too_many_streams",
            "device_busy", "server_busy", "too_many_sockets",
        ]
        for w in wires {
            let code = ErrorCode(wire: w)
            if case .unknown = code { XCTFail("\(w) decoded to unknown") }
            XCTAssertEqual(code.wire, w)
        }
    }

    // MARK: unknown enum values

    func testUnknownEnumValuesDecodeToUnknown() throws {
        let data = try mutated("state") { obj in
            var sessions = obj["sessions"] as! [[String: Any]]
            sessions[0]["state"] = "hovering"
            sessions[0]["herdr_status"] = "sleeping"
            var card = sessions[0]["prompt_card"] as! [String: Any]
            card["kind"] = "survey"
            sessions[0]["prompt_card"] = card
            obj["sessions"] = sessions
            var peers = obj["peers"] as! [[String: Any]]
            peers[0]["status"] = "rebooting"
            obj["peers"] = peers
        }
        let s = try JSONDecoder().decode(StateResponse.self, from: data)
        XCTAssertEqual(s.sessions[0].state, .unknown("hovering"))
        XCTAssertEqual(s.sessions[0].herdrStatus, .unknown("sleeping"))
        XCTAssertEqual(s.sessions[0].promptCard?.kind, .unknown("survey"))
        XCTAssertEqual(s.peers[0].status, .unknown("rebooting"))
        XCTAssertEqual(s.sessions[0].state.wire, "hovering")
    }

    func testUnknownValuesInOtherModels() throws {
        let jobs = try mutated("jobs") { obj in
            var list = obj["jobs"] as! [[String: Any]]
            list[0]["kind"] = "cron"
            list[0]["status"] = "exploded"
            obj["jobs"] = list
        }
        let j = try JSONDecoder().decode(JobsResponse.self, from: jobs)
        XCTAssertEqual(j.jobs[0].kind, .unknown("cron"))
        XCTAssertEqual(j.jobs[0].status, .unknown("exploded"))

        let alerts = try mutated("alerts") { obj in
            var list = obj["alerts"] as! [[String: Any]]
            list[0]["severity"] = "catastrophic"
            obj["alerts"] = list
        }
        XCTAssertEqual(try JSONDecoder().decode(AlertsResponse.self, from: alerts).alerts[0].severity, .unknown("catastrophic"))

        let pending = try mutated("pending") { obj in
            var p = obj["pending"] as! [String: Any]
            p["tier"] = "4"
            p["action"] = "teleport"
            obj["pending"] = p
        }
        let p = try JSONDecoder().decode(PendingEnvelope.self, from: pending).pending
        XCTAssertEqual(p.tier, .unknown("4"))
        XCTAssertEqual(p.action, .unknown("teleport"))

        let err = try JSONDecoder().decode(ErrorBody.self, from: Data(#"{"error":"refused","code":"brand_new_code"}"#.utf8))
        XCTAssertEqual(err.effectiveCode, .unknown("brand_new_code"))
    }

    func testWireValueUnknownIsKeptAsUnknown() throws {
        // herdr's own "unknown" status has no case of its own; it comes back as .unknown("unknown").
        XCTAssertEqual(HerdrStatus(wire: "unknown"), .unknown("unknown"))
        XCTAssertEqual(HerdrStatus.unknown("unknown").wire, "unknown")
    }

    // MARK: optional fields

    func testSessionOptionalFieldsMayBeAbsent() throws {
        let data = try mutated("stream_snapshot") { obj in
            obj["sessions"] = [["server_id": "linux", "terminal_id": "term_min", "state": "idle"]]
        }
        let m = try JSONDecoder().decode(StreamMessage.self, from: data)
        guard case .snapshot(let snap) = m else { return XCTFail("not a snapshot") }
        let s = snap.sessions[0]
        XCTAssertEqual(s.terminalId, "term_min")
        XCTAssertNil(s.promptCard)
        XCTAssertNil(s.paneId)
        XCTAssertNil(s.lastSent)
        XCTAssertFalse(s.stale)
        XCTAssertFalse(s.pausedBanner)
        XCTAssertNil(s.staleAgeS)
    }

    func testOptionalFieldsAbsentElsewhere() throws {
        // WaitingItem without options/body; Usage with no pause or resets; Server with only required keys.
        let w = try JSONDecoder().decode(WaitingItem.self, from: Data(
            #"{"id":"x","status":"open","kind":"fyi","from":"eng"}"#.utf8))
        XCTAssertNil(w.options)
        XCTAssertNil(w.body)
        let usage = try mutated("usage") { obj in
            obj.removeValue(forKey: "pause")
            obj.removeValue(forKey: "five_hour_resets_at")
            obj.removeValue(forKey: "weekly_resets_at")
            obj.removeValue(forKey: "pause_flag")
            obj.removeValue(forKey: "problem")
        }
        let u = try JSONDecoder().decode(Usage.self, from: usage)
        XCTAssertNil(u.pause)
        XCTAssertNil(u.pauseFlag)
        let server = try JSONDecoder().decode(Server.self, from: Data(
            #"{"id":"linux","name":"Linux","reachable":false}"#.utf8))
        XCTAssertNil(server.bridgeUrl)
        XCTAssertNil(server.capabilities)
        // An ErrorBody can be completely empty.
        let e = try JSONDecoder().decode(ErrorBody.self, from: Data("{}".utf8))
        XCTAssertNil(e.effectiveCode)
    }

    func testUnknownExtraFieldsAreIgnored() throws {
        let data = try mutated("health") { $0["brand_new_field"] = ["a": 1] }
        XCTAssertEqual(try JSONDecoder().decode(Health.self, from: data).serverId, "linux")
    }

    func testMissingRequiredFieldFails() throws {
        let data = try mutated("health") { $0.removeValue(forKey: "server_id") }
        XCTAssertThrowsError(try JSONDecoder().decode(Health.self, from: data))
    }

    // MARK: stream

    func testStreamMessages() throws {
        func msg(_ name: String) throws -> StreamMessage { try decode(StreamMessage.self, name) }
        guard case .snapshot(let snap) = try msg("stream_snapshot") else { return XCTFail() }
        XCTAssertEqual(snap.counter, 6)
        XCTAssertEqual(snap.sessions.count, 1)
        guard case .changes(let ch) = try msg("stream_changes") else { return XCTFail() }
        XCTAssertEqual(ch.removed, ["term_gone"])
        XCTAssertNil(ch.server)
        guard case .heartbeat(let hb) = try msg("stream_heartbeat") else { return XCTFail() }
        XCTAssertEqual(hb.counter, 7)
        guard case .pong(let pong) = try msg("stream_pong") else { return XCTFail() }
        XCTAssertEqual(pong.id, "p1")
        guard case .streamOpened(let o) = try msg("stream_opened") else { return XCTFail() }
        XCTAssertEqual(o.mode, .observe)
        XCTAssertEqual(o.cols, 120)
        guard case .frame(let f) = try msg("stream_frame") else { return XCTFail() }
        XCTAssertEqual(f.bytes, Data([0x1b, 0x5b, 0x32, 0x4a, 0x48, 0x65, 0x6c, 0x6c, 0x6f]))
        XCTAssertTrue(f.full)
        XCTAssertEqual(f.encoding, "ansi")
        guard case .resync(let r) = try msg("stream_resync") else { return XCTFail() }
        XCTAssertEqual(r.terminalId, "term_aaa1")
        guard case .streamMode(let m) = try msg("stream_mode") else { return XCTFail() }
        XCTAssertEqual(m.mode, .fallback)
        guard case .streamClosed(let c) = try msg("stream_closed") else { return XCTFail() }
        XCTAssertEqual(c.reason, .terminalGone)
        guard case .error(let e) = try msg("stream_error") else { return XCTFail() }
        XCTAssertEqual(e.code, .tooManySockets)
    }

    func testUnknownStreamMessageTypeAndBadBase64() throws {
        let m = try JSONDecoder().decode(StreamMessage.self, from: Data(#"{"v":1,"type":"telepathy"}"#.utf8))
        XCTAssertEqual(m, .unknown(type: "telepathy"))
        let bad = try mutated("stream_frame") { $0["bytes"] = "!!not base64!!" }
        XCTAssertThrowsError(try JSONDecoder().decode(StreamMessage.self, from: bad))
    }

    func testStreamOpsEncode() throws {
        func json(_ op: StreamOp) throws -> [String: Any] {
            try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(op)) as? [String: Any])
        }
        let open = try json(.open(terminalId: "t1", cols: 120, rows: 40))
        XCTAssertEqual(open["op"] as? String, "open")
        XCTAssertEqual(open["terminal_id"] as? String, "t1")
        XCTAssertEqual(open["cols"] as? Int, 120)
        XCTAssertEqual(try json(.close(terminalId: "t1"))["op"] as? String, "close")
        XCTAssertEqual(try json(.ping(id: "p")) ["id"] as? String, "p")
        XCTAssertEqual(try json(.resnapshot).count, 1)
    }

    func testRequestBodiesEncodeSnakeCase() throws {
        let a = try JSONSerialization.jsonObject(
            with: JSONEncoder().encode(ApproveRequest(terminalId: "t", option: "1", promptHash: "h"))) as? [String: String]
        XCTAssertEqual(a, ["terminal_id": "t", "option": "1", "prompt_hash": "h"])
        let w = try JSONSerialization.jsonObject(
            with: JSONEncoder().encode(WaitingAnswerRequest(answer: "A"))) as? [String: Any]
        XCTAssertEqual(w?["tell_session"] as? Bool, false)
        XCTAssertEqual(w?["expected_status"] as? String, "open")
        let c = try JSONSerialization.jsonObject(
            with: JSONEncoder().encode(ConfirmRequest(id: "i", hash: "h", typedName: "Eng"))) as? [String: String]
        XCTAssertEqual(c?["typed_name"], "Eng")
    }
}
