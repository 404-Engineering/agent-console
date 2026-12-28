import Foundation
import AgentConsoleKit

// The radial board's data: turns `GET /v1/graph` (plus the merged sessions and jobs for their
// states) into a tree that `RadialBoardLayout` places. Pure, so it is unit-tested.

/// What a chip's LED says. Always shown as LED + icon + text.
nonisolated enum BoardStatus: String, CaseIterable, Sendable {
    case needsYou, failed, duplicate, missed, stalled, late, working, done, fired, idle, unknown

    var role: ColourRole {
        switch self {
        case .needsYou, .stalled, .late: .amber
        case .failed, .duplicate, .missed: .red
        case .working: .green
        case .done, .fired: .white
        case .idle, .unknown: .unlit
        }
    }
    /// Amber blinking means "needs Owner".
    var blinking: Bool { self == .needsYou }
    var icon: String {
        switch self {
        case .needsYou: "hand.raised.fill"
        case .failed: "xmark.octagon"
        case .duplicate: "square.on.square"
        case .missed: "clock.badge.xmark"
        case .stalled: "pause.circle"
        case .late: "clock.badge.exclamationmark"
        case .working: "waveform.path.ecg"
        case .done, .fired: "checkmark"
        case .idle: "pause"
        case .unknown: "questionmark"
        }
    }
    var text: String {
        switch self {
        case .needsYou: "Needs you"
        case .failed: "Failed"
        case .duplicate: "Dup"
        case .missed: "Missed"
        case .stalled: "Stalled"
        case .late: "Late"
        case .working: "Working"
        case .done: "Done"
        case .fired: "Fired"
        case .idle: "Idle"
        case .unknown: "Unknown"
        }
    }
    /// Lower is worse; a department shows its worst child.
    var rank: Int { Self.allCases.firstIndex(of: self) ?? 99 }

    static func of(_ state: AgentState, mayBeWaiting: Bool = false) -> BoardStatus {
        switch state {
        case .blockedApproval, .waiting: .needsYou
        case .idle where mayBeWaiting: .needsYou
        case .gone: .failed
        case .stalled: .stalled
        case .working: .working
        case .done: .done
        case .idle: .idle
        case .unknown: .unknown
        }
    }

    static func of(_ job: Job, now: Date) -> (BoardStatus, String) {
        if job.duplicateRuns > 0 { return (.duplicate, "Dup run") }
        if job.kind == .sessionCron, let exp = job.expiresAt {
            let left = exp - now.timeIntervalSince1970
            if left <= 0 { return (.missed, "Expired") }
            if left < 86_400 { return (.late, "Expires in \(Int((left / 3600).rounded())) h") }
        }
        switch job.status {
        case .ok: return (.fired, "Fired")
        case .running: return (.working, "Running")
        case .late: return (.late, "Late")
        case .missed: return (.missed, "Missed")
        case .failed: return (.failed, "Failed")
        case .pending: return (.idle, "Due later")
        case .unknown: return (.unknown, "Unknown")
        }
    }
}

nonisolated enum BoardChipKind: String, Sendable {
    case coordinator, department, idleGroup, session, engineer, doneFold, job
}

/// The selected-chip panel's facts.
nonisolated struct ChipDetail: Equatable, Sendable {
    var parent: String = "None"
    var startedBy: String = "Not known"
    var server: String = "Not known"
    var state: String = ""
    var timeInState: String = "Not known"
    var briefFile: String = "None"
    /// The `SessionRow.id` that "Open session" opens; nil when the chip has no herdr pane.
    var sessionRowID: String?
    /// Folded engineers or folded departments.
    var members: [String] = []
}

/// One chip on the board.
nonisolated struct BoardItem: Identifiable, Equatable, Sendable {
    var id: String
    var kind: BoardChipKind
    var title: String
    var subtitle: String?
    var status: BoardStatus
    var statusText: String
    var dimmed = false
    var serverTag: String?
    /// The link to this chip's parent is guessed (heuristic): drawn dashed.
    var linkDashed = false
    /// Board id of the chip this chip's trace comes from (nil: from its tree parent).
    var linkFrom: String?
    /// Jobs: the board id of the session this job starts (traced); nil means no trace.
    var firesInto: String?
    var detail = ChipDetail()
}

/// A chip with the chips that fan out from it.
nonisolated struct BoardBranch: Equatable, Sendable {
    var item: BoardItem
    var children: [BoardBranch] = []

    var descendantCount: Int { children.reduce(children.count) { $0 + $1.descendantCount } }
    var allItems: [BoardItem] { children.flatMap { [$0.item] + $0.allItems } }
}

