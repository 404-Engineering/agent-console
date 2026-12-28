import Foundation
import CoreGraphics
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

private let now = Date(timeIntervalSince1970: 1_797_606_000)

private func decodeGraph(_ obj: [String: Any]) -> GraphResponse {
    try! JSONDecoder().decode(GraphResponse.self, from: JSONSerialization.data(withJSONObject: obj))
}

/// A big synthetic graph: `depts` departments; the first has `pms` PMs with `engineers` engineers each,
/// some finished; plus jobs with and without a session to start.
private func syntheticGraph(depts: Int, pms: Int, engineers: Int, unlinkedJobs: Int = 3) -> GraphResponse {
    var nodes: [[String: Any]] = [["id": "coordinator", "kind": "coordinator", "label": "Coordinator"]]
    var edges: [[String: Any]] = []
    func edge(_ f: String, _ t: String, _ k: String, _ c: String = "reliable") {
        edges.append(["from": f, "to": t, "kind": k, "source": "ps", "confidence": c])
    }
    for d in 0..<depts {
        let did = "dept:d\(d)"
        nodes.append(["id": did, "kind": "department", "label": "department-number-\(d)", "department_id": "d\(d)",
                      "server_id": d % 3 == 0 ? "linux" : "mac"])
        edge("coordinator", did, "can_route_to")
        let pmCount = d == 0 ? pms : (d < 4 ? 1 : 0)
        for p in 0..<pmCount {
            let sid = "session:mac:t\(d)_\(p)"
            nodes.append(["id": sid, "kind": "session", "label": "pm", "server_id": "mac", "terminal_id": "t\(d)_\(p)",
                          "name": "a rather long PM name \(d)-\(p)", "department_id": "d\(d)", "state": "working"])
            edge(did, sid, "has_session")
            let engCount = d == 0 ? engineers : 2
            for e in 0..<engCount {
                let finished = e % 4 == 3
                let eid = "engineer:E\(d)\(p)\(e):1"
                nodes.append(["id": eid, "kind": "engineer", "label": "E\(e)", "engineer_id": "E\(d)\(p)\(e)",
                              "brief": "project-e\(e)-some-task", "state": finished ? "finished" : "running",
                              "started": 1_797_600_000.0, "ended": finished ? 1_797_605_000.0 : NSNull(),
                              "department_id": "d\(d)"])
                edge(sid, eid, "started", finished ? "heuristic" : "reliable")
            }
            nodes.append(["id": "job:mac:j\(d)_\(p)", "kind": "job", "label": "job number \(d)-\(p) 09:35",
                          "job_kind": "launchd", "server_id": "mac", "department_id": "d\(d)"])
            edges.append(["from": "job:mac:j\(d)_\(p)", "to": sid, "kind": "job_fired", "source": "launchd", "confidence": "reliable"])
        }
    }
    for j in 0..<unlinkedJobs {
        nodes.append(["id": "job:mac:u\(j)", "kind": "job", "label": "unlinked job \(j)", "job_kind": "launchd", "server_id": "mac"])
    }
    return decodeGraph(["generated_at": 1_797_606_000.0, "window_s": 86400, "finished_24h": true,
                        "nodes": nodes, "edges": edges])
}

private func previewGraph() -> GraphResponse {
    try! JSONDecoder().decode(GraphResponse.self, from: AppModel.fixtureData("preview_graph"))
}

/// Every pair of chips (their full drawn area, label included) keeps clear of each other.
private func overlaps(_ layout: BoardLayout) -> [String] {
    var out: [String] = []
    let cs = layout.chips
    for i in cs.indices {
        for j in cs.indices where j > i && cs[i].labelRect.intersects(cs[j].labelRect) {
            out.append("\(cs[i].id) x \(cs[j].id)")
        }
    }
    return out
}

private func isOctilinear(_ a: CGPoint, _ b: CGPoint) -> Bool {
    let dx = abs(b.x - a.x), dy = abs(b.y - a.y)
    return dx < 0.01 || dy < 0.01 || abs(dx - dy) < 0.01
}

@MainActor
@Suite("Radial board layout")
struct RadialBoardLayoutTests {
    // MARK: Builder

