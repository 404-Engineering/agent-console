import Foundation
import AgentConsoleKit

/// The Audit screen's CSV export. The rows come from each bridge's `GET /v1/audit/export?format=json`
/// (the bridge writes an `audit_export` line first, and its rows are already masked by the bridge's
/// secret filter). This file only lays them out the way the bridge's own CSV does
/// (`bridge/console_bridge/audit_query.py`, `to_csv`): the same columns, the same cell rules, the same
/// spreadsheet-formula guard, CRLF line ends. Nothing is unmasked or re-masked here.
nonisolated enum AuditExportLogic {
    static let columns = ["ts", "event", "device", "server", "department", "terminal_id", "action", "tier",
                          "result", "code", "text", "keys", "option", "prompt_text", "pending_id",
                          "method", "path", "status", "reason"]

    /// Characters that start a formula in a spreadsheet (ASCII and full-width = + - @, tab, CR, LF).
    /// ("\r\n" is one Character in Swift, so it is listed too.)
    private static let formulaStart: Set<Character> = ["=", "+", "-", "@", "\t", "\r", "\n", "\r\n",
                                                        "\u{FF1D}", "\u{FF0B}", "\u{FF0D}", "\u{FF20}"]
    /// Leading characters some spreadsheets skip before looking for a formula sign.
    private static let skippedLead: Set<Character> = [" ", "\u{00A0}", "\u{3000}", "\u{FEFF}", "\u{200B}"]

    /// A cell whose first character, after any skipped leading characters, starts a formula gets a
    /// leading `'` (the bridge's `neutralise`).
    static func neutralise(_ cell: String) -> String {
        guard let first = cell.first(where: { !skippedLead.contains($0) }) else { return cell }
        return formulaStart.contains(first) ? "'" + cell : cell
    }

    /// A value as the bridge writes it: null is empty, a list is its items joined by spaces, an object
    /// is compact JSON with sorted keys, a number as Python prints it, then the formula guard.
    static func cellText(_ value: JSONValue?, key: String) -> String {
        guard let value else { return "" }
        return neutralise(plain(value, key: key))
    }

    private static func plain(_ value: JSONValue, key: String) -> String {
        switch value {
        case .null: return key == "__inner" ? "None" : ""
        case .string(let s): return s
        case .bool(let b): return b ? "True" : "False"
        case .number(let n): return number(n, key: key)
        case .array(let a): return a.map { plain($0, key: "__inner") }.joined(separator: " ")
        case .object: return compactJSON(value)
        }
    }

    /// JSON keeps no int/float difference, so: `ts` (always a float on the bridge) prints as Python
    /// prints a float; any other whole number prints as an integer.
    private static func number(_ n: Double, key: String) -> String {
        if key != "ts", n == n.rounded(), abs(n) < 1e15 { return String(Int(n)) }
        return "\(n)"
    }

    private static func compactJSON(_ v: JSONValue) -> String {
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        guard let d = try? enc.encode(v) else { return "" }
        return String(decoding: d, as: UTF8.self)
    }

    /// RFC 4180 quoting as Python's csv writer does it: quote when the cell holds a comma, a quote,
    /// CR or LF, and double any quote inside.
    static func quote(_ cell: String) -> String {
        guard cell.contains(where: { $0 == "," || $0 == "\"" || $0 == "\r" || $0 == "\n" || $0 == "\r\n" }) else { return cell }
        return "\"" + cell.replacingOccurrences(of: "\"", with: "\"\"") + "\""
    }

    static func row(_ rec: AuditRow) -> [String] {
        let r = rec.raw
        func first(_ keys: String...) -> JSONValue? {
            for k in keys { if let v = r[k], v != .null { return v } }
            return nil
        }
        return columns.map { c in
            switch c {
            case "department": return cellText(first("department_id", "department"), key: c)
            case "server": return cellText(first("server", "server_id"), key: c)
            default: return cellText(r[c], key: c)
            }
        }
    }

    /// The whole file: header first, CRLF line ends, rows newest first across all servers.
    static func csv(_ rows: [AuditRow]) -> String {
        let sorted = rows.enumerated().sorted { a, b in
            let ta = a.element.ts ?? -.infinity, tb = b.element.ts ?? -.infinity
            return ta != tb ? ta > tb : a.offset < b.offset
        }.map(\.element)
        var out = columns.map(quote).joined(separator: ",") + "\r\n"
        for rec in sorted { out += row(rec).map(quote).joined(separator: ",") + "\r\n" }
        return out
    }

    /// e.g. `agent-console-audit-2026-12-19-1405.csv`.
    static func filename(now: Date, calendar: Calendar = .current) -> String {
        let f = DateFormatter()
        f.calendar = calendar; f.timeZone = calendar.timeZone
        f.locale = Locale(identifier: "en_US_POSIX"); f.dateFormat = "yyyy-MM-dd-HHmm"
        return "agent-console-audit-\(f.string(from: now)).csv"
    }

    /// The export filter: the table's filter without paging (the bridge returns up to 10 000 rows).
    static func exportFilter(_ f: AuditFilters, now: Date, calendar: Calendar = .current) -> AuditFilter {
        var q = AuditLogic.filter(f, now: now, cursor: nil, calendar: calendar)
        q.limit = nil
        q.cursor = nil
        q.server = []
        return q
    }
}