/// A message moving along a link: prompt (outward) or report (back).
nonisolated enum FlowKind: Sendable { case prompt, report }

nonisolated struct BoardFlow: Equatable, Sendable {
    var from: String
    var to: String
    var kind: FlowKind
}

/// Everything the layout needs.
nonisolated struct BoardInput: Equatable, Sendable {
    var coordinator: BoardItem
    /// Ring order: index 0 is the busiest and goes on top.
    var departments: [BoardBranch]
    /// Department id -> its jobs (crystals).
    var jobs: [String: [BoardItem]]
    /// Jobs on no department of the board.
    var unlinkedJobs: [BoardItem]
    var flows: [BoardFlow]

    static let coordinatorID = "coordinator"
    static let idleGroupID = "idle-departments"
}

/// Builds the board tree from the graph.
nonisolated enum BoardBuilder {
    /// Recent enough for a pulse.
    static let flowWindow: TimeInterval = 90

    /// Merges the graphs from several bridges: nodes by id, edges by (from, to, kind).
    static func merge(_ graphs: [GraphResponse]) -> GraphResponse? {
        guard var out = graphs.first else { return nil }
        var seenNodes = Set(out.nodes.map(\.id))
        var seenEdges = Set(out.edges.map { "\($0.from)|\($0.to)|\($0.kind.wire)" })
        for g in graphs.dropFirst() {
            for n in g.nodes where seenNodes.insert(n.id).inserted { out.nodes.append(n) }
            for e in g.edges where seenEdges.insert("\(e.from)|\(e.to)|\(e.kind.wire)").inserted { out.edges.append(e) }
            out.generatedAt = max(out.generatedAt, g.generatedAt)
            out.finished24h = out.finished24h || g.finished24h
        }
        return out
    }

    static func make(graph: GraphResponse, rows: [SessionRow] = [], jobs: [Job] = [], now: Date,
                     includeFinished: Bool = true, maxRing: Int = 6,
                     flowEvents: [FlowEvent] = [], flowServers: Set<String> = []) -> BoardInput {
        let nodes = Dictionary(graph.nodes.map { ($0.id, $0) }, uniquingKeysWith: { a, _ in a })
        let nowS = now.timeIntervalSince1970
        let members = graph.nodes.filter {
            ($0.kind == .session || $0.kind == .engineer)
                && (includeFinished || $0.engineerState != .finished)
                && $0.departmentId != "coordinator" && $0.workspaceLabel?.lowercased() != "coordinator"
        }
        let memberIDs = Set(members.map(\.id))
        let deptNodes = graph.nodes.filter { $0.kind == .department }
        let deptByDeptID = Dictionary(deptNodes.compactMap { n in n.departmentId.map { ($0, n.id) } },
                                      uniquingKeysWith: { a, _ in a })

        // ---- parent of each session / engineer
        struct Parent { var id: String; var dashed: Bool; var edge: GraphEdge? }
        var parent: [String: Parent] = [:]
        for m in members {
            let started = graph.edges.filter { $0.to == m.id && $0.kind == .started && memberIDs.contains($0.from) }
                .sorted { ($0.confidence == .reliable ? 0 : 1) < ($1.confidence == .reliable ? 0 : 1) }
            if let e = started.first {
                parent[m.id] = Parent(id: e.from, dashed: e.confidence != .reliable, edge: e)
                continue
            }
            if let e = graph.edges.first(where: { $0.from == m.id && $0.kind == .reportsTo && memberIDs.contains($0.to) }) {
                parent[m.id] = Parent(id: e.to, dashed: e.confidence != .reliable, edge: e)
                continue
            }
            if let e = graph.edges.first(where: { $0.to == m.id && $0.kind == .hasSession && nodes[$0.from]?.kind == .department }) {
                parent[m.id] = Parent(id: e.from, dashed: e.confidence != .reliable, edge: nil)
                continue
            }
            if let d = m.departmentId, let dn = deptByDeptID[d] {
                parent[m.id] = Parent(id: dn, dashed: true, edge: nil)
            }
        }
        // Break cycles: a member whose chain loops is attached to its department (or dropped).
        func chain(_ id: String) -> [String] {
            var out: [String] = []
            var cur = id
            var seen: Set<String> = [id]
            while let p = parent[cur]?.id {
                out.append(p)
                if !seen.insert(p).inserted { return [] }
                if nodes[p]?.kind == .department { return out }
                cur = p
            }
            return []   // never reached a department
        }

        // ---- statuses
        func row(for n: GraphNode) -> SessionRow? {
            guard n.kind == .session, let t = n.terminalId else { return nil }
            return rows.first { $0.key.terminalId == t && $0.key.server.lowercased() == (n.serverId ?? "").lowercased() }
        }
        func tag(_ server: String?) -> String? { server.map { $0.uppercased() } }

        func item(for n: GraphNode) -> BoardItem {
            var it = BoardItem(id: n.id, kind: n.kind == .engineer ? .engineer : .session, title: n.label,
                               subtitle: nil, status: .unknown, statusText: "Unknown", serverTag: tag(n.serverId))
            var d = ChipDetail()
            d.server = n.serverId?.capitalized ?? "Not known"
            if n.kind == .engineer {
                it.title = n.engineerId ?? n.label
                it.subtitle = n.brief.map(shortBrief)
                switch n.engineerState {
                case .running?: it.status = .working; it.statusText = "Working"
                case .finished?: it.status = .done; it.statusText = n.exitCode.map { $0 == 0 ? "Done" : "Exit \($0)" } ?? "Done"
                default: it.status = .unknown; it.statusText = "Unknown"
                }
                if it.status == .done, let code = n.exitCode, code != 0 { it.status = .failed }
                d.briefFile = n.brief.map(briefPath) ?? "None"
                if let s = n.started {
                    if let e = n.ended { d.timeInState = "ended \(ago(nowS - e)) ago" }
                    else { d.timeInState = "running \(ago(nowS - s))" }
                }
                if n.serverId == nil {
                    // Engineers carry no server; take the parent's.
                    if let p = parent[n.id]?.id, let ps = nodes[p]?.serverId { it.serverTag = tag(ps); d.server = ps.capitalized }
                }
            } else {
                let r = row(for: n)
                // A shell pane has no agent or session name; its row's display name is just the terminal id
                // then, so prefer the workspace label over that id.
                let rowName = r.map(\.displayName).flatMap { $0 == r?.key.terminalId ? nil : $0 }
                let workspace = n.workspaceLabel.flatMap { $0.isEmpty ? nil : $0 }
                let name = n.name ?? rowName ?? workspace ?? n.label
                it.title = name
                it.subtitle = n.workspaceLabel.flatMap { $0 == name || $0 == n.departmentId ? nil : $0 }
                if let r {
                    let s = r.session
                    it.status = s.duplicate && ![.blockedApproval, .waiting, .gone].contains(s.state) ? .duplicate
                        : BoardStatus.of(s.state, mayBeWaiting: s.mayBeWaiting)
                    it.statusText = it.status.text
                    if it.status == .stalled, let age = s.staleAgeS { it.statusText = "Stalled \(Int(age / 60))m" }
                    it.dimmed = r.isStale
                    d.sessionRowID = r.id
                    if s.state == .stalled, let age = s.staleAgeS {
                        d.timeInState = "\(ago(age)) with no output"
                    } else if let lo = s.lastOutputAt {
                        d.timeInState = "last output \(ago(nowS - lo)) ago"
                    }
                } else if let st = n.state {
                    it.status = BoardStatus.of(st)
                    it.statusText = it.status.text
                }
            }
            // The panel spells a stalled session out so steady amber isn't read as "needs you".
            let panelState = it.status == .stalled ? "Stalled, no output (not waiting for you)" : it.statusText
            d.state = panelState + (it.dimmed ? " (stale)" : "")
            if let p = parent[n.id], let pn = nodes[p.id] {
                d.parent = pn.kind == .department ? "\(pn.label) (department)" : label(of: pn, rows: rows)
                if let e = p.edge {
                    d.startedBy = "\(label(of: pn, rows: rows)), \(e.source.wire) (\(e.confidence == .reliable ? "reliable" : "guessed"))"
                } else {
                    d.startedBy = "Not known (no spawn record)"
                }
            }
            it.linkDashed = parent[n.id]?.dashed ?? true
            it.detail = d
            return it
        }

        // ---- build branches: dept -> tier 1 -> tier 2 (deeper chains flatten into tier 2)
        var tier1: [String: [String]] = [:]      // dept id -> member ids
        var tier2: [String: [String]] = [:]      // tier-1 id -> descendant ids
        for m in members {
            let c = chain(m.id)
            guard let dept = c.last else { continue }
            if c.count == 1 { tier1[dept, default: []].append(m.id) }
            else { tier2[c[c.count - 2], default: []].append(m.id) }
        }

        func fold(_ items: [BoardItem], under container: String, containerLabel: String) -> [BoardItem] {
            let finished = items.filter { $0.kind == .engineer && ($0.status == .done || $0.status == .failed) && nodes[$0.id]?.engineerState == .finished }
            guard !finished.isEmpty else { return items }
            let live = items.filter { f in !finished.contains { $0.id == f.id } }
            let names = finished.map(\.title)
            var d = ChipDetail()
            d.parent = containerLabel
            d.state = "Finished"
            d.startedBy = "Guessed: finished engineers have no reliable parent"
            d.members = names
            d.server = finished.first?.detail.server ?? "Not known"
            let failed = finished.contains { $0.status == .failed }
            let f = BoardItem(id: "fold:\(container)", kind: .doneFold, title: "+\(finished.count) done",
                              subtitle: names.prefix(3).joined(separator: " "), status: failed ? .failed : .done,
                              statusText: failed ? "Done, 1+ failed" : "Done", serverTag: nil, linkDashed: true, detail: d)
            return live + [f]
        }

        func sortItems(_ a: [BoardItem]) -> [BoardItem] {
            a.sorted { ($0.kind == .doneFold ? 1 : 0, $0.title) < ($1.kind == .doneFold ? 1 : 0, $1.title) }
        }

        var branches: [BoardBranch] = []
        var jobsByDept: [String: [BoardItem]] = [:]
        var unlinked: [BoardItem] = []
        let byIDItem = Dictionary(members.map { ($0.id, item(for: $0)) }, uniquingKeysWith: { a, _ in a })

        for dn in deptNodes {
            let t1items = fold((tier1[dn.id] ?? []).compactMap { byIDItem[$0] }, under: dn.id, containerLabel: "\(dn.label) (department)")
            let kids: [BoardBranch] = sortItems(t1items).map { t1 in
                let sub = fold((tier2[t1.id] ?? []).compactMap { byIDItem[$0] }, under: t1.id, containerLabel: t1.title)
                return BoardBranch(item: t1, children: sortItems(sub).map { BoardBranch(item: $0) })
            }
            let all = kids.flatMap { [$0.item] + $0.allItems }
            let (st, txt) = rollUp(all)
            var d = ChipDetail()
            d.parent = "Coordinator"
            d.server = dn.serverId?.capitalized ?? "Not known"
            d.state = txt
            d.startedBy = "Coordinator can route to it (fixed line)"
            d.timeInState = "Not known"
            d.briefFile = dn.folder ?? "None"
            let routeEdge = graph.edges.first { $0.to == dn.id && $0.kind == .canRouteTo }
            let it = BoardItem(id: dn.id, kind: .department, title: dn.label.lowercased(), subtitle: nil,
                               status: st, statusText: txt, serverTag: tag(dn.serverId),
                               linkDashed: routeEdge.map { $0.confidence != .reliable } ?? false, detail: d)
            branches.append(BoardBranch(item: it, children: kids))
        }

        // ---- jobs
        let deptIDs = Set(deptNodes.map(\.id))
        for jn in graph.nodes where jn.kind == .job {
            let job = matchJob(jn, jobs)
            let (st, txt) = job.map { BoardStatus.of($0, now: now) } ?? (.unknown, "No record")
            let fired = graph.edges.first { $0.from == jn.id && $0.kind == .jobFired && byIDItem[$0.to] != nil }
            var d = ChipDetail()
            d.server = jn.serverId?.capitalized ?? "Not known"
            d.state = txt
            d.startedBy = (jn.jobKind?.wire ?? "job") + " schedule"
            d.timeInState = job?.schedule ?? "Not known"
            d.parent = fired.map { "starts \(byIDItem[$0.to]?.title ?? $0.to)" } ?? "Starts no session"
            var it = BoardItem(id: jn.id, kind: .job, title: jn.label, subtitle: job?.schedule, status: st, statusText: txt,
                               serverTag: tag(jn.serverId), linkDashed: fired.map { $0.confidence != .reliable } ?? false,
                               firesInto: fired?.to, detail: d)
            it.linkFrom = nil
            var dept = jn.departmentId.flatMap { deptByDeptID[$0] }
            if let f = fired?.to, let c = chain(f).last { dept = c }
            if let dept, deptIDs.contains(dept) { jobsByDept[dept, default: []].append(it) }
            else { unlinked.append(it) }
        }

        // ---- ring order, folding the quietest departments when there are too many
        // Busy = chips that work; a department whose only part is a scheduled job still counts as idle.
        func weight(_ b: BoardBranch) -> Int { b.descendantCount + (b.item.status == .needsYou ? 2 : 0) }
        branches.sort { (-weight($0), $0.item.title) < (-weight($1), $1.item.title) }
        if branches.count > maxRing {
            let keep = Array(branches.prefix(maxRing - 1))
            let rest = Array(branches.dropFirst(maxRing - 1))
            let all = rest.flatMap { [$0.item] + $0.allItems }
            let restSessions = rest.flatMap(\.allItems)
            let (st, txt) = restSessions.isEmpty ? (BoardStatus.idle, "all idle") : rollUp(restSessions)
            let allIdle = restSessions.isEmpty || restSessions.allSatisfy { $0.status == .idle || $0.status == .done }
            var d = ChipDetail()
            d.parent = "Coordinator"
            d.state = txt
            d.members = rest.map(\.item.title)
            d.server = Set(rest.compactMap(\.item.serverTag)).sorted().joined(separator: ", ")
            let tags = Set(all.compactMap(\.serverTag))
            let g = BoardItem(id: BoardInput.idleGroupID, kind: .idleGroup,
                              title: "\(rest.count) \(allIdle ? "idle" : "more") departments", subtitle: nil,
                              status: st, statusText: txt, serverTag: tags.count == 1 ? tags.first : nil, detail: d)
            var groupJobs: [BoardItem] = []
            for b in rest { groupJobs += jobsByDept.removeValue(forKey: b.item.id) ?? [] }
            if !groupJobs.isEmpty { jobsByDept[g.id] = groupJobs.map { var j = $0; j.firesInto = nil; return j } }
            branches = keep + [BoardBranch(item: g)]
        }

        // ---- Coordinator
        let coordinatorSession = graph.nodes.first { $0.kind == .session && ($0.departmentId == "coordinator" || $0.workspaceLabel?.lowercased() == "coordinator") }
        var coordinator = BoardItem(id: BoardInput.coordinatorID, kind: .coordinator, title: "COORDINATOR", subtitle: "main processor · Linux",
                             status: .idle, statusText: "No pane yet", serverTag: "LINUX")
        var hd = ChipDetail(parent: "None", startedBy: "Owner", server: "Linux", state: "No herdr pane yet",
                            timeInState: "Not known", briefFile: "agents/coordinator")
        if let hs = coordinatorSession {
            let it = item(for: hs)
            coordinator.status = it.status
            coordinator.statusText = it.statusText
            coordinator.dimmed = it.dimmed
            hd.state = it.statusText
            hd.sessionRowID = it.detail.sessionRowID
            hd.timeInState = it.detail.timeInState
        }
        coordinator.detail = hd

        // ---- flows (pulses) from recent activity
        var flows: [BoardFlow] = []
        let onBoard = Set(branches.flatMap { [$0.item.id] + $0.allItems.map(\.id) })
        func boardID(_ id: String) -> String? {
            if onBoard.contains(id) { return id }
            if let p = parent[id]?.id {
                let fid = "fold:\(p)"
                if onBoard.contains(fid) { return fid }
                if let dp = chain(id).last, onBoard.contains("fold:\(dp)") { return "fold:\(dp)" }
            }
            return nil
        }
        // Real flow events (FL1) drive the pulses of every server that sends them. The inference below
        // stays only for members of a server that does not (an older bridge).
        func memberServer(_ m: GraphNode) -> String {
            (m.serverId ?? parent[m.id].flatMap { nodes[$0.id]?.serverId } ?? "").lowercased()
        }
        let flowServerSet = Set(flowServers.map { $0.lowercased() })
        if !flowServerSet.isEmpty {
            // The board ids from Coordinator down to a node, or nil when it is not on the board. `owner` is Coordinator's end.
            func path(_ id: String) -> [String]? {
                if id == "owner" || id == BoardInput.coordinatorID { return [BoardInput.coordinatorID] }
                guard let me = boardID(id) else { return nil }
                var p: [String] = [BoardInput.coordinatorID]
                for anc in chain(id).reversed() {
                    if let b = boardID(anc), p.last != b { p.append(b) }
                }
                if p.last != me { p.append(me) }
                return p
            }
            for e in flowEvents {
                let age = nowS - e.at
                guard age >= -30, age <= flowWindow, let a = path(e.from), let b = path(e.to), a != b else { continue }
                if b.starts(with: a) {                      // outward: Coordinator toward the node
                    for (x, y) in zip(b[(a.count - 1)...], b[a.count...]) { flows.append(BoardFlow(from: x, to: y, kind: .prompt)) }
                } else if a.starts(with: b) {               // back up toward Coordinator
                    for (x, y) in zip(a[(b.count - 1)...], a[b.count...]).reversed() {
                        flows.append(BoardFlow(from: y, to: x, kind: .report))
                    }
                } else if let x = a.last, let y = b.last {  // unrelated ends (a job to its department)
                    flows.append(BoardFlow(from: x, to: y, kind: e.kind == .waitingNew ? .report : .prompt))
                }
            }
        }
        for m in members where !flowServerSet.contains(memberServer(m)) {
            if m.kind == .session, let r = row(for: m), let sent = r.session.lastSentAt, nowS - sent >= 0, nowS - sent <= flowWindow {
                // A prompt typed through the console: Coordinator -> department -> ... -> session.
                var path = [m.id] + chain(m.id)
                path.append(BoardInput.coordinatorID)
                path.reverse()
                for (a, b) in zip(path, path.dropFirst()) where onBoard.contains(b) || b == m.id {
                    flows.append(BoardFlow(from: a, to: b, kind: .prompt))
                }
            }
            if m.kind == .engineer, let p = parent[m.id]?.id {
                if let s = m.started, m.ended == nil, nowS - s >= 0, nowS - s <= flowWindow, let me = boardID(m.id) {
                    flows.append(BoardFlow(from: p, to: me, kind: .prompt))
                }
                if let e = m.ended, nowS - e >= 0, nowS - e <= flowWindow, let me = boardID(m.id) {
                    flows.append(BoardFlow(from: me, to: p, kind: .report))
                }
            }
        }
        return BoardInput(coordinator: coordinator, departments: branches, jobs: jobsByDept, unlinkedJobs: unlinked.sorted { $0.title < $1.title },
                          flows: flows)
    }

    /// The worst status among a department's chips, with "N needs you" when any do.
    static func rollUp(_ items: [BoardItem]) -> (BoardStatus, String) {
        guard let worst = items.min(by: { $0.status.rank < $1.status.rank }) else { return (.idle, "Idle") }
        if worst.status == .needsYou {
            let n = items.filter { $0.status == .needsYou }.count
            return (.needsYou, "\(n) needs you")
        }
        if worst.status == .unknown { return (.idle, "Idle") }
        return (worst.status, worst.status.text)
    }

    static func matchJob(_ n: GraphNode, _ jobs: [Job]) -> Job? {
        let parts = n.id.split(separator: ":", maxSplits: 2).map(String.init)
        let name = parts.count == 3 ? parts[2] : n.label
        let server = (parts.count == 3 ? parts[1] : n.serverId ?? "").lowercased()
        return jobs.first { $0.id == "\(server)/\(name)" || $0.id == "\(server):\(name)" }
            ?? jobs.first { $0.serverId.lowercased() == server && ($0.label == n.label || $0.id.hasSuffix("/\(name)") || $0.label.hasSuffix(".\(name)")) }
            ?? jobs.first { $0.id.hasSuffix("/\(name)") }
    }

    static func label(of n: GraphNode, rows: [SessionRow]) -> String {
        if n.kind == .engineer { return n.engineerId ?? n.label }
        if n.kind == .session, let t = n.terminalId,
           let r = rows.first(where: { $0.key.terminalId == t && $0.key.server.lowercased() == (n.serverId ?? "").lowercased() }) {
            return r.displayName
        }
        return n.name ?? n.label
    }

    static func shortBrief(_ b: String) -> String {
        var s = (b as NSString).lastPathComponent
        if s.hasSuffix(".md") { s = String(s.dropLast(3)) }
        let parts = s.split(separator: "-")
        return parts.count > 2 ? parts.suffix(2).joined(separator: "-") : s
    }

    static func briefPath(_ b: String) -> String {
        var s = b
        if !s.contains("/") { s = "briefs/" + s }
        if !s.hasSuffix(".md") { s += ".md" }
        return s
    }

    static func ago(_ seconds: Double) -> String {
        let s = max(0, Int(seconds))
        if s < 60 { return "\(s) s" }
        if s < 3600 { return "\(s / 60) min" }
        if s < 86_400 { return "\(s / 3600) h \(s % 3600 / 60) min" }
        return "\(s / 86_400) d"
    }
}
