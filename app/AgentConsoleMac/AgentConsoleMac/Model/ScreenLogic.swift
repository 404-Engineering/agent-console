import Foundation
import AgentConsoleKit

// Pure logic for the Jobs, Waiting, Usage and Servers screens. No SwiftUI, so it is unit-tested.

// MARK: Jobs

/// What a job row shows as its state chip.
nonisolated struct JobChip: Equatable {
    var text: String
    var icon: String
    var indicator: Indicator
}

nonisolated enum JobLogic {
    /// A duplicate run outranks the job's own status: two runs is a problem even when both fired.
    static func chip(for job: Job) -> JobChip {
        if job.duplicateRuns > 0 { return JobChip(text: "Duplicate run", icon: "square.on.square", indicator: Indicator(role: .red)) }
        return chip(for: job.status)
    }

    static func chip(for status: JobStatus) -> JobChip {
        let ind = IndicatorRules.indicator(for: status)
        switch status {
        case .ok: return JobChip(text: "Fired", icon: "checkmark.circle", indicator: ind)
        case .running: return JobChip(text: "Running", icon: "play.circle", indicator: ind)
        case .pending: return JobChip(text: "Due later", icon: "clock", indicator: ind)
        case .late: return JobChip(text: "Late", icon: "clock.badge.exclamationmark", indicator: ind)
        case .missed: return JobChip(text: "Missed", icon: "xmark.octagon", indicator: ind)
        case .failed: return JobChip(text: "Failed", icon: "exclamationmark.triangle", indicator: ind)
        case .unknown: return JobChip(text: "Not expected", icon: "questionmark.circle", indicator: ind)
        }
    }

    /// Fires that count as "started": the evidence of a start decides.
    static func isFired(_ s: JobStatus) -> Bool {
        switch s {
        case .ok, .running, .failed, .late: true
        default: false
        }
    }

    struct Stats: Equatable {
        var firedToday = 0
        var late = 0
        var missedThisWeek = 0
        var expiringSessionCrons = 0
    }

    /// The four big numbers. "Late" counts jobs that are late now; "missed this week" counts missed fires
    /// since the start of the calendar week; session crons expire within 7 days of `now` or have an expiry.
    static func stats(_ jobs: [Job], now: Date, calendar: Calendar = .current) -> Stats {
        var s = Stats()
        let week = calendar.dateInterval(of: .weekOfYear, for: now)
        for job in jobs {
            if job.status == .late { s.late += 1 }
            if job.kind == .sessionCron, job.expiresAt != nil { s.expiringSessionCrons += 1 }
            for fire in job.fires {
                let t = Date(timeIntervalSince1970: fire.expectedAt)
                if isFired(fire.status), calendar.isDate(t, inSameDayAs: now) { s.firedToday += 1 }
                if fire.status == .missed, let week, week.contains(t) { s.missedThisWeek += 1 }
            }
        }
        return s
    }

    /// 14 marks, oldest first, the last one is today. Each day shows the worst fire that day, or nil.
    static func strip(_ job: Job, now: Date, days: Int = 14, calendar: Calendar = .current) -> [JobStatus?] {
        let today = calendar.startOfDay(for: now)
        return (0..<days).map { i in
            let day = calendar.date(byAdding: .day, value: -(days - 1 - i), to: today)!
            let fires = job.fires.filter { calendar.isDate(Date(timeIntervalSince1970: $0.expectedAt), inSameDayAs: day) }
            return fires.map(\.status).min { rank($0) < rank($1) }
        }
    }

    /// Lower is worse.
    static func rank(_ s: JobStatus) -> Int {
        switch s {
        case .missed: 0
        case .failed: 1
        case .late: 2
        case .running: 3
        case .ok: 4
        case .pending: 5
        case .unknown: 6
        }
    }

    /// The latest fire that has started, for the "last fire" column.
    static func lastFire(_ job: Job, now: Date) -> Fire? {
        job.fires.filter { $0.expectedAt <= now.timeIntervalSince1970 && $0.status != .pending }
            .max { $0.expectedAt < $1.expectedAt }
    }

    /// "in 19 h", "in 3 d 20 h", "in 12 min", or "expired".
    static func remaining(until epoch: Double?, now: Date) -> String {
        guard let epoch else { return "no time set" }
        let s = Int(epoch - now.timeIntervalSince1970)
        if s <= 0 { return "expired" }
        if s < 3600 { return "in \(max(1, s / 60)) min" }
        if s < 86_400 { return "in \(s / 3600) h" }
        return "in \(s / 86_400) d \((s % 86_400) / 3600) h"
    }
}