    @Test func previewBoardMatchesTheMockup() {
        let model = AppModel.preview()
        let input = BoardBuilder.make(graph: previewGraph(), rows: model.rows, jobs: model.jobs, now: now)
        // 11 departments: the 5 busiest stay, 6 fold into one chip.
        #expect(input.departments.count == 6)
        #expect(input.departments.first?.item.title == "workshop")
        #expect(input.departments.last?.item.kind == .idleGroup)
        #expect(input.departments.last?.item.title == "6 idle departments")
        let eng = input.departments[0]
        let pm1 = eng.children.first { $0.item.title == "agent-console PM" }
        #expect(pm1?.children.count == 7)                       // S3, D3-D7, and "+3 done"
        #expect(pm1?.children.last?.item.title == "+3 done")
        #expect(pm1?.children.last?.item.detail.members.sorted() == ["D2", "E6", "R1"])
        let pm2 = eng.children.first { $0.item.title == "demo-sim PM" }
        #expect(Set(pm2?.children.map(\.item.title) ?? []) == ["E9 · backup", "E10 · model fit", "E11"])
        let e10 = pm2?.children.first { $0.item.title.hasPrefix("E10") }?.item
        #expect(e10?.status == .stalled)
        #expect(e10?.detail.sessionRowID == "Mac/term_mac4")
        #expect(e10?.detail.startedBy.contains("reliable") == true)
        let lab = input.departments.first { $0.item.title == "lab-monitor" }
        #expect(lab?.item.status == .needsYou)
        #expect(lab?.item.linkDashed == true)                // guessed route: dashed
        #expect(input.jobs["dept:sensitive-team"]?.count == 2)
        #expect(input.jobs[BoardInput.idleGroupID]?.map(\.title) == ["intake: mail check"])
        #expect(Set(input.unlinkedJobs.map(\.title)) == ["vps-backup 02:30", "iOS re-sign ~01:00"])
        #expect(input.unlinkedJobs.first { $0.title.hasPrefix("vps") }?.status == .missed)
        // A prompt just sent to the PM, an engineer just started, one just finished.
        #expect(input.flows.contains(BoardFlow(from: "coordinator", to: "dept:workshop", kind: .prompt)))
        #expect(input.flows.contains { $0.kind == .report && $0.from == "fold:session:mac:term_mac1" })
    }

    @Test func hidingFinishedRemovesTheFold() {
        let input = BoardBuilder.make(graph: previewGraph(), now: now, includeFinished: false)
        let all = input.departments.flatMap(\.allItems)
        #expect(!all.contains { $0.kind == .doneFold })
        #expect(!all.contains { $0.title == "E6" })
    }

    @Test func shellSessionChipShowsItsWorkspaceLabelNotTheTerminalID() throws {
        let terminal = "term_66310b04c26c049"
        let sid = "session:mac:\(terminal)"
        let graph = decodeGraph(["generated_at": 1_797_606_000.0, "window_s": 86400, "finished_24h": false,
                                 "nodes": [["id": "coordinator", "kind": "coordinator", "label": "Coordinator"],
                                           ["id": "dept:shell", "kind": "department", "label": "shell-dept",
                                            "department_id": "shell", "server_id": "mac"],
                                           ["id": sid, "kind": "session", "label": terminal,
                                            "server_id": "mac", "terminal_id": terminal,
                                            "workspace_label": "touchid-test", "state": "idle"]],
                                 "edges": [["from": "dept:shell", "to": sid, "kind": "has_session",
                                            "source": "ps", "confidence": "reliable"]]])
        let base = AppModel.preview().rows[0]
        let session = try JSONDecoder().decode(Session.self, from: JSONSerialization.data(withJSONObject: [
            "server_id": "mac", "terminal_id": terminal, "state": "idle"]))
        let row = SessionRow(key: SessionKey(server: "mac", terminalId: terminal), session: session,
                             serverStale: false, indicator: base.indicator)
        let input = BoardBuilder.make(graph: graph, rows: [row], now: now)
        let item = try #require(input.departments.flatMap(\.allItems).first { $0.id == sid })
        #expect(item.title == "touchid-test")
        #expect(item.detail.sessionRowID == row.id)
    }

