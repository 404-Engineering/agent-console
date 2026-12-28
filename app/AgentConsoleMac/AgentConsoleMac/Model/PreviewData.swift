import Foundation
import AgentConsoleKit

private final class BundleToken {}

/// Preview data: the Kit's test fixtures (copied into `PreviewContent/`), so every screen renders
/// with no bridge running. The Linux server side is the fixture as it is; the Mac side is built from the
/// same session fixture with a few fields changed, so the merge has both servers and a stale reading.
extension AppModel {
    /// The time the fixtures were taken ("generated_at" 1797606000).
    nonisolated static let previewNow = Date(timeIntervalSince1970: 1_797_606_000)

    static func fixtureData(_ name: String) -> Data {
        let bundle = Bundle(for: BundleToken.self)
        guard let url = bundle.url(forResource: name, withExtension: "json"),
              let data = try? Data(contentsOf: url) else { return Data() }
        return data
    }

    /// The preview with control live: canned writes (no network) and an authenticator that always
    /// says yes. For looking at the controls only.
    static func preview(writable: Bool) -> AppModel {
        let model = preview()
        guard writable else { return model }
        model.previewWritable = true
        model.writesOverride = .preview(now: previewNow.timeIntervalSince1970)
        model.authenticatorOverride = PreviewAuthenticator()
        return model
    }

    static func preview(paused: Bool = false) -> AppModel {
        let model = AppModel(config: AppConfig(servers: [
            ServerEntry(name: "Mac", baseURL: "http://127.0.0.1:8765", hostName: nil),
            ServerEntry(name: "Linux", baseURL: "http://100.64.0.2:8765", hostName: nil),
        ]), now: { previewNow })
        model.isPreview = true
        let decoder = JSONDecoder()

        let state = try? decoder.decode(StateResponse.self, from: fixtureData("preview_state"))
        let linux = state?.sessions ?? []
        let mac = macSessions(template: fixtureData("preview_state"))
        model.rows = (mac.map { ("Mac", $0, false) } + linux.map { ("Linux", $0, false) }).map { server, s, serverStale in
            SessionRow(key: SessionKey(server: server, terminalId: s.terminalId), session: s,
                       serverStale: serverStale,
                       indicator: IndicatorRules.indicator(state: s.state, mayBeWaiting: s.mayBeWaiting,
                                                           stale: s.stale || serverStale))
        }
        if let coordinator = coordinatorSession(template: fixtureData("preview_state")) {
            model.rows.append(SessionRow(key: SessionKey(server: "Linux", terminalId: coordinator.terminalId), session: coordinator,
                                         serverStale: false,
                                         indicator: IndicatorRules.indicator(state: coordinator.state, mayBeWaiting: coordinator.mayBeWaiting,
                                                                             stale: coordinator.stale)))
        }
        model.readsOverride = .preview()
        model.coordinatorOutbox = PreviewMB3a.coordinatorOutbox(now: previewNow.timeIntervalSince1970)
        model.links = [ServerLink(name: "Mac", state: .up), ServerLink(name: "Linux", state: .up)]
        model.jobs = (try? decoder.decode(JobsResponse.self, from: fixtureData("preview_jobs")))?.jobs ?? []
        model.usage = try? decoder.decode(Usage.self, from: fixtureData(paused ? "preview_usage_paused" : "preview_usage"))
        model.usageHistory = previewUsageHistory()
        model.jobs += previewMacJobs()
        model.waiting = previewWaiting()
        model.graph = try? decoder.decode(GraphResponse.self, from: fixtureData("preview_graph"))
        model.serverDetails = [
            ServerDetail(name: "Mac", link: .up, healthOK: true, version: "0.1.0", readOnly: true,
                         lastContact: previewNow.addingTimeInterval(-4),
                         peers: [peer("linux", "up")]),
            ServerDetail(name: "Linux", link: .up, healthOK: true, version: "0.1.0", readOnly: true,
                         lastContact: previewNow.addingTimeInterval(-9),
                         peers: [peer("mac", "asleep")]),
        ]
        return model
    }

