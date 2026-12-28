import Foundation
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

private let previewNow = Date(timeIntervalSince1970: 1_797_606_000)

@Suite("MB3a polish")
struct PolishTests {
    @Test func resetTextHandlesNumberStringMillisAndNull() {
        #expect(UsageLogic.resetText(.number(1_797_614_280), now: previewNow).contains("in 2 h"))
        #expect(UsageLogic.resetText(.string("2026-12-22T14:00:00Z"), now: previewNow).contains("in "))
        // milliseconds and numbers written as text are read too
        #expect(UsageLogic.resetDate(.number(1_797_614_280_000)) == Date(timeIntervalSince1970: 1_797_614_280))
        #expect(UsageLogic.resetDate(.string("1797614280")) == Date(timeIntervalSince1970: 1_797_614_280))
        // null is "not reported", not "unknown"
        #expect(UsageLogic.resetText(.null, now: previewNow) == "not reported")
        #expect(UsageLogic.resetText(nil, now: previewNow) == "not reported")
    }

    @Test func previewUsageHasResetTimes() {
        let u = AppModel.preview().usage
        #expect(UsageLogic.resetDate(u?.fiveHourResetsAt) != nil)
        #expect(UsageLogic.resetDate(u?.weeklyResetsAt) != nil)
    }

    @Test func previewJobsHaveDifferentNextFires() {
        let nexts = Set(AppModel.preview().jobs.compactMap(\.nextExpectedAt))
        #expect(nexts.count >= 6)
    }

    @Test func usageSegmentsBreakOnGapsAndDropOutsideWindow() {
        let n = previewNow.timeIntervalSince1970
        let r = [
            UsageReading(t: n - 30 * 3600, fiveHourPct: 5, weeklyPct: 5),      // outside the 24 h window
            UsageReading(t: n - 3 * 3600, fiveHourPct: 10, weeklyPct: 20),
            UsageReading(t: n - 3 * 3600 + 900, fiveHourPct: 12, weeklyPct: 20),
            UsageReading(t: n - 1 * 3600, fiveHourPct: 30, weeklyPct: nil),   // after a 1 h 45 min gap
        ]
        let five = UsageHistoryLogic.segments(r, series: .fiveHour, hours: 24, now: previewNow)
        #expect(five.count == 2)
        #expect(five[0].count == 2 && five[1].count == 1)
        #expect(abs(five[1][0].y - 0.30) < 1e-9)
        #expect(five[1][0].x > five[0][1].x && five[1][0].x <= 1)
        // a missing percentage ends the weekly line
        let week = UsageHistoryLogic.segments(r, series: .weekly, hours: 24, now: previewNow)
        #expect(week.count == 1 && week[0].count == 2)
    }

    @Test func eventLinesAreNewestFirstWithColours() {
        let lines = UsageHistoryLogic.eventLines(AppModel.previewUsageHistory().events)
        #expect(lines.count == 4)
        #expect(lines.first?.t ?? 0 >= lines.last?.t ?? 0)
        let reached = lines.first { $0.text.contains("floor reached") }
        #expect(reached?.text.hasPrefix("5-hour floor reached") == true)
        #expect(reached?.indicator.role == .red)
        #expect(lines.first { $0.text == "Pause flag cleared" }?.indicator.role == .green)
        #expect(Set(lines.map(\.id)).count == lines.count)
    }

    @Test func eventPositionIsInsideWindowOnly() {
        let n = previewNow.timeIntervalSince1970
        #expect(UsageHistoryLogic.x(of: n, hours: 24, now: previewNow) == 1)
        #expect(UsageHistoryLogic.x(of: n - 12 * 3600, hours: 24, now: previewNow) == 0.5)
        #expect(UsageHistoryLogic.x(of: n - 25 * 3600, hours: 24, now: previewNow) == nil)
    }
}
