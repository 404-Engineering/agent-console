import Foundation
import AgentConsoleKit

/// Pure logic for the Usage screen's 24-hour graph and its list of past floor events.
nonisolated enum UsageHistoryLogic {
    /// A break in the readings longer than this ends the line (the watcher records about every 15 s,
    /// and the bridge may thin them into buckets, so a long gap means no data, not a flat line).
    static let gap: TimeInterval = 45 * 60

    enum Series { case fiveHour, weekly }

    /// One point on the graph: `x` is 0 (the window's start) to 1 (now), `y` is 0 to 1 of 0 to 100 %.
    struct Point: Equatable { var x: Double; var y: Double; var t: Double; var pct: Double }

    /// The lines to draw for one series. Readings outside the window or with no percentage are dropped,
    /// and a gap longer than `gap` starts a new segment.
    static func segments(_ readings: [UsageReading], series: Series, hours: Int, now: Date) -> [[Point]] {
        let end = now.timeIntervalSince1970
        let span = Double(hours) * 3600
        let start = end - span
        var out: [[Point]] = []
        var current: [Point] = []
        var last: Double?
        for r in readings.sorted(by: { $0.t < $1.t }) where r.t >= start && r.t <= end {
            let pct: Double? = series == .fiveHour ? r.fiveHourPct : r.weeklyPct
            guard let pct else {
                if !current.isEmpty { out.append(current); current = [] }
                last = nil
                continue
            }
            if let l = last, r.t - l > gap, !current.isEmpty { out.append(current); current = [] }
            current.append(Point(x: (r.t - start) / span, y: min(max(pct / 100, 0), 1), t: r.t, pct: pct))
            last = r.t
        }
        if !current.isEmpty { out.append(current) }
        return out
    }

    /// Where an event sits along the time axis, 0 to 1; nil when outside the window.
    static func x(of t: Double, hours: Int, now: Date) -> Double? {
        let end = now.timeIntervalSince1970
        let span = Double(hours) * 3600
        let x = (t - (end - span)) / span
        return (0...1).contains(x) ? x : nil
    }

    struct EventLine: Equatable, Identifiable {
        var id: Int
        var text: String
        var icon: String
        var indicator: Indicator
        var t: Double
    }

    /// Past floor events, newest first. Reached and pause-set are red; cleared and pause-cleared are green.
    static func eventLines(_ events: [UsageEvent]) -> [EventLine] {
        events.sorted { $0.t > $1.t }.enumerated().map { i, e in
            let floor = e.floor.map { UsageLogic.floorName(UsageFloor(wire: $0)) } ?? ""
            func pcts() -> String {
                [e.fiveHourPct.map { "5-hour \(Int($0.rounded()))%" }, e.weeklyPct.map { "weekly \(Int($0.rounded()))%" }]
                    .compactMap { $0 }.joined(separator: ", ")
            }
            switch e.kind {
            case .floorReached:
                return EventLine(id: i, text: "\(floor) floor reached (\(pcts()))", icon: "exclamationmark.triangle.fill",
                                 indicator: Indicator(role: .red), t: e.t)
            case .floorCleared:
                return EventLine(id: i, text: "\(floor) floor cleared (\(pcts()))", icon: "checkmark.circle",
                                 indicator: Indicator(role: .green), t: e.t)
            case .pauseSet:
                return EventLine(id: i, text: "Pause flag set", icon: "pause.circle.fill",
                                 indicator: Indicator(role: .red), t: e.t)
            case .pauseCleared:
                return EventLine(id: i, text: "Pause flag cleared", icon: "play.circle",
                                 indicator: Indicator(role: .green), t: e.t)
            case .unknown(let s):
                return EventLine(id: i, text: s, icon: "questionmark.circle",
                                 indicator: Indicator(role: .unlit), t: e.t)
            }
        }
    }
}