// MARK: Usage gauge

nonisolated enum GaugeMath {
    /// How full the gauge is, 0 to 1. No reading is 0.
    static func fraction(_ pct: Double?) -> Double { min(max((pct ?? 0) / 100, 0), 1) }

    /// Where the floor tick sits, 0 to 1.
    static func floorFraction(_ floor: Double) -> Double { min(max(floor / 100, 0), 1) }

    static func atFloor(_ pct: Double?, floor: Double) -> Bool { (pct ?? 0) >= floor }

    /// Points left before the floor, never negative. Nil without a reading.
    static func pointsToFloor(_ pct: Double?, floor: Double) -> Int? {
        guard let pct else { return nil }
        return max(0, Int((floor - pct).rounded(.down)))
    }

    /// Angle of the arc, as a point on a half circle: 0 is the left end, 1 the right end.
    /// Returns (x, y) in a unit circle of radius 1 centred on (0, 0), y up.
    static func arcPoint(_ fraction: Double) -> (x: Double, y: Double) {
        let a = Double.pi * (1 - min(max(fraction, 0), 1))
        return (cos(a), sin(a))
    }
}

nonisolated enum UsageLogic {
    /// A reading older than this is greyed on the Usage screen (the Kit dims at 30 min; the screen is stricter).
    static let greyAfter: TimeInterval = 15 * 60

    static func age(_ usage: Usage, now: Date) -> TimeInterval? {
        if let t = usage.takenAt { return max(0, now.timeIntervalSince1970 - t) }
        return usage.ageS
    }

    static func isGrey(_ usage: Usage, now: Date) -> Bool {
        if case .noSource = usage.state { return false }
        if case .stale = usage.state { return true }
        guard let a = age(usage, now: now) else { return true }
        return a > greyAfter
    }

    static func hasReading(_ usage: Usage?) -> Bool {
        guard let usage else { return false }
        if case .noSource = usage.state { return false }
        return usage.fiveHourPct != nil || usage.weeklyPct != nil
    }

    static func ageText(_ seconds: TimeInterval?) -> String {
        guard let s = seconds else { return "unknown age" }
        let n = Int(s)
        if n < 60 { return "\(n) s ago" }
        if n < 3600 { return "\(n / 60) min ago" }
        if n < 86_400 { return "\(n / 3600) h ago" }
        return "\(n / 86_400) d ago"
    }

    /// The reset time the recorder wrote: a number (epoch seconds) or an ISO string, else nil.
    static func resetDate(_ value: JSONValue?) -> Date? {
        if let n = value?.numberValue { return epochDate(n) }
        if let s = value?.stringValue?.trimmingCharacters(in: .whitespaces), !s.isEmpty {
            if let n = Double(s) { return epochDate(n) }   // a number written as text
            let f = ISO8601DateFormatter()
            f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            if let d = f.date(from: s) { return d }
            f.formatOptions = [.withInternetDateTime]
            return f.date(from: s)
        }
        return nil
    }

    /// Seconds, or milliseconds when the number is too large to be seconds (after the year 5138).
    static func epochDate(_ n: Double) -> Date {
        Date(timeIntervalSince1970: n > 100_000_000_000 ? n / 1000 : n)
    }

    /// Null means the recorder wrote no reset time: say so, rather than "unknown".
    static func resetText(_ value: JSONValue?, now: Date) -> String {
        guard let d = resetDate(value) else { return "not reported" }
        let f = DateFormatter()
        f.dateFormat = "EEE d MMM, HH:mm"
        return "\(f.string(from: d)) (\(JobLogic.remaining(until: d.timeIntervalSince1970, now: now)))"
    }

    static func floorName(_ f: UsageFloor) -> String {
        switch f {
        case .weekly: "Weekly"
        case .fiveHour: "5-hour"
        case .unknown(let s): s
        }
    }
}