    /// 24 hours of readings every 20 minutes (the 5-hour figure climbs to its floor and resets once,
    /// the weekly one creeps up), a 90-minute hole with no data, and the events that went with the climb.
    static func previewUsageHistory() -> UsageHistory {
        let now = previewNow.timeIntervalSince1970
        var readings: [UsageReading] = []
        for i in stride(from: 24 * 3, through: 0, by: -1) {
            let hoursAgo = Double(i) / 3
            if hoursAgo > 11.5 && hoursAgo < 13 { continue }   // no readings: the Mac slept
            let t = now - hoursAgo * 3600
            // Climbs from 10 % to the 80 % floor 7 h ago, holds, resets to 4 % at 6.2 h ago, then climbs to 19 %.
            let five = hoursAgo >= 7 ? 10 + (24 - hoursAgo) * 70 / 17
                : (hoursAgo >= 6.2 ? 80 : 4 + (6.2 - hoursAgo) * 2.4)
            let weekly = 18 + (24 - hoursAgo) * 0.3
            readings.append(UsageReading(t: t, fiveHourPct: five.rounded(), weeklyPct: weekly.rounded()))
        }
        let events = [
            UsageEvent(t: now - 7.0 * 3600, kind: .floorReached, floor: "five_hour", fiveHourPct: 80, weeklyPct: 23),
            UsageEvent(t: now - 7.0 * 3600, kind: .pauseSet, fiveHourPct: 80, weeklyPct: 23),
            UsageEvent(t: now - 6.2 * 3600, kind: .floorCleared, floor: "five_hour", fiveHourPct: 4, weeklyPct: 23),
            UsageEvent(t: now - 6.2 * 3600, kind: .pauseCleared, fiveHourPct: 4, weeklyPct: 23),
        ]
        return UsageHistory(generatedAt: now, hours: 24, readings: readings, events: events)
    }

    /// Mac jobs for previews: fired, duplicate, missed, late, and three session crons.
    static func previewMacJobs() -> [Job] {
        let day = 86_400.0, now = previewNow.timeIntervalSince1970
        func fire(_ daysAgo: Double, _ status: String, _ detail: String? = nil) -> [String: Any] {
            var f: [String: Any] = ["expected_at": now - daysAgo * day, "status": status,
                                    "started_at": NSNull(), "ended_at": NSNull(), "exit_code": NSNull()]
            f["detail"] = detail ?? NSNull()
            return f
        }
        func job(_ id: String, _ label: String, _ kind: String, _ schedule: String, status: String,
                 detail: String? = nil, dup: Int = 0, expires: Double? = nil, next: Double, fires: [[String: Any]]) -> Job? {
            let d: [String: Any] = ["id": id, "label": label, "server_id": "mac", "department_id": NSNull(), "kind": kind,
                                    "schedule": schedule, "next_expected_at": now + next,
                                    "expires_at": expires ?? NSNull(), "grace_s": 600, "duplicate_runs": dup,
                                    "status": status, "status_detail": detail ?? NSNull(),
                                    "expected_at": NSNull(), "fires": fires]
            guard let data = try? JSONSerialization.data(withJSONObject: d) else { return nil }
            return try? JSONDecoder().decode(Job.self, from: data)
        }
        let daily = (0..<14).map { fire(Double($0), "ok", "Process start seen") }
        return [
            job("mac/sensitive-morning", "com.example.sensitive-morning", "launchd", "09:35 Mon-Fri", status: "ok",
                next: 2.97 * day, fires: daily),
            job("mac/sensitive-close", "com.example.sensitive-close", "launchd", "16:05 Mon-Fri", status: "ok",
                detail: "two runs, 16:05 and 16:21", dup: 1, next: 6.1 * 3600, fires: Array(daily.prefix(3)) + [fire(2.2, "ok", "Second fire record for the 16:05 run")]),
            job("mac/vps-backup", "com.example.vps-backup", "launchd", "02:30 daily", status: "missed",
                detail: "no start by expected time + 10 min grace", next: 16.5 * 3600, fires: Array(daily.dropFirst(1).prefix(5)) + [fire(0.5, "missed", "No start by expected time + 10 min grace")]),
            job("mac/ios-resign", "iOS re-sign", "launchd", "about 01:00, every 3 to 4 days", status: "late",
                detail: "deferred 40 min: the simulator was running", next: 2.4 * day, fires: [fire(0.6, "late", "Started 40 min after the deferral"), fire(4, "ok")]),
            job("cron/intake-mail", "intake: mail check", "session-cron", "every 30 min while the session runs", status: "ok",
                expires: now + 19 * 3600, next: 25 * 60, fires: [fire(0.1, "ok")]),
            job("cron/coordinator-watch", "coordinator: intake alert watcher", "session-cron", "every 5 min", status: "ok",
                expires: now + 3.8 * day, next: 4 * 60, fires: [fire(0.1, "ok")]),
            job("cron/intake-summary", "intake: daily summary", "session-cron", "08:00 daily", status: "ok",
                expires: now + 4.75 * day, next: 22 * 3600, fires: [fire(0.3, "ok")]),
        ].compactMap { $0 }
    }

    private static func peer(_ id: String, _ status: String) -> Peer {
        let json = #"{"server_id":"\#(id)","status":"\#(status)","alert":false,"down_since":null,"text":null}"#
        return try! JSONDecoder().decode(Peer.self, from: Data(json.utf8))
    }

