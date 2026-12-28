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

private func makeJob(status: String = "ok", kind: String = "launchd", dup: Int = 0, expires: Double? = nil,
                     fires: [(secondsAgo: Double, status: String)] = []) -> Job {
    let f = fires.map { ["expected_at": now.timeIntervalSince1970 - $0.secondsAgo, "status": $0.status] as [String: Any] }
    let d: [String: Any] = ["id": "j", "label": "job", "server_id": "mac", "kind": kind, "duplicate_runs": dup,
                            "status": status, "fires": f, "expires_at": expires.map { $0 as Any } ?? NSNull()]
    return try! JSONDecoder().decode(Job.self, from: JSONSerialization.data(withJSONObject: d))
}

@Suite("Job logic")
struct JobLogicTests {
    @Test func chipPerStatus() {
        #expect(JobLogic.chip(for: .ok).text == "Fired")
        #expect(JobLogic.chip(for: .late).indicator.role == .amber)
        #expect(JobLogic.chip(for: .missed).indicator.role == .red)
        #expect(JobLogic.chip(for: .pending).text == "Due later")
        #expect(JobLogic.chip(for: .unknown("x")).text == "Not expected")
    }

    @Test func duplicateOutranksStatus() {
        let chip = JobLogic.chip(for: makeJob(status: "ok", dup: 1))
        #expect(chip.text == "Duplicate run")
        #expect(chip.indicator.role == .red)
    }

    @Test func statsCountToday() {
        let jobs = [
            makeJob(status: "late", fires: [(60, "ok"), (86_400 * 3, "ok")]),
            makeJob(status: "ok", kind: "session-cron", expires: now.timeIntervalSince1970 + 3600, fires: [(120, "running")]),
        ]
        let s = JobLogic.stats(jobs, now: now, calendar: utc)
        #expect(s.firedToday == 2)
        #expect(s.late == 1)
        #expect(s.expiringSessionCrons == 1)
    }

    @Test func missedThisWeekIgnoresOlderWeeks() {
        let jobs = [makeJob(fires: [(60, "missed"), (86_400 * 20, "missed")])]
        #expect(JobLogic.stats(jobs, now: now, calendar: utc).missedThisWeek == 1)
    }

    @Test func stripHas14DaysAndWorstWins() {
        let job = makeJob(fires: [(60, "ok"), (120, "missed"), (86_400 * 2, "ok")])
        let strip = JobLogic.strip(job, now: now, calendar: utc)
        #expect(strip.count == 14)
        #expect(strip[13] == .missed)          // today: missed beats ok
        #expect(strip[11] == .ok)              // two days ago
        #expect(strip[0] == nil)
    }

    @Test func remainingText() {
        let t = now.timeIntervalSince1970
        #expect(JobLogic.remaining(until: t + 19 * 3600, now: now) == "in 19 h")
        #expect(JobLogic.remaining(until: t + 3 * 86_400 + 20 * 3600, now: now) == "in 3 d 20 h")
        #expect(JobLogic.remaining(until: t + 600, now: now) == "in 10 min")
        #expect(JobLogic.remaining(until: t - 5, now: now) == "expired")
        #expect(JobLogic.remaining(until: nil, now: now) == "no time set")
    }

    @Test func lastFireSkipsFuture() {
        let job = makeJob(fires: [(100, "ok"), (-100, "pending"), (5000, "ok")])
        #expect(JobLogic.lastFire(job, now: now)?.expectedAt == now.timeIntervalSince1970 - 100)
    }
}

@Suite("Gauge maths")
struct GaugeMathTests {
    @Test func fractionClamps() {
        #expect(GaugeMath.fraction(71) == 0.71)
        #expect(GaugeMath.fraction(150) == 1)
        #expect(GaugeMath.fraction(-4) == 0)
        #expect(GaugeMath.fraction(nil) == 0)
    }

    @Test func pointsToFloor() {
        #expect(GaugeMath.pointsToFloor(71, floor: 85) == 14)
        #expect(GaugeMath.pointsToFloor(58, floor: 80) == 22)
        #expect(GaugeMath.pointsToFloor(90, floor: 85) == 0)
        #expect(GaugeMath.pointsToFloor(nil, floor: 85) == nil)
    }

    @Test func atFloorIsInclusive() {
        #expect(GaugeMath.atFloor(85, floor: 85))
        #expect(!GaugeMath.atFloor(84.9, floor: 85))
    }

    @Test func arcPointEnds() {
        let left = GaugeMath.arcPoint(0), mid = GaugeMath.arcPoint(0.5), right = GaugeMath.arcPoint(1)
        #expect(abs(left.x + 1) < 1e-9 && abs(left.y) < 1e-9)
        #expect(abs(mid.x) < 1e-9 && abs(mid.y - 1) < 1e-9)
        #expect(abs(right.x - 1) < 1e-9 && abs(right.y) < 1e-9)
    }
}

@Suite("Usage staleness")
struct UsageLogicTests {
    private func usage(state: String = "ok", takenAgo: Double?, five: Double? = 58, weekly: Double? = 71) -> Usage {
        var d: [String: Any] = ["generated_at": now.timeIntervalSince1970, "state": state, "at_floor": [],
                                "pause_recommended": false, "paused": false,
                                "floors": ["weekly_pct": 85, "five_hour_pct": 80]]
        if let takenAgo { d["taken_at"] = now.timeIntervalSince1970 - takenAgo }
        if let five { d["five_hour_pct"] = five }
        if let weekly { d["weekly_pct"] = weekly }
        return try! JSONDecoder().decode(Usage.self, from: JSONSerialization.data(withJSONObject: d))
    }

