import Foundation
import AgentConsoleKit

// Pure logic for the Kanban screen. No SwiftUI, so it is unit-tested.

nonisolated struct KanbanCardRow: Identifiable, Equatable, Sendable {
    var server: String
    var card: BriefCard
    var id: String { "\(server)/\(card.id)" }
}

nonisolated struct KanbanColumnRows: Identifiable, Equatable, Sendable {
    var name: KanbanColumnName
    var cards: [KanbanCardRow]
    var id: String { name.wire }
}

nonisolated struct KanbanBoardData: Equatable, Sendable {
    var columns: [KanbanColumnRows]
    var projects: [String]
    var departments: [String]
    var problems: [String]
    var total: Int { columns.reduce(0) { $0 + $1.cards.count } }
    var guessedCount: Int { columns.flatMap(\.cards).filter { $0.card.placementGuessed }.count }
    static let empty = KanbanBoardData(columns: KanbanLogic.order.map { KanbanColumnRows(name: $0, cards: []) },
                                       projects: [], departments: [], problems: [])
}

nonisolated struct KanbanChip: Equatable {
    var text: String
    var icon: String
    var indicator: Indicator
}

nonisolated enum KanbanLogic {
    /// The five columns, in the bridge's order.
    static let order: [KanbanColumnName] = [.briefWritten, .running, .waitingOnOwner, .done, .committedOrPushed]

    static func title(_ c: KanbanColumnName) -> String {
        switch c {
        case .briefWritten: "Brief written"
        case .running: "Running"
        case .waitingOnOwner: "Waiting on you"
        case .done: "Done (report in)"
        case .committedOrPushed: "Pushed"
        case .unknown(let s): s
        }
    }

    /// Joins the answers of several servers into one board. Cards stay newest first.
    static func merge(_ answers: [(server: String, response: KanbanResponse)]) -> KanbanBoardData {
        var board = KanbanBoardData.empty
        var projects = Set<String>(), departments = Set<String>()
        for (server, r) in answers {
            projects.formUnion(r.projects)
            departments.formUnion(r.departments)
            board.problems += r.problems.map { "\(server): \($0.path ?? $0.file ?? "?"): \($0.reason)" }
            for col in r.columns {
                guard let i = board.columns.firstIndex(where: { $0.name.wire == col.name.wire }) else { continue }
                board.columns[i].cards += col.cards.map { KanbanCardRow(server: server, card: $0) }
            }
        }
        for i in board.columns.indices {
            board.columns[i].cards.sort { ($0.card.updatedAt ?? "") > ($1.card.updatedAt ?? "") }
        }
        board.projects = projects.sorted()
        board.departments = departments.sorted()
        return board
    }

    /// Keeps the cards of one project (nil means all).
    static func filter(_ board: KanbanBoardData, project: String?) -> KanbanBoardData {
        guard let project, !project.isEmpty else { return board }
        var b = board
        for i in b.columns.indices { b.columns[i].cards = b.columns[i].cards.filter { $0.card.project == project } }
        return b
    }

    /// LED + icon + text for a card's state. A non-zero exit code or an unreadable brief outranks the column.
    static func chip(for card: BriefCard) -> KanbanChip {
        if let code = card.exitCode, code != 0 {
            return KanbanChip(text: "Failed (exit \(code))", icon: "xmark.octagon", indicator: Indicator(role: .red))
        }
        if card.malformed != nil {
            return KanbanChip(text: "Unreadable", icon: "exclamationmark.triangle", indicator: Indicator(role: .red))
        }
        switch card.column {
        case .briefWritten:
            return KanbanChip(text: "Not started", icon: "doc.text", indicator: Indicator(role: .unlit))
        case .running:
            return KanbanChip(text: "Working", icon: "gearshape.2", indicator: Indicator(role: .green))
        case .waitingOnOwner:
            return KanbanChip(text: "Needs you", icon: "hand.raised.fill", indicator: Indicator(role: .amber, blinking: true))
        case .done:
            return KanbanChip(text: "Report in", icon: "checkmark.circle", indicator: Indicator(role: .white))
        case .committedOrPushed:
            return KanbanChip(text: card.commit == nil ? "Committed" : "Pushed", icon: "arrow.up.circle",
                              indicator: Indicator(role: .green))
        case .unknown(let s):
            return KanbanChip(text: s, icon: "questionmark.circle", indicator: Indicator(role: .unlit))
        }
    }

    static func parseISO(_ s: String?) -> Date? {
        guard let s, !s.isEmpty else { return nil }
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let d = f.date(from: s) { return d }
        f.formatOptions = [.withInternetDateTime]
        return f.date(from: s)
    }

    /// "2 min", "2 h", "3 d": a short age.
    static func shortAge(_ seconds: TimeInterval) -> String {
        let n = max(0, Int(seconds))
        if n < 60 { return "\(n) s" }
        if n < 3600 { return "\(n / 60) min" }
        if n < 86_400 { return "\(n / 3600) h" }
        return "\(n / 86_400) d"
    }

    /// "Engineer D5 · started 2 min", "Engineer S3 · report 1 h", or "No engineer yet · brief 12 min".
    static func engineerLine(_ card: BriefCard, now: Date) -> String {
        let who = card.engineer.map { "Engineer \($0)" } ?? "No engineer yet"
        let verb: String
        let when: Date?
        switch card.column {
        case .briefWritten: verb = "brief"; when = parseISO(card.updatedAt)
        case .running: verb = "started"; when = parseISO(card.startedAt) ?? parseISO(card.updatedAt)
        case .waitingOnOwner, .done: verb = "report"; when = parseISO(card.finishedAt) ?? parseISO(card.updatedAt)
        case .committedOrPushed: verb = "pushed"; when = parseISO(card.finishedAt) ?? parseISO(card.updatedAt)
        case .unknown: verb = "updated"; when = parseISO(card.updatedAt)
        }
        guard let when else { return who }
        return "\(who) · \(verb) \(shortAge(now.timeIntervalSince(when)))"
    }

    /// The "placement guessed" mark: the card's column was inferred, not recorded by spawns.jsonl.
    static func guessNote(_ card: BriefCard) -> String? {
        card.placementGuessed ? "Placement guessed" : nil
    }

    /// Which facts of a card were guessed, for the detail view.
    static func guesses(_ card: BriefCard) -> [String] {
        var g: [String] = []
        if card.placementGuessed { g.append("column") }
        if card.progressGuessed { g.append("progress file") }
        if card.reportGuessed { g.append("report file") }
        if card.timesGuessed { g.append("times") }
        return g
    }

    /// The session a card names, when it is in the live list: by terminal id or by the Claude session id.
    static func session(for card: BriefCard, server: String, in rows: [SessionRow]) -> SessionRow? {
        guard let s = card.session, !s.isEmpty else { return nil }
        return rows.first { $0.key.server.lowercased() == server.lowercased()
            && ($0.key.terminalId == s || $0.session.agentSession == s) }
            ?? rows.first { $0.key.terminalId == s || $0.session.agentSession == s }
    }

    /// File name only: the full path is a server path, shown in the detail view.
    static func fileName(_ path: String?) -> String? {
        guard let path, !path.isEmpty else { return nil }
        return (path as NSString).lastPathComponent
    }
}