    /// Waiting items for previews: two decisions, two questions and two approvals; one question not seen yet.
    static func previewWaiting() -> [WaitingRow] {
        func item(_ id: String, _ kind: String, _ from: String, ageMin: Double, body: String, options: [String]) -> WaitingItem? {
            let d: [String: Any] = ["id": id, "status": "open", "kind": kind, "from": from,
                                    "created": previewNow.timeIntervalSince1970 - ageMin * 60,
                                    "options": options, "body": body, "body_truncated": false]
            guard let data = try? JSONSerialization.data(withJSONObject: d) else { return nil }
            return try? JSONDecoder().decode(WaitingItem.self, from: data)
        }
        let specs: [(WaitingItem?, Bool?)] = [
            (item("d1", "decision", "workshop S2", ageMin: 72,
                  body: "Use the status-line wrapper to read usage?\nGives the Usage screen a reading with an age.",
                  options: ["Yes, install the wrapper", "No, leave usage as no source"]), true),
            (item("d2", "decision", "workshop", ageMin: 120,
                  body: "Move sensitive-morning to a Linux systemd timer?\nPlan only until you say yes, per job.",
                  options: ["Yes, move this job", "Not yet, keep it on the Mac"]), true),
            (item("q1", "question", "workshop S3", ageMin: 38,
                  body: "May the bridge prototype run on the Linux server?\nVpn only, read-only calls first.",
                  options: ["Yes, run it on the Linux server", "No, Mac only for now", "Ask me again after the Mac wakes"]), false),
            (item("q2", "question", "workshop E10", ageMin: 25,
                  body: "Keep the test pattern?\nThe run has had no output for 14 minutes.",
                  options: ["Keep it, continue", "Start from the older pattern"]), true),
            (item("a1", "approval", "workshop PM", ageMin: 9,
                  body: "Commit the D1 mockup files?\ngit add notes/agent-console-mockups",
                  options: ["Approve commit", "Deny"]), true),
            (item("a2", "approval", "lab-monitor", ageMin: 6,
                  body: "Enable agent-bridge on the Linux server?\nsudo systemctl enable --now agent-bridge",
                  options: ["Approve (sends 1)", "Deny (sends 3)"]), true),
        ]
        // The bridge's real fields: `recommended` (one of the options; q3 has none) and `seen_at`.
        return specs.compactMap { i, seen in
            guard var it = i else { return nil }
            if it.id != "q1" { it.recommended = it.options?.first }
            if seen == true { it.seenAt = previewNow.timeIntervalSince1970 - 600; it.seenBy = "Mac" }
            return WaitingRow(server: "Linux", item: it)
        }
    }

    /// Coordinator's session on the Linux server (decision 14.2): department `coordinator`, working.
    private static func coordinatorSession(template data: Data) -> Session? {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              var d = (root["sessions"] as? [[String: Any]])?.first else { return nil }
        d["server_id"] = "linux"
        d["terminal_id"] = "term_coordinator"
        d["name"] = "Coordinator"
        d["department_id"] = "coordinator"
        d["state"] = "working"
        d["stale"] = false
        d["duplicate"] = false
        d["prompt_card"] = NSNull()
        d["agent_session"] = "99999999-1111-2222-3333-444444444444"
        d["herdr_status"] = "working"
        guard let bytes = try? JSONSerialization.data(withJSONObject: d) else { return nil }
        return try? JSONDecoder().decode(Session.self, from: bytes)
    }

    /// Mac sessions: copies of the first fixture session with other states.
    private static func macSessions(template data: Data) -> [Session] {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let first = (root["sessions"] as? [[String: Any]])?.first else { return [] }
        func make(_ id: String, name: String, state: String, stale: Bool = false, duplicate: Bool = false,
                  staleAge: Double? = nil, sentAgo: Double? = nil) -> Session? {
            var d = first
            d["server_id"] = "mac"
            d["terminal_id"] = id
            d["name"] = name
            d["state"] = state
            d["stale"] = stale
            d["duplicate"] = duplicate
            d["stale_age_s"] = staleAge ?? NSNull()
            d["prompt_card"] = NSNull()
            d["herdr_status"] = state == "working" ? "working" : "idle"
            if let sentAgo { d["last_sent_at"] = previewNow.timeIntervalSince1970 - sentAgo }
            guard let bytes = try? JSONSerialization.data(withJSONObject: d) else { return nil }
            return try? JSONDecoder().decode(Session.self, from: bytes)
        }
        return [
            make("term_mac1", name: "agent-console PM", state: "working", sentAgo: 20),
            make("term_mac2", name: "demo-sim PM", state: "working"),
            make("term_mac3", name: "backup", state: "working", stale: true, staleAge: 900),
            make("term_mac4", name: "E10 · model fit", state: "stalled", staleAge: 840),
            make("term_mac5", name: "market scan", state: "gone"),
            make("term_mac6", name: "sensitive-team", state: "done", duplicate: true),
        ].compactMap { $0 }
    }
}
