import Foundation
import AgentConsoleKit

// Pure logic for the Audit screen (read-only). Rows are loose JSON records, so every field is read defensively.

nonisolated enum AuditRange: String, CaseIterable, Identifiable, Sendable {
    case today, last7, last30, any
    var id: String { rawValue }
    var title: String {
        switch self {
        case .today: "Today"
        case .last7: "Last 7 days"
        case .last30: "Last 30 days"
        case .any: "All time"
        }
    }
}

nonisolated struct AuditFilters: Equatable, Sendable {
    var device: String?
    var server: String?
    var department: String?
    var action: String?
    var tier: String?
    var range: AuditRange = .today
}

/// One table row, as text.
nonisolated struct AuditLine: Identifiable, Equatable, Sendable {
    var id: String
    var server: String
    var time: Date?
    var timeText: String
    var device: String
    var serverText: String
    var session: String
    var action: String
    var tier: String
    var text: String
    var result: String
    var resultIcon: String
    var resultIndicator: Indicator
}

nonisolated struct AuditTable: Equatable, Sendable {
    var lines: [AuditLine] = []
    var cursors: [String: String] = [:]
    var malformedSkipped = 0
    var hasMore: Bool { !cursors.isEmpty }

    var devices: [String] { Array(Set(lines.map(\.device).filter { $0 != "-" })).sorted() }
    var actions: [String] { Array(Set(lines.map(\.action).filter { $0 != "-" })).sorted() }
}

nonisolated enum AuditLogic {
    static let tiers = ["0", "1", "2", "3", "3T"]

    /// The bridge filter: names are exact, dates are `YYYY-MM-DD`.
    static func filter(_ f: AuditFilters, now: Date, cursor: String? = nil, calendar: Calendar = .current) -> AuditFilter {
        var since: String?
        let days: Int? = switch f.range { case .today: 0; case .last7: 7; case .last30: 30; case .any: nil }
        if let days, let d = calendar.date(byAdding: .day, value: -days, to: now) {
            let fm = DateFormatter()
            fm.calendar = calendar; fm.timeZone = calendar.timeZone
            fm.locale = Locale(identifier: "en_US_POSIX"); fm.dateFormat = "yyyy-MM-dd"
            since = fm.string(from: d)
        }
        return AuditFilter(device: f.device.map { [$0] } ?? [], server: f.server.map { [$0] } ?? [],
                           department: f.department.map { [$0] } ?? [], action: f.action.map { [$0] } ?? [],
                           tier: f.tier.map { [$0] } ?? [], since: since, limit: 100, cursor: cursor)
    }

    private static func text(_ v: JSONValue?) -> String? {
        switch v {
        case .string(let s)?: s.isEmpty ? nil : s
        case .number(let n)?: n == n.rounded() ? String(Int(n)) : String(n)
        case .bool(let b)?: b ? "true" : "false"
        default: nil
        }
    }

    static func time(of row: AuditRow) -> Date? {
        if let n = row.raw["ts"]?.numberValue { return UsageLogic.epochDate(n) }
        if let s = row.raw["ts"]?.stringValue { return KanbanLogic.parseISO(s) }
        return nil
    }

    static func line(_ row: AuditRow, server: String, index: Int) -> AuditLine {
        let r = row.raw
        let t = time(of: row)
        let f = DateFormatter(); f.dateFormat = "d MMM HH:mm:ss"
        let sent = text(r["text"]) ?? text(r["keys"]).map { "keys: \($0)" } ?? text(r["option"]).map { "option: \($0)" }
            ?? text(r["prompt_text"]) ?? text(r["reason"]) ?? text(r["path"]) ?? "-"
        let result = text(r["result"]) ?? text(r["code"]) ?? text(r["status"]) ?? "-"
        let (icon, ind) = resultStyle(result)
        return AuditLine(
            id: "\(server)/\(index)/\(t?.timeIntervalSince1970 ?? 0)",
            server: server, time: t, timeText: t.map(f.string(from:)) ?? "-",
            device: text(r["device"]) ?? "-",
            serverText: text(r["server"]) ?? text(r["server_id"]) ?? server,
            session: text(r["terminal_id"]) ?? text(r["department_id"]) ?? text(r["department"]) ?? "-",
            action: text(r["action"]) ?? text(r["event"]) ?? "-",
            tier: tierText(r["tier"]),
            text: sent, result: result, resultIcon: icon, resultIndicator: ind)
    }

    static func tierText(_ v: JSONValue?) -> String {
        guard let t = text(v) else { return "-" }
        return "Tier \(t)"
    }

    /// LED + icon for a result word. Refusals are red, sends are green, waiting steps amber.
    static func resultStyle(_ result: String) -> (icon: String, indicator: Indicator) {
        let r = result.lowercased()
        if ["refus", "denied", "fail", "error", "timeout", "blocked", "forbidden", "secret", "changed"].contains(where: r.contains) {
            return ("xmark.octagon", Indicator(role: .red))
        }
        if ["pending", "wait", "expired"].contains(where: r.contains) { return ("hourglass", Indicator(role: .amber)) }
        if ["sent", "ok", "open", "done", "approved", "ran", "running", "success"].contains(where: r.contains) {
            return ("checkmark.circle", Indicator(role: .green))
        }
        return ("circle.dashed", Indicator(role: .unlit))
    }

    /// Adds one page per server and keeps everything newest first.
    static func merge(_ pages: [(server: String, page: AuditPage)], into old: AuditTable = AuditTable()) -> AuditTable {
        var t = old
        var n = t.lines.count
        for (server, page) in pages {
            for row in page.rows { t.lines.append(line(row, server: server, index: n)); n += 1 }
            t.malformedSkipped += page.malformedSkipped
            t.cursors[server] = page.nextCursor
        }
        t.lines.sort { ($0.time ?? .distantPast) > ($1.time ?? .distantPast) }
        return t
    }
}
