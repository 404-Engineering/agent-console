import Foundation
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

private let now = Date(timeIntervalSince1970: 1_797_606_000)
private var utc: Calendar {
    var c = Calendar(identifier: .gregorian)
    c.timeZone = TimeZone(identifier: "UTC")!
    return c
}

@Suite("Read failures")
struct ReadFailureTests {
    @Test func rateLimitedShowsRetryAfter() {
        let f = ReadFailure.from(BridgeError.rateLimited(retryAfter: 22.2, body: nil))
        #expect(f == .rateLimited(seconds: 23))
        #expect(f.text == "Too many requests. Try again in 23 s.")
    }
    @Test func olderThanRetentionIs410() {
        let body = try? JSONDecoder().decode(ErrorBody.self, from: Data(#"{"error":"older_than_retention","retention_days":90}"#.utf8))
        #expect(ReadFailure.from(BridgeError.http(status: 410, body: body)) == .olderThanRetention(days: 90))
        #expect(ReadFailure.from(BridgeError.http(status: 410, body: nil)) == .olderThanRetention(days: 90))
        #expect(ReadFailure.olderThanRetention(days: 90).text.contains("older than 90 days"))
    }
    @Test func otherStatuses() {
        #expect(ReadFailure.from(BridgeError.http(status: 404, body: nil)) == .notFound)
        #expect(ReadFailure.from(BridgeError.http(status: 503, body: nil)) == .unavailable)
        #expect(ReadFailure.from(BridgeError.transport("x")) == .other("The bridge could not be reached."))
    }
}

@Suite("Kanban")
struct KanbanLogicTests {
    private func board() -> KanbanBoardData {
        let r = PreviewMB3a.kanban(server: "Linux", now: now.timeIntervalSince1970)
        return KanbanLogic.merge([("Linux", r)])
    }

    @Test func fiveColumnsInOrderWithAllCards() {
        let b = board()
        #expect(b.columns.map(\.name.wire) == ["Brief written", "Running", "Waiting on you", "Done", "Committed or pushed"])
        #expect(b.total == 13)
        #expect(b.projects == ["agent-console", "demo-sim"])
    }

    @Test func projectFilter() {
        let b = KanbanLogic.filter(board(), project: "demo-sim")
        #expect(b.total == 3)
        #expect(KanbanLogic.filter(board(), project: nil).total == 13)
    }

    @Test func mergeJoinsServersNewestFirst() {
        let r = PreviewMB3a.kanban(server: "Linux", now: now.timeIntervalSince1970)
        let b = KanbanLogic.merge([("Linux", r), ("Other", r)])
        #expect(b.total == 26)
        #expect(Set(b.columns.flatMap(\.cards).map(\.server)) == ["Linux", "Other"])
        let running = b.columns[1].cards.compactMap(\.card.updatedAt)
        #expect(running == running.sorted(by: >))
    }

    @Test func chipPerColumnAndGuess() {
        let b = board()
        let byName = Dictionary(uniqueKeysWithValues: b.columns.flatMap(\.cards).map { ($0.card.name, $0.card) })
        #expect(KanbanLogic.chip(for: byName["agent-console-d3-r2-city"]!).text == "Not started")
        let wait = KanbanLogic.chip(for: byName["agent-console-s3-linux-spike"]!)
        #expect(wait.text == "Needs you" && wait.indicator.role == .amber && wait.indicator.blinking)
        #expect(KanbanLogic.chip(for: byName["agent-console-mb2d-board"]!).text == "Pushed")
        #expect(byName["agent-console-d3-r2-city"]!.placementGuessed)
        #expect(!byName["agent-console-mb2d-board"]!.placementGuessed)
        #expect(KanbanLogic.guessNote(byName["agent-console-d3-r2-city"]!) == "Placement guessed")
        #expect(KanbanLogic.guessNote(byName["agent-console-mb2d-board"]!) == nil)
        #expect(b.guessedCount == 12)
    }

    @Test func failedExitCodeOutranksColumn() throws {
        var card = board().columns[3].cards[0].card
        card.exitCode = 2
        let c = KanbanLogic.chip(for: card)
        #expect(c.indicator.role == .red && c.text == "Failed (exit 2)")
    }

    @Test func engineerLineAndAges() {
        let b = board()
        let d5 = b.columns[1].cards.first { $0.card.engineer == "D5" }!.card
        #expect(KanbanLogic.engineerLine(d5, now: now) == "Engineer D5 · started 2 min")
        let s3 = b.columns[2].cards.first { $0.card.engineer == "S3" }!.card
        #expect(KanbanLogic.engineerLine(s3, now: now) == "Engineer S3 · report 1 h")
        #expect(KanbanLogic.shortAge(30) == "30 s" && KanbanLogic.shortAge(3 * 86_400) == "3 d")
    }

    @Test func sessionIsFoundByTerminalId() {
        let model = AppModel.preview()
        let e10 = board().columns[1].cards.first { $0.card.engineer == "E10" }!.card
        #expect(KanbanLogic.session(for: e10, server: "Linux", in: model.rows)?.key.terminalId == "term_mac4")
        let d3 = board().columns[0].cards[0].card
        #expect(KanbanLogic.session(for: d3, server: "Linux", in: model.rows) == nil)
    }
}

@Suite("Journal")
struct JournalLogicTests {
    @Test func parsesSectionsAndBullets() {
        let day = PreviewMB3a.journalDay(server: "Linux", date: "2026-12-18")
        let p = JournalLogic.parse(day.markdown)
        #expect(p.title.hasPrefix("Journal, 2026-12-18"))
        #expect(p.sections.map(\.title) == ["What each department did", "Decisions made", "Jobs", "Alerts",
                                            "Through the app", "Still waiting on you"])
        let depts = p.sections[0].items
        #expect(depts.count == 3 && depts[0].label == "workshop")
        #expect(depts[0].text.hasPrefix("4 engineers started"))
        #expect(p.wordCount > 80 && p.wordCount < 350)
    }