    @Test func sessionRowDisplayNameUsesWorkspaceLabelForShellPanes() throws {
        let terminal = "term_66310b04c26c049"
        let graph = decodeGraph(["generated_at": 1_797_606_000.0, "window_s": 86400, "finished_24h": false,
                                 "nodes": [["id": "session:mac:\(terminal)", "kind": "session", "label": terminal,
                                            "server_id": "mac", "terminal_id": terminal,
                                            "workspace_label": "touchid-test", "state": "idle"]],
                                 "edges": []])
        let base = AppModel.preview().rows[0]
        func row(_ extra: [String: Any]) throws -> SessionRow {
            let s = try JSONDecoder().decode(Session.self, from: JSONSerialization.data(withJSONObject:
                ["server_id": "mac", "terminal_id": terminal, "state": "idle"].merging(extra) { $1 }))
            return SessionRow(key: SessionKey(server: "mac", terminalId: terminal), session: s,
                              serverStale: false, indicator: base.indicator)
        }
        let shell = try row([:])
        #expect(shell.displayName == terminal)   // no label yet
        let merged = SessionRow.applyingWorkspaceLabels([shell], graph: graph)
        #expect(merged[0].displayName == "touchid-test")
        // A real session name still wins over the workspace label.
        let named = SessionRow.applyingWorkspaceLabels([try row(["name": "Engineer 7"])], graph: graph)
        #expect(named[0].displayName == "Engineer 7")
        // No graph: rows unchanged.
        #expect(SessionRow.applyingWorkspaceLabels([shell], graph: nil) == [shell])
    }

    @Test func rollUpCountsNeedsYou() {
        func item(_ s: BoardStatus) -> BoardItem { BoardItem(id: UUID().uuidString, kind: .session, title: "x", status: s, statusText: s.text) }
        #expect(BoardBuilder.rollUp([item(.working), item(.needsYou), item(.needsYou)]) == (.needsYou, "2 needs you"))
        #expect(BoardBuilder.rollUp([item(.working), item(.failed)]).0 == .failed)
        #expect(BoardBuilder.rollUp([]) == (.idle, "Idle"))
    }

    @Test func mergeDedupesNodesAndEdges() {
        let g = previewGraph()
        let merged = BoardBuilder.merge([g, g])
        #expect(merged?.nodes.count == g.nodes.count)
        #expect(merged?.edges.count == g.edges.count)
        #expect(BoardBuilder.merge([]) == nil)
    }

    @Test func briefNames() {
        #expect(BoardBuilder.briefPath("agent-console-b3") == "briefs/agent-console-b3.md")
        #expect(BoardBuilder.briefPath("briefs/x.md") == "briefs/x.md")
        #expect(BoardBuilder.shortBrief("agent-console-d6-r3-radial") == "r3-radial")
    }

    // MARK: Layout

    @Test func previewLayoutHasNoOverlaps() {
        let model = AppModel.preview()
        let layout = RadialBoardLayout.layout(BoardBuilder.make(graph: previewGraph(), rows: model.rows, jobs: model.jobs, now: now))
        #expect(overlaps(layout).isEmpty, "\(overlaps(layout))")
        #expect(layout.chips.count == 1 + 6 + 2 + 2 + 1 + 1 + 7 + 3 + 5)
    }

    @Test(arguments: [(1, 1, 0), (6, 2, 4), (11, 2, 9), (12, 3, 14), (20, 1, 25)])
    func syntheticLayoutsHaveNoOverlaps(depts: Int, pms: Int, engineers: Int) {
        let layout = RadialBoardLayout.layout(BoardBuilder.make(graph: syntheticGraph(depts: depts, pms: pms, engineers: engineers), now: now))
        #expect(overlaps(layout).isEmpty, "\(overlaps(layout))")
        // Chips also keep clear of the Linux server pour around Coordinator.
        for c in layout.chips where c.item.kind != .coordinator {
            #expect(!c.labelRect.intersects(layout.pour), "\(c.id)")
        }
    }

    @Test(arguments: [CGSize(width: 1440, height: 900), CGSize(width: 1000, height: 820),
                      CGSize(width: 520, height: 380), CGSize(width: 320, height: 220)])
    func labelsStayInsideTheFrame(frame: CGSize) {
        for graph in [previewGraph(), syntheticGraph(depts: 12, pms: 3, engineers: 14)] {
            let layout = RadialBoardLayout.layout(BoardBuilder.make(graph: graph, now: now))
            let t = layout.transform(in: frame)
            let bounds = CGRect(origin: .zero, size: frame).insetBy(dx: -0.5, dy: -0.5)
            for c in layout.chips {
                let r = c.labelRect.insetBy(dx: -6, dy: -6).applying(t)   // pins stick out 6 pt
                #expect(bounds.contains(r), "\(c.id) \(r) outside \(frame)")
            }
            // Fitted boards are never cropped: both sides fit, one fills.
            let s = layout.fitScale(in: frame)
            #expect(layout.size.width * s <= frame.width + 0.01 && layout.size.height * s <= frame.height + 0.01)
        }
    }

