import Foundation
import AgentConsoleKit

// Pure logic for the Coordinator screen (read-only). The bridge has no route for Coordinator's outbox yet, so
// `CoordinatorMessage` is the shape the app will read once it has one: `{id, time, text}` per line of
// `agents/coordinator/outbox.jsonl` (plan section 5).

nonisolated struct CoordinatorMessage: Identifiable, Equatable, Sendable {
    var id: String
    /// Epoch seconds.
    var time: Double
    var text: String
}

/// Where Coordinator runs, from the session list.
nonisolated struct CoordinatorLocation: Equatable, Sendable {
    var server: String
    var stateText: String
    var icon: String
    var indicator: Indicator
    var paneNote: String
}

nonisolated struct CoordinatorTask: Identifiable, Equatable, Sendable {
    var id: String
    var text: String
    var stateText: String
    var icon: String
    var indicator: Indicator
}

nonisolated struct CoordinatorRoute: Identifiable, Equatable, Sendable {
    var id: String
    var label: String
    var sessionCount: Int
    var needsYou: Bool
    var guessed: Bool
}

nonisolated enum CoordinatorLogic {
    /// Coordinator's own session: department `coordinator`, or a session named or labelled "coordinator".
    static func session(in rows: [SessionRow]) -> SessionRow? {
        rows.first { $0.session.departmentId == "coordinator" }
            ?? rows.first { ($0.session.name ?? "").lowercased() == "coordinator" }
    }

    static func location(rows: [SessionRow]) -> CoordinatorLocation? {
        guard let r = session(in: rows) else { return nil }
        let (text, icon): (String, String) = switch r.session.state {
        case .working: ("Working", "gearshape.2")
        case .blockedApproval, .waiting: ("Needs you", "hand.raised.fill")
        case .stalled: ("Stalled", "pause.circle")
        case .gone: ("Not running", "xmark.octagon")
        case .done: ("Done", "checkmark.circle")
        case .idle, .unknown: ("Listening", "ear")
        }
        return CoordinatorLocation(server: r.key.server, stateText: text, icon: icon, indicator: r.indicator, paneNote: "herdr pane")
    }

    /// What the bridge lets the app say about the coordinator's tasks: its session's state, and the waiting items it raised.
    static func tasks(rows: [SessionRow], waiting: [WaitingRow], now: Date) -> [CoordinatorTask] {
        var out: [CoordinatorTask] = []
        if let r = session(in: rows) {
            let busy = r.session.state == .working
            out.append(CoordinatorTask(id: "session", text: busy ? "Working on a request" : "Waiting for the next request",
                                stateText: busy ? "Working" : "Idle", icon: busy ? "gearshape.2" : "moon.zzz",
                                indicator: r.indicator))
        }
        for w in waiting where w.item.status == .open && w.item.from.lowercased().hasPrefix("coordinator") {
            let title = WaitingLogic.split(w.item.body).title
            out.append(CoordinatorTask(id: w.id, text: title, stateText: "Needs you", icon: "hand.raised.fill",
                                indicator: Indicator(role: .amber, blinking: true)))
        }
        return out
    }

    /// The departments Coordinator routes to: the `can_route_to` edges from the coordinator node.
    static func routes(graph: GraphResponse?, rows: [SessionRow]) -> [CoordinatorRoute] {
        guard let graph else { return [] }
        let coordinator = graph.nodes.first { $0.kind == .coordinator }?.id ?? "coordinator"
        return graph.edges.filter { $0.kind == .canRouteTo && $0.from == coordinator }.compactMap { e -> CoordinatorRoute? in
            guard let node = graph.nodes.first(where: { $0.id == e.to }) else { return nil }
            let dept = node.departmentId ?? node.label
            let mine = rows.filter { $0.session.departmentId == dept }
            return CoordinatorRoute(id: node.id, label: node.label, sessionCount: mine.count,
                             needsYou: mine.contains { IndicatorRules.base(for: $0.session.state, mayBeWaiting: $0.session.mayBeWaiting).blinking },
                             guessed: e.confidence == .heuristic)
        }.sorted { $0.label.lowercased() < $1.label.lowercased() }
    }

    /// Replies newest last, like a chat.
    static func chat(_ outbox: [CoordinatorMessage]) -> [CoordinatorMessage] { outbox.sorted { $0.time < $1.time } }

    /// "Coordinator, 09:12".
    static func stamp(_ t: Double) -> String {
        let f = DateFormatter(); f.dateFormat = "d MMM HH:mm"
        return f.string(from: Date(timeIntervalSince1970: t))
    }
}
