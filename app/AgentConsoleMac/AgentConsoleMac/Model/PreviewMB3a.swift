import Foundation
import AgentConsoleKit

/// Canned answers for the MB3a screens, so Kanban, Journal, Search, Coordinator and Audit render with no bridge.
/// Content follows the round 3 mockups (Wed 16 Dec). Times are relative to `AppModel.previewNow`.
extension BridgeReads {
    nonisolated enum PreviewMode: Sendable { case normal, rateLimited, olderThanRetention }

    nonisolated static func preview(_ mode: PreviewMode = .normal) -> BridgeReads {
        let now = AppModel.previewNow.timeIntervalSince1970
        return BridgeReads(
            servers: { ["Linux", "Mac"] },
            kanban: { server in PreviewMB3a.kanban(server: server, now: now) },
            journalList: { server in PreviewMB3a.journalList(server: server) },
            journalDay: { server, date in PreviewMB3a.journalDay(server: server, date: date) },
            search: { server, q in
                if mode == .rateLimited { throw BridgeError.rateLimited(retryAfter: 23, body: nil) }
                return PreviewMB3a.search(server: server, query: q, now: now)
            },
            transcript: { server, session, before, after, limit in
                switch mode {
                case .rateLimited: throw BridgeError.rateLimited(retryAfter: 41, body: nil)
                case .olderThanRetention:
                    throw BridgeError.http(status: 410, body: try? JSONDecoder().decode(
                        ErrorBody.self, from: Data(#"{"error":"older_than_retention","retention_days":90}"#.utf8)))
                case .normal: return PreviewMB3a.transcript(server: server, session: session, before: before, after: after, now: now)
                }
            },
            audit: { server, _ in PreviewMB3a.audit(server: server, now: now) }
        )
    }
}

nonisolated enum PreviewMB3a {
    private static func decode<T: Decodable>(_ type: T.Type, _ object: Any) -> T {
        let data = try! JSONSerialization.data(withJSONObject: object)
        return try! JSONDecoder().decode(type, from: data)
    }

    private static func orNull(_ v: Any?) -> Any { v ?? NSNull() }

    // MARK: Kanban

    private static func iso(_ now: Double, minutesAgo: Double) -> String {
        ISO8601DateFormatter().string(from: Date(timeIntervalSince1970: now - minutesAgo * 60))
    }

    static func kanban(server: String, now: Double) -> KanbanResponse {
        func card(_ name: String, _ title: String, _ dept: String, _ project: String, _ model: String, _ eng: String?,
                  _ column: String, ago: Double, guessed: Bool = true, waiting: String? = nil, commit: String? = nil,
                  exit: Int? = nil, session: String? = nil, report: Bool = false) -> [String: Any] {
            ["id": "\(dept)/\(name)", "name": name, "title": title, "department": dept, "project": project, "model": model,
             "engineer": orNull(eng), "column": column, "placement_guessed": guessed,
             "brief_file": "/home/user/agents/\(dept)/briefs/\(name).md",
             "progress_file": column == "Brief written" ? NSNull() : "/home/user/agents/\(dept)/notes/\(name)-progress.md",
             "progress_guessed": column != "Brief written",
             "report_file": report ? "/home/user/agents/\(dept)/notes/\(name)-report.md" : NSNull(), "report_guessed": report,
             "started_at": column == "Brief written" ? NSNull() : iso(now, minutesAgo: ago),
             "finished_at": report ? iso(now, minutesAgo: ago) : NSNull(), "times_guessed": true,
             "updated_at": iso(now, minutesAgo: ago), "waiting_item": orNull(waiting),
             "session": orNull(session), "commit": orNull(commit), "exit_code": orNull(exit),
             "malformed": NSNull(), "reasons": column == "Brief written" ? ["brief file only"] : ["progress file written", "no report yet"]]
        }
        let ac = "agent-console", ls = "demo-sim"
        let cols: [(String, [[String: Any]])] = [
            ("Brief written", [
                card("agent-console-d3-r2-city", "R2 city mockups", "workshop", ac, "Sonnet 5.5", "D3", "Brief written", ago: 12),
                card("demo-sim-e11-recording", "Recording", "workshop", ls, "Sonnet 5.5", "E11", "Brief written", ago: 120),
            ]),
            ("Running", [
                card("agent-console-d5-r2-coordinator", "R2 Coordinator and extras", "workshop", ac, "Sonnet 5.5", "D5", "Running", ago: 2),
                card("agent-console-d4-r2-screens", "R2 screens", "workshop", ac, "Sonnet 5.5", "D4", "Running", ago: 9, session: "term_aaa1"),
                card("agent-console-d2-graph", "Graph mockup", "workshop", ac, "Sonnet 5.5", "D2", "Running", ago: 21),
                card("demo-sim-e9-post-backup", "Post-backup check", "workshop", ls, "Opus 5.5", "E9", "Running", ago: 120),
                card("demo-sim-e10-fit", "Model fit", "workshop", ls, "Opus 5.5", "E10", "Running", ago: 120, session: "term_mac4"),
            ]),
            ("Waiting on you", [
                card("agent-console-s3-linux-spike", "Linux bridge spike", "workshop", ac, "Opus 5.5", "S3", "Waiting on you",
                     ago: 60, waiting: "q1", report: true),
                card("agent-console-e6-coordinator-move", "Coordinator and sensitive move", "workshop", ac, "Opus 5.5", "E6", "Waiting on you",
                     ago: 60, waiting: "d2", report: true),
                card("agent-console-s5-wrapper", "Status-line wrapper", "workshop", ac, "Sonnet 5.5", "S5", "Waiting on you",
                     ago: 60, waiting: "d1", report: true),
            ]),
            ("Done", [
                card("agent-console-d1-r1-mockups", "Round 1 mockups", "workshop", ac, "Sonnet 5.5", "D1", "Done", ago: 50, report: true),
                card("agent-console-e4-plan", "Plan update", "workshop", ac, "Opus 5.5", "E4", "Done", ago: 140, report: true),
            ]),
            ("Committed or pushed", [
                card("agent-console-mb2d-board", "Radial circuit-board Map", "workshop", ac, "Sonnet 5.5", "MB2d", "Committed or pushed",
                     ago: 200, guessed: false, commit: "9e6f661", report: true),
            ]),
        ]
        // The preview briefs live on the Linux server; the Mac has none, so nothing shows twice.
        let own = server == "Linux" ? cols : cols.map { ($0.0, [[String: Any]]()) }
        let columns: [[String: Any]] = own.map { ["name": $0.0, "count": $0.1.count, "cards": $0.1] }
        return decode(KanbanResponse.self, [
            "generated_at": now, "filter": ["project": NSNull(), "department": NSNull()],
            "total": cols.reduce(0) { $0 + $1.1.count }, "projects": [ac, ls], "departments": ["workshop"],
            "problems": [], "columns": columns])
    }

    // MARK: Journal

    static func journalList(server: String) -> JournalList {
        decode(JournalList.self, ["today": "2026-12-18", "total": 6, "limit": 60, "offset": 0,
                                  "days": ["2026-12-18", "2026-12-17", "2026-12-16", "2026-12-15", "2026-12-14", "2026-12-13"]])
    }

    static func journalDay(server: String, date: String) -> JournalDay {
        let today = date == "2026-12-18"
        let md = """
        # Journal, \(date) (Friday)\(today ? ", so far" : "")

        ## What each department did
        - **workshop**: 4 engineers started (Sonnet 3, Opus 1); 3 briefs written; 2 reports in: S3 Linux bridge spike, MB2d radial board.
        - **coordinator**: 1 report in: Journal for 16 Dec built.
        - **lab-monitor**: 1 brief written.

        ## Decisions made
        - 2 waiting items answered: Use the status-line wrapper?, Move sensitive-morning to a Linux timer?.
        - 3 prompts approved through the app.

        ## Jobs
        - 5 ran fine, 1 late, 1 missed.
        - Check: com.example.vps-backup, iOS re-sign.

        ## Alerts
        - 2 opened (missed job vps-backup, late job ios-resign), 1 resolved.

        ## Through the app
        - reads: state 214, jobs 31, waiting 22; actions: 3 approve, 2 typed.

        ## Still waiting on you
        - 3 items: Linux bridge spike, Coordinator and sensitive move, Status-line wrapper.
        """
        return decode(JournalDay.self, ["date": date, "today": today, "markdown": md])
    }

    // MARK: Search

    static func search(server: String, query: SearchQuery, now: Double) -> SearchResponse {
        func hit(_ session: String, _ dept: String, _ ago: Double, _ role: String, _ snippet: String) -> [String: Any] {
            ["session_id": session, "department": dept, "time": "2026-12-16T13:48:00Z", "ts": now - ago * 3600,
             "role": role, "subagent": false, "agent_id": NSNull(), "snippet": snippet, "server": server.lowercased()]
        }
        let live = "aaaaaaaa-1111-2222-3333-444444444444"
        let hits: [[String: Any]] = server == "Linux" ? [
            hit(live, "workshop", 26, "assistant", "...every connection runs vpn whois on the peer, and the bridge refuses any device that is not on the vpn allow list..."),
            hit("bbbbbbbb-1111-2222-3333-444444444444", "lab-monitor", 25, "user", "...enable the agent-bridge unit, then check that whois shows the owner's iPhone before opening port 8765..."),
        ] : [
            hit("cccccccc-1111-2222-3333-444444444444", "workshop", 49, "assistant", "...section 8: the bridge asks whois who is calling and writes the answer to the audit log; unknown devices get 403..."),
            hit("dddddddd-1111-2222-3333-444444444444", "coordinator", 53, "assistant", "...S3 asked if the bridge prototype may run on the Linux server. The whois check stays on, so only vpn devices connect..."),
            hit("eeeeeeee-1111-2222-3333-444444444444", "workshop", 80, "user", "...does the bridge log whois failures? I want them in the audit view..."),
            hit("ffffffff-1111-2222-3333-444444444444", "intake", 100, "assistant", "...the mail bridge is unrelated to whois; it only reads the intake folder..."),
        ]
        return decode(SearchResponse.self, [
            "generated_at": now, "hits": hits, "hidden": server == "Mac" ? 1 : 0, "total": hits.count, "offset": 0, "limit": 20,
            "next_offset": NSNull(), "truncated": false, "indexed_at": "2026-12-18T14:10:00Z", "cursor": "0", "next_cursor": NSNull(),
            "filter": ["q_terms": 2, "department": NSNull(), "session": NSNull(), "role": NSNull(), "from": NSNull(), "to": NSNull()]])
    }

    static func transcript(server: String, session: String, before: String?, after: String?, now: Double) -> TranscriptPage {
        func msg(_ ago: Double, _ role: String, _ text: String) -> [String: Any] {
            ["time": "2026-12-16T13:00:00Z", "ts": now - ago * 60, "role": role, "agent_id": NSNull(), "subagent": false, "text": text]
        }
        let newest = [msg(40, "user", "Does the bridge refuse a device that is not on the vpn?"),
                      msg(39, "assistant", "Yes. Every connection runs vpn whois on the peer, and the bridge refuses any device that is not on the allow list."),
                      msg(30, "user", "Show me the audit line for a refused device."),
                      msg(29, "assistant", "[line hidden]")]
        let older = [msg(70, "user", "Start the S3 listener on the Linux server."),
                     msg(69, "assistant", "The listener is up on port 8765, read-only."),
                     msg(60, "user", "Try it from an unknown device."),
                     msg(59, "assistant", "Refused with 403, as designed. One audit line was written.")]
        let isOlder = before != nil
        let isNewer = after != nil
        return decode(TranscriptPage.self, [
            "generated_at": now, "session_id": session, "department": "workshop", "server": server.lowercased(),
            "hidden_lines": isOlder || isNewer ? 0 : 1, "older_messages_cut": 0, "limit": 200,
            "before_cursor": isOlder ? NSNull() : "c1.older", "after_cursor": "c1.newer", "partial": false,
            "subagent_files_skipped": 0, "messages": isNewer ? [] : (isOlder ? older : newest)])
    }

    // MARK: Audit

    static func audit(server: String, now: Double) -> AuditPage {
        func row(_ minAgo: Double, _ device: String, _ srv: String, _ session: String, _ action: String, _ tier: Int,
                 _ text: String, _ result: String) -> [String: Any] {
            ["ts": now - minAgo * 60, "event": "control", "device": device, "server": srv, "terminal_id": session,
             "action": action, "tier": String(tier), "text": text, "result": result]
        }
        let rows: [[String: Any]] = server == "Linux" ? [
            row(5, "iPhone", "Linux", "lab-monitor", "approve", 2, "sudo systemctl enable --now agent-bridge", "sent, approved"),
            row(11, "iPad", "Linux", "coordinator", "voice", 1, "'Ask Coordinator to read me today's Journal...'", "sent after check"),
            row(16, "iPhone", "Mac", "intake", "typed", 1, "sk-ant...", "refused: looks like a secret"),
        ] : [
            row(7, "Mac app", "Mac", "demo-sim E10", "typed", 1, "'continue'", "sent"),
            row(23, "Mac app", "Mac", "demo-sim E9", "edit", 2, "'yes, but only the backup folder'", "sent"),
            row(40, "iPad", "Mac", "agent-console PM", "approve", 2, "git add notes/agent-console-mockups", "pending"),
        ]
        return decode(AuditPage.self, ["rows": rows, "count": rows.count, "next_cursor": NSNull(), "malformed_skipped": 0,
                                       "limit": 100, "max_page": 500, "filter": [String: Any](), "server_id": server.lowercased()])
    }

    // MARK: Coordinator

    static func coordinatorOutbox(now: Double) -> [CoordinatorMessage] {
        [CoordinatorMessage(id: "h1", time: now - 3 * 3600,
                     text: "E10 has had no output for 14 minutes, so I marked it stalled. E9 and E11 are working. S3 is waiting on you: may the bridge prototype run on the Linux server? Nobody has opened that question yet."),
         CoordinatorMessage(id: "h2", time: now - 25 * 60,
                     text: "Yes. The S3 listener ran and the whois check refused the unknown device, as designed."),
         CoordinatorMessage(id: "h3", time: now - 4 * 60,
                     text: "Journal for 16 Dec is built and ready to read aloud once the Linux server move is done.")]
    }
}