    @Test func coordinatorIsInTheMiddleAndDepartmentsRingAroundIt() {
        let layout = RadialBoardLayout.layout(BoardBuilder.make(graph: previewGraph(), now: now))
        let coordinator = layout.chip("coordinator")!.rect
        let pour = layout.pour
        #expect(pour.contains(coordinator))
        let depts = layout.chips.filter { $0.tier == 1 }
        #expect(depts.count == 6)
        // The busiest department sits on top, straight above Coordinator.
        let eng = layout.chip("dept:workshop")!.rect
        #expect(eng.maxY < coordinator.minY)
        #expect(abs(eng.midX - coordinator.midX) < 1)
        // Children fan outward: each engineer is further from Coordinator than its department.
        func dist(_ r: CGRect) -> CGFloat { hypot((r.midX - coordinator.midX) / RadialBoardLayout.Metrics.aspect, r.midY - coordinator.midY) }
        for c in layout.chips where c.tier == 3 { #expect(dist(c.rect) > dist(eng)) }
    }

    @Test func tracesUse45DegreeBendsAndLandOnPins() {
        let layout = RadialBoardLayout.layout(BoardBuilder.make(graph: previewGraph(), now: now))
        #expect(!layout.traces.isEmpty)
        for t in layout.traces {
            for (a, b) in zip(t.points, t.points.dropFirst()) {
                #expect(isOctilinear(a, b), "\(t.from) -> \(t.to): \(a) \(b)")
            }
            let from = layout.chip(t.from)!, to = layout.chip(t.to)!
            #expect(Self.onPin(t.points.first!, from), "\(t.from)")
            #expect(Self.onPin(t.points.last!, to), "\(t.to)")
        }
        // A via at every bend.
        for bend in layout.traces.flatMap({ $0.points.dropFirst().dropLast() }) {
            #expect(layout.vias.contains { $0.distance(to: bend) < 1 })
        }
        // Guessed links are dashed; Coordinator -> lab-monitor is one.
        #expect(layout.traces.first { $0.to == "dept:lab-monitor" }?.dashed == true)
        #expect(layout.traces.first { $0.to == "dept:workshop" }?.dashed == false)
        // Unlinked jobs have no trace.
        #expect(!layout.traces.contains { $0.from == "job:mac:vps-backup" })
        #expect(layout.traces.contains { $0.from == "job:mac:sensitive-morning" && $0.to == "session:mac:term_mac7" })
    }

    static func onPin(_ p: CGPoint, _ chip: BoardChip) -> Bool {
        if chip.item.kind == .job {
            return abs(p.y - chip.rect.midY) < 0.01 && (abs(p.x - chip.rect.minX) < 0.01 || abs(p.x - chip.rect.maxX) < 0.01)
        }
        return [BoardSide.top, .bottom, .left, .right].contains { side in
            RadialBoardLayout.pins(on: chip.rect, side: side).contains { $0.distance(to: p) < 0.01 }
        }
    }

    @Test(arguments: [(CGPoint(x: 0, y: 0), true, CGPoint(x: 40, y: -200)),
                      (CGPoint(x: 0, y: 0), true, CGPoint(x: 300, y: -60)),
                      (CGPoint(x: 0, y: 0), false, CGPoint(x: -300, y: 20)),
                      (CGPoint(x: 0, y: 0), false, CGPoint(x: -30, y: 200)),
                      (CGPoint(x: 5, y: 5), true, CGPoint(x: 5, y: 90))])
    func routesAreOctilinear(a: CGPoint, vertical: Bool, b: CGPoint) {
        let pts = RadialBoardLayout.route(from: a, vertical: vertical, to: b)
        #expect(pts.first == a && pts.last == b)
        for (p, q) in zip(pts, pts.dropFirst()) { #expect(isOctilinear(p, q)) }
        // Leaves in the asked direction.
        if pts.count > 1 {
            let first = (pts[0], pts[1])
            #expect(vertical ? abs(first.0.x - first.1.x) < 0.01 : abs(first.0.y - first.1.y) < 0.01)
        }
    }

    @Test func facingSides() {
        let r = CGRect(x: 0, y: 0, width: 100, height: 50)
        #expect(RadialBoardLayout.facingSide(of: r, toward: CGPoint(x: 50, y: -100)) == .top)
        #expect(RadialBoardLayout.facingSide(of: r, toward: CGPoint(x: 50, y: 300)) == .bottom)
        #expect(RadialBoardLayout.facingSide(of: r, toward: CGPoint(x: 400, y: 30)) == .right)
        #expect(RadialBoardLayout.facingSide(of: r, toward: CGPoint(x: -400, y: 30)) == .left)
    }

    @Test func emptyGraphStillDrawsCoordinator() {
        let g = decodeGraph(["generated_at": 0.0, "window_s": 86400, "finished_24h": false,
                             "nodes": [["id": "coordinator", "kind": "coordinator", "label": "Coordinator"]], "edges": []])
        let layout = RadialBoardLayout.layout(BoardBuilder.make(graph: g, now: now))
        #expect(layout.chips.map(\.id) == ["coordinator"])
        #expect(layout.traces.isEmpty)
        #expect(layout.size.width > 0 && layout.size.height > 0)
    }

    // MARK: Pulses

    @Test func pulsesFollowTheirTraces() {
        let model = AppModel.preview()
        let input = BoardBuilder.make(graph: previewGraph(), rows: model.rows, jobs: model.jobs, now: now)
        let layout = RadialBoardLayout.layout(input)
        let pulses = PulseRules.pulses(for: input.flows, in: layout)
        #expect(pulses.count >= 3)
        let coordinatorEng = pulses.first { layout.traces[$0.trace].to == "dept:workshop" }
        #expect(coordinatorEng?.reversed == false && coordinatorEng?.kind == .prompt)
        let report = pulses.first { $0.kind == .report }
        #expect(report?.reversed == true)                         // trace runs PM -> fold; the report goes back
        // Nothing flows a few minutes later: no pulses, so no animation.
        let later = BoardBuilder.make(graph: previewGraph(), rows: model.rows, jobs: model.jobs, now: now.addingTimeInterval(600))
        #expect(PulseRules.pulses(for: later.flows, in: RadialBoardLayout.layout(later)).isEmpty)
    }

    // FL1: pulses from real flow events.

    private func flowEvent(_ id: String, _ from: String, _ to: String, _ kind: AgentConsoleKit.FlowKind, ago: Double = 5) -> FlowEvent {
        FlowEvent(id: id, at: now.timeIntervalSince1970 - ago, from: from, to: to, kind: kind, source: "test")
    }

    private func pulseSet(_ events: [FlowEvent], servers: Set<String>, at t: Date? = nil) -> (BoardLayout, [BoardPulse]) {
        let model = AppModel.preview()
        let input = BoardBuilder.make(graph: previewGraph(), rows: model.rows, jobs: model.jobs, now: t ?? now,
                                      flowEvents: events, flowServers: servers)
        let layout = RadialBoardLayout.layout(input)
        return (layout, PulseRules.pulses(for: input.flows, in: layout))
    }

    @Test func flowEventsDrivePulsesAndReplaceTheInferenceForTheirServers() {
        // A server that sends flow events but has none now: no pulses at all (the inference is off for it).
        #expect(pulseSet([], servers: ["mac", "linux"]).1.isEmpty)
        // A server with no flow events keeps today's inference.
        #expect(pulseSet([], servers: []).1.count >= 3)

        // Owner answers a waiting item of the workshop department: Coordinator -> department, outward.
        let (layout, pulses) = pulseSet([flowEvent("a1", "owner", "dept:workshop", .waitingAnswer)], servers: ["mac", "linux"])
        #expect(pulses.count == 1)
        let p = pulses[0]
        #expect(layout.traces[p.trace].from == "coordinator" && layout.traces[p.trace].to == "dept:workshop")
        #expect(p.reversed == false && p.kind == .prompt)

        // A new waiting item: department -> Owner (Coordinator's end): back toward Coordinator, a report.
        let up = pulseSet([flowEvent("w1", "dept:workshop", "owner", .waitingNew)], servers: ["mac"])
        #expect(up.1.count == 1)
        #expect(up.0.traces[up.1[0].trace].to == "dept:workshop")
        #expect(up.1[0].reversed == true && up.1[0].kind == .report)
    }

    @Test func flowPulsesFollowTheChainDownToASession() {
        // Owner sent input to a session: the pulse runs Coordinator -> department -> ... -> session.
        let (layout, pulses) = pulseSet([flowEvent("i1", "owner", "session:mac:term_mac1", .input)], servers: ["mac"])
        #expect(pulses.count >= 2)
        #expect(pulses.allSatisfy { $0.kind == .prompt && !$0.reversed })
        let ends = Set(pulses.flatMap { [layout.traces[$0.trace].from, layout.traces[$0.trace].to] })
        #expect(ends.contains("coordinator"))
        #expect(ends.contains("session:mac:term_mac1"))
    }

    @Test func oldAndUnknownFlowEventsShowNothing() {
        let model = AppModel.preview()
        // Older than the 90 s pulse window.
        #expect(pulseSet([flowEvent("o1", "owner", "dept:workshop", .input, ago: 600)], servers: ["mac"]).1.isEmpty)
        // A node that is not on the board.
        #expect(pulseSet([flowEvent("u1", "owner", "dept:no-such", .input)], servers: ["mac"]).1.isEmpty)
        // Both ends the same node.
        #expect(pulseSet([flowEvent("s1", "coordinator", "owner", .input)], servers: ["mac"]).1.isEmpty)
        _ = model
    }

    @Test func flowLogDedupesPrunesAndCaps() {
        var log = FlowLog()
        let t = now.timeIntervalSince1970
        log.add([FlowEvent(id: "a", at: t - 10, from: "owner", to: "coordinator", kind: .input, source: "audit"),
                 FlowEvent(id: "a", at: t - 10, from: "owner", to: "coordinator", kind: .input, source: "audit"),
                 FlowEvent(id: "old", at: t - 4000, from: "owner", to: "coordinator", kind: .input, source: "audit")], now: now)
        #expect(log.events.map(\.id) == ["a"])
        log.add((0..<600).map { FlowEvent(id: "n\($0)", at: t - 100 + Double($0) / 10, from: "a", to: "b", kind: .spawn, source: "spawns") }, now: now)
        #expect(log.events.count == FlowLog.cap)
        #expect(log.latest == log.events.last?.at)
        log.prune(now: now.addingTimeInterval(7200))
        #expect(log.events.isEmpty)
    }

    @Test func pulsesAnimateOnlyWhenTheyShould() {
        #expect(PulseRules.shouldAnimate(pulseCount: 2, paused: false, windowActive: true, reduceMotion: false))
        #expect(!PulseRules.shouldAnimate(pulseCount: 0, paused: false, windowActive: true, reduceMotion: false))
        #expect(!PulseRules.shouldAnimate(pulseCount: 2, paused: true, windowActive: true, reduceMotion: false))
        #expect(!PulseRules.shouldAnimate(pulseCount: 2, paused: false, windowActive: false, reduceMotion: false))
        #expect(!PulseRules.shouldAnimate(pulseCount: 2, paused: false, windowActive: true, reduceMotion: true))
        #expect(PulseRules.progress(at: 1.2, period: 2.4) == 0.5)
        #expect(PulseRules.progress(at: 2.4, period: 2.4) == 0)
    }

    @Test func polylineSegments() {
        let pts = [CGPoint(x: 0, y: 0), CGPoint(x: 10, y: 0), CGPoint(x: 10, y: 10)]
        #expect(RadialBoardLayout.length(of: pts) == 20)
        #expect(RadialBoardLayout.segment(of: pts, from: 5, to: 15) == [CGPoint(x: 5, y: 0), CGPoint(x: 10, y: 0), CGPoint(x: 10, y: 5)])
        #expect(RadialBoardLayout.segment(of: pts, from: -10, to: 2) == [CGPoint(x: 0, y: 0), CGPoint(x: 2, y: 0)])
        #expect(RadialBoardLayout.simplify([CGPoint(x: 0, y: 0), CGPoint(x: 5, y: 0), CGPoint(x: 10, y: 0)]).count == 2)
    }
}