    @Test func greyAfterFifteenMinutes() {
        #expect(!UsageLogic.isGrey(usage(takenAgo: 14 * 60), now: now))
        #expect(UsageLogic.isGrey(usage(takenAgo: 16 * 60), now: now))
        #expect(UsageLogic.isGrey(usage(state: "stale", takenAgo: 60), now: now))
    }

    @Test func noSourceIsNotGreyAndHasNoReading() {
        let u = usage(state: "no_source", takenAgo: nil, five: nil, weekly: nil)
        #expect(!UsageLogic.hasReading(u))
        #expect(!UsageLogic.isGrey(u, now: now))
        #expect(!UsageLogic.hasReading(nil))
    }

    @Test func ageText() {
        #expect(UsageLogic.ageText(30) == "30 s ago")
        #expect(UsageLogic.ageText(240) == "4 min ago")
        #expect(UsageLogic.ageText(7200) == "2 h ago")
        #expect(UsageLogic.ageText(nil) == "unknown age")
    }

    @Test func resetDateAcceptsNumberAndString() {
        #expect(UsageLogic.resetDate(.number(1_797_700_000)) == Date(timeIntervalSince1970: 1_797_700_000))
        #expect(UsageLogic.resetDate(.string("2026-12-21T09:00:00Z")) != nil)
        #expect(UsageLogic.resetDate(.string("soon")) == nil)
        #expect(UsageLogic.resetDate(nil) == nil)
    }
}

@Suite("Waiting and servers")
struct WaitingServerTests {
    private func item(_ kind: String, _ options: [String], created: Double = 0, status: String = "open") -> WaitingItem {
        let d: [String: Any] = ["id": "x", "status": status, "kind": kind, "from": "eng", "created": created, "options": options]
        return try! JSONDecoder().decode(WaitingItem.self, from: JSONSerialization.data(withJSONObject: d))
    }

    @Test func recommendedComesFromTheBridgeNotAGuess() {
        // No `recommended` field: nothing is flagged.
        let plain = WaitingLogic.options(item("decision", ["Yes", "No"]))
        #expect(plain.map(\.recommended) == [false, false])
        var withRec = item("decision", ["No", "Yes"])
        withRec.recommended = "Yes"
        #expect(WaitingLogic.options(withRec).map(\.recommended) == [false, true])
    }

    @Test func typedAnswerFollowsTheBridgesFreeTextFlag() {
        var i = item("decision", ["Yes", "No"])
        #expect(WaitingLogic.offersTyping(i) == false)          // older bridge, options given: pick one
        i.freeText = true
        #expect(WaitingLogic.offersTyping(i) == true)           // options plus a typed answer ("Other…")
        i.freeText = false
        #expect(WaitingLogic.offersTyping(i) == false)
        var noOptions = item("question", [])
        #expect(WaitingLogic.offersTyping(noOptions) == true)   // omitted flag, no options: type it
        noOptions.freeText = false
        #expect(WaitingLogic.offersTyping(noOptions) == false)
        // And it decodes from the wire name.
        let wire = try! JSONDecoder().decode(WaitingItem.self, from: Data(#"{"id":"w","status":"open","kind":"question","from":"e","free_text":true}"#.utf8))
        #expect(wire.freeText == true)
    }

    @Test func seenComesFromSeenAt() {
        var i = item("question", ["a"])
        #expect(WaitingRow(server: "Linux", item: i).seen == false)
        i.seenAt = 1_797_600_000
        #expect(WaitingRow(server: "Linux", item: i).seen == true)
    }

    @Test func columnsFilterAndSort() {
        let rows = [
            WaitingRow(server: "Linux", item: item("question", ["a"], created: 20)),
            WaitingRow(server: "Linux", item: item("question", ["a"], created: 10)),
            WaitingRow(server: "Linux", item: item("decision", ["a"], created: 5)),
            WaitingRow(server: "Linux", item: item("question", ["a"], created: 1, status: "answered")),
        ]
        let q = WaitingLogic.column(rows, kind: .question)
        #expect(q.count == 2)
        #expect(q.first?.item.created == 10)
    }

    @Test func splitBody() {
        #expect(WaitingLogic.split("Title\nmore\ndetail").title == "Title")
        #expect(WaitingLogic.split("Title\nmore\ndetail").detail == "more\ndetail")
        #expect(WaitingLogic.split(nil).title == "No text")
    }

    @Test func serverDetailText() {
        let up = ServerDetail(name: "Mac", link: .up, healthOK: true, version: "1", readOnly: true, lastContact: now, peers: [])
        #expect(up.healthText == "Healthy" && up.readOnlyText == "read-only")
        let down = ServerDetail(name: "Linux", link: .down, healthOK: nil, version: nil, readOnly: nil, lastContact: nil, peers: [])
        #expect(down.healthText == "Not reachable" && down.healthIndicator.dimmed)
        let none = ServerDetail(name: "X", link: .notConfigured, healthOK: nil, version: nil, readOnly: nil, lastContact: nil, peers: [])
        #expect(none.healthText == "Not configured")
        #expect(ServerDetail.peerText(.asleep) == "asleep")
    }
}

@Suite("Overview fixes")
struct OverviewFixTests {
    @Test func duplicateAttentionIsRed() {
        let model = AppModel.preview()
        let dups = model.attention.filter { $0.cause == .duplicate }
        #expect(!dups.isEmpty)
        #expect(dups.allSatisfy { $0.indicator.role == .red })
    }

    @Test func secretPromptIsMasked() {
        let card = PromptCard(kind: .permission, title: "t", text: "token=abc", options: [], promptHash: "h", secretSuspected: true)
        #expect(!SessionText.promptBody(card).contains("abc"))
    }
}