// MARK: Waiting

/// One open waiting item with the server it came from.
nonisolated struct WaitingRow: Identifiable, Equatable {
    var server: String
    var item: WaitingItem
    /// The Kit's real field: true once any device has marked the item seen (`seen_at`).
    var seen: Bool { item.isSeen }
    var id: String { "\(server)/\(item.id)" }
}

nonisolated enum WaitingLogic {
    /// Open items of one kind, oldest first.
    static func column(_ rows: [WaitingRow], kind: WaitingKind) -> [WaitingRow] {
        rows.filter { $0.item.status == .open && $0.item.kind.wire == kind.wire }
            .sorted { ($0.item.created ?? 0) < ($1.item.created ?? 0) }
    }

    /// The options with the bridge's `recommended` one flagged. No guess: with no `recommended`, none is flagged.
    static func options(_ item: WaitingItem) -> [AgentConsoleKit.WaitingOption] { item.optionList }

    /// Whether the card offers a typed answer: the bridge's `free_text` (SK7b). A bridge that omits it
    /// (older) is treated as before: typing is offered only when there are no options to pick.
    static func offersTyping(_ item: WaitingItem) -> Bool {
        item.freeText ?? options(item).isEmpty
    }

    static func askedAgo(_ created: Double?, now: Date) -> String {
        guard let created else { return "asked at an unknown time" }
        let s = max(0, Int(now.timeIntervalSince1970 - created))
        if s < 60 { return "asked \(s) s ago" }
        if s < 3600 { return "asked \(s / 60) min ago" }
        return "asked \(s / 3600) h ago"
    }

    /// The first line of the body is the title; the rest is detail.
    static func split(_ body: String?) -> (title: String, detail: String) {
        let lines = (body ?? "").split(separator: "\n", maxSplits: 1, omittingEmptySubsequences: true)
        return (lines.first.map(String.init) ?? "No text", lines.count > 1 ? String(lines[1]) : "")
    }
}

// MARK: Servers

nonisolated struct ServerDetail: Identifiable, Equatable {
    var name: String
    var link: LinkState
    var healthOK: Bool?
    var version: String?
    var readOnly: Bool?
    var lastContact: Date?
    var peers: [Peer]
    var id: String { name }

    var healthText: String {
        switch (link, healthOK) {
        case (.notConfigured, _): "Not configured"
        case (_, true?): "Healthy"
        case (_, false?): "Unhealthy"
        case (.down, nil): "Not reachable"
        default: "Unknown"
        }
    }
    var healthIndicator: Indicator {
        switch (link, healthOK) {
        case (.notConfigured, _): Indicator(role: .unlit)
        case (_, true?): Indicator(role: .green)
        case (_, false?): Indicator(role: .red)
        case (.down, nil): Indicator(role: .red, dimmed: true)
        default: Indicator(role: .unlit)
        }
    }
    var readOnlyText: String {
        guard let readOnly else { return "unknown" }
        return readOnly ? "read-only" : "read-write"
    }

    static func peerText(_ p: PeerStatus) -> String {
        switch p {
        case .up: "up"
        case .unreachable: "unreachable"
        case .down: "down"
        case .asleep: "asleep"
        case .unknown(let s): s
        }
    }
    static func peerIndicator(_ p: PeerStatus) -> Indicator {
        switch p {
        case .up: Indicator(role: .green)
        case .asleep: Indicator(role: .unlit)
        case .unreachable, .down: Indicator(role: .red)
        case .unknown: Indicator(role: .unlit)
        }
    }
}