    @Test func emptySectionsAreRecognised() {
        let p = JournalLogic.parse("# J\n\n## Alerts\nNone.\n\n## Jobs\nNo job runs recorded.\n\n## Decisions made\n- one.\n")
        #expect(p.sections[0].isEmpty && p.sections[1].isEmpty && !p.sections[2].isEmpty)
    }

    @Test func dayLabelsAndMerge() {
        #expect(JournalLogic.dayLabel("2026-12-18") == "Fri 18 Dec")
        #expect(JournalLogic.dayLabel("nonsense") == "nonsense")
        func list(_ days: String) -> JournalList {
            try! JSONDecoder().decode(JournalList.self, from: Data(
                #"{"today":"2026-12-18","total":2,"limit":60,"offset":0,"days":\#(days)}"#.utf8))
        }
        let a = list(#"["2026-12-18","2026-12-10"]"#)
        let b = list(#"["2026-12-18","2026-12-12"]"#)
        let m = JournalLogic.mergeDays([a, b])
        #expect(m.today == "2026-12-18")
        #expect(m.days == ["2026-12-18", "2026-12-12", "2026-12-10"])
        #expect(JournalLogic.readTime(words: 350) == "About 2 min")
        #expect(JournalLogic.readTime(words: 10) == "About 1 min")
    }
}

@Suite("Search and transcripts")
struct SearchLogicTests {
    private func results() -> SearchResults {
        let linux = PreviewMB3a.search(server: "Linux", query: SearchQuery(q: "bridge whois"), now: now.timeIntervalSince1970)
        let mac = PreviewMB3a.search(server: "Mac", query: SearchQuery(q: "bridge whois"), now: now.timeIntervalSince1970)
        return SearchLogic.merge([("Linux", linux), ("Mac", mac)])
    }

    @Test func queryHasDateOnlyFromAndNoQueryTextLeakage() {
        var f = SearchFilters(text: " bridge whois ", department: "workshop", range: .last7)
        let q = SearchLogic.query(f, now: now, calendar: utc)
        #expect(q.q == "bridge whois" && q.department == "workshop")
        #expect(q.from == "2026-12-11" && q.to == nil && q.limit == 20)
        f.range = .any
        #expect(SearchLogic.query(f, now: now, calendar: utc).from == nil)
    }

    @Test func mergeCountsPerServerAndHidden() {
        let r = results()
        #expect(r.hits.count == 6)
        #expect(SearchLogic.summary(r) == "6 results · Linux 2 · Mac 4")
        #expect(r.hidden == 1)
        #expect(SearchLogic.hiddenNote(r)?.hasPrefix("1 hidden") == true)
        #expect(r.hits.map(\.hit.ts) == r.hits.map(\.hit.ts).sorted(by: >))
        #expect(!r.hasMore)
    }

    @Test func chipShowsLiveStateOrFinished() {
        let rows = AppModel.preview().rows
        let r = results()
        let live = r.hits.first { $0.hit.sessionId.hasPrefix("aaaaaaaa") }!
        let c = SearchLogic.chip(for: live.hit, server: live.server, in: rows)
        #expect(c.text != "Finished")
        let old = r.hits.first { $0.hit.sessionId.hasPrefix("cccccccc") }!
        #expect(SearchLogic.chip(for: old.hit, server: old.server, in: rows).text == "Finished")
    }

    @Test func includeFinishedOffKeepsOnlyRunningSessions() {
        let rows = AppModel.preview().rows
        let r = results()
        #expect(SearchLogic.apply(includeFinished: true, to: r.hits, rows: rows).count == 6)
        #expect(SearchLogic.apply(includeFinished: false, to: r.hits, rows: rows).count == 1)
    }

    @Test func highlightMarksSearchWordsOnly() {
        let runs = SearchLogic.highlight("the bridge asks whois now", terms: ["bridge", "WHOIS"])
        #expect(runs.filter(\.match).map(\.text) == ["bridge", "whois"])
        #expect(runs.map(\.text).joined() == "the bridge asks whois now")
        #expect(SearchLogic.highlight("plain", terms: []).count == 1)
    }

    @Test func transcriptPagesGoBeforeAndAfter() {
        var t = TranscriptState(server: "Linux", sessionId: "s")
        let first = PreviewMB3a.transcript(server: "Linux", session: "s", before: nil, after: nil, now: now.timeIntervalSince1970)
        t.applyFirst(first)
        #expect(t.messages.count == 4 && t.olderCursor == "c1.older" && t.hiddenLines == 1)
        let older = PreviewMB3a.transcript(server: "Linux", session: "s", before: "c1.older", after: nil, now: now.timeIntervalSince1970)
        t.applyOlder(older)
        #expect(t.messages.count == 8 && t.olderCursor == nil)
        #expect(t.messages.first?.text == "Start the S3 listener on the Linux server.")
        #expect(t.newerCursor == "c1.newer")
        let newer = PreviewMB3a.transcript(server: "Linux", session: "s", before: nil, after: "c1.newer", now: now.timeIntervalSince1970)
        t.applyNewer(newer)   // nothing new yet: the list and the cursor stay
        #expect(t.messages.count == 8 && t.newerCursor == "c1.newer")
    }

    @Test func rateLimitedAndOldPreviewsReachTheScreenAsFailures() async {
        let limited = BridgeReads.preview(.rateLimited)
        do { _ = try await limited.search("Linux", SearchQuery(q: "x")); Issue.record("expected 429") }
        catch { #expect(ReadFailure.from(error) == .rateLimited(seconds: 23)) }
        let old = BridgeReads.preview(.olderThanRetention)
        do { _ = try await old.transcript("Linux", "s", nil, nil, 200); Issue.record("expected 410") }
        catch { #expect(ReadFailure.from(error) == .olderThanRetention(days: 90)) }
    }
}

@Suite("Coordinator")
struct CoordinatorLogicTests {
    @Test func previewCoordinatorIsLocatedOnTheLinux() {
        let m = AppModel.preview()
        let l = CoordinatorLogic.location(rows: m.rows)
        #expect(l?.server == "Linux" && l?.stateText == "Working")
        #expect(CoordinatorLogic.location(rows: []) == nil)
    }

    @Test func routesComeFromCanRouteToEdges() {
        let m = AppModel.preview()
        let routes = CoordinatorLogic.routes(graph: m.graph, rows: m.rows)
        #expect(routes.count >= 3)
        #expect(routes.contains { $0.label.lowercased().contains("workshop") && $0.sessionCount > 0 })
        #expect(CoordinatorLogic.routes(graph: nil, rows: []).isEmpty)
    }

    @Test func chatIsOldestFirst() {
        let chat = CoordinatorLogic.chat(PreviewMB3a.coordinatorOutbox(now: now.timeIntervalSince1970).reversed())
        #expect(chat.map(\.id) == ["h1", "h2", "h3"])
    }

    @Test func tasksListHerSessionAndHerQuestions() {
        let m = AppModel.preview()
        let tasks = CoordinatorLogic.tasks(rows: m.rows, waiting: m.waiting, now: now)
        #expect(tasks.first?.stateText == "Working")
    }
}

@Suite("Audit")
struct AuditLogicTests {
    private func table() -> AuditTable {
        let t = now.timeIntervalSince1970
        return AuditLogic.merge([("Linux", PreviewMB3a.audit(server: "Linux", now: t)), ("Mac", PreviewMB3a.audit(server: "Mac", now: t))])
    }

    @Test func rowsMergeNewestFirst() {
        let t = table()
        #expect(t.lines.count == 6)
        #expect(t.lines.compactMap(\.time) == t.lines.compactMap(\.time).sorted(by: >))
        #expect(t.lines.first?.action == "approve" && t.lines.first?.tier == "Tier 2")
        #expect(t.devices == ["Mac app", "iPad", "iPhone"])
    }

    @Test func resultColours() {
        #expect(AuditLogic.resultStyle("refused: looks like a secret").indicator.role == .red)
        #expect(AuditLogic.resultStyle("sent, approved").indicator.role == .green)
        #expect(AuditLogic.resultStyle("pending").indicator.role == .amber)
        #expect(AuditLogic.resultStyle("???").indicator.role == .unlit)
    }

    @Test func filterBecomesBridgeQuery() {
        var f = AuditFilters(device: "iPhone", tier: "2", range: .today)
        let q = AuditLogic.filter(f, now: now, cursor: "2026-12:4096", calendar: utc)
        #expect(q.device == ["iPhone"] && q.tier == ["2"] && q.server.isEmpty)
        #expect(q.since == "2026-12-18" && q.cursor == "2026-12:4096")
        f.range = .any
        #expect(AuditLogic.filter(f, now: now, calendar: utc).since == nil)
    }

    @Test func tierAsNumberOrText() throws {
        let row = try JSONDecoder().decode(AuditRow.self, from: Data(#"{"ts":1797606000,"tier":2,"action":"typed","result":"sent"}"#.utf8))
        let l = AuditLogic.line(row, server: "Mac", index: 0)
        #expect(l.tier == "Tier 2" && l.action == "typed" && l.text == "-")
    }
}
