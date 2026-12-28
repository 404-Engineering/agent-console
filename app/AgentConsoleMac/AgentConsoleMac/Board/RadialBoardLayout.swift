import Foundation
import CoreGraphics

// The radial circuit board's geometry (mockup R3PcbMap): Coordinator in the centre, departments in a
// ring, each department's PMs and engineers fanning outward, job crystals at the outer edge.
// Positions are planned in polar coordinates on an ellipse, converted to points, and pushed
// outward until nothing overlaps. Traces run PCB-style: straight runs with 45° bends and a via
// at every bend. Pure functions, unit-tested; the view only draws what this returns.

nonisolated enum BoardSide: Sendable, Hashable {
    case top, bottom, left, right
    var isVertical: Bool { self == .top || self == .bottom }
}

nonisolated struct BoardChip: Identifiable, Equatable, Sendable {
    var item: BoardItem
    /// The chip body (for a job, the crystal itself).
    var rect: CGRect
    /// Everything drawn for the chip, including text outside the body. Must stay inside the frame.
    var labelRect: CGRect
    /// Sides that carry pins.
    var pins: Set<BoardSide>
    /// 0 = Coordinator, 1 = department ring, 2 = PMs, 3 = engineers, 4 = crystals.
    var tier: Int
    var id: String { item.id }
}

nonisolated struct BoardTrace: Equatable, Sendable {
    var from: String
    var to: String
    var points: [CGPoint]
    /// A guessed link: drawn as a dashed ratsnest line.
    var dashed: Bool
}

nonisolated struct BoardLayout: Equatable, Sendable {
    var size: CGSize
    var chips: [BoardChip]
    var traces: [BoardTrace]
    var vias: [CGPoint]
    /// The faint Linux copper pour under Coordinator.
    var pour: CGRect
    var holes: [CGPoint]

    func chip(_ id: String) -> BoardChip? { chips.first { $0.id == id } }

    /// The chip under a point (board coordinates).
    func chip(at p: CGPoint) -> BoardChip? {
        chips.first { $0.labelRect.insetBy(dx: -4, dy: -4).contains(p) }
    }

    /// Uniform scale that fits the whole board into a frame.
    func fitScale(in frame: CGSize) -> CGFloat {
        guard size.width > 0, size.height > 0, frame.width > 0, frame.height > 0 else { return 1 }
        return min(frame.width / size.width, frame.height / size.height)
    }

    /// Board -> frame transform: fitted, times `zoom`, centred when it is smaller than the frame.
    func transform(in frame: CGSize, zoom: CGFloat = 1) -> CGAffineTransform {
        let s = fitScale(in: frame) * zoom
        let dx = max(0, (frame.width - size.width * s) / 2)
        let dy = max(0, (frame.height - size.height * s) / 2)
        return CGAffineTransform(translationX: dx, y: dy).scaledBy(x: s, y: s)
    }
}

nonisolated enum RadialBoardLayout {
    nonisolated enum Metrics {
        static let coordinator = CGSize(width: 176, height: 120)
        static let department = CGSize(width: 184, height: 50)
        static let tier1 = CGSize(width: 184, height: 58)
        static let tier2 = CGSize(width: 124, height: 62)
        static let fold = CGSize(width: 96, height: 62)
        static let crystal = CGSize(width: 56, height: 16)
        static let crystalLabel = CGSize(width: 160, height: 50)
        /// Clear space between chips (pins stick out 6 pt).
        static let gap: CGFloat = 14
        /// Ellipse: x radius = r * aspect, so the board fills a landscape frame.
        static let aspect: CGFloat = 1.75
        static let ringRadius: CGFloat = 150
        static let tierStep: CGFloat = 84
        static let rowStep: CGFloat = 70
        static let margin: CGFloat = 30
        static let pitch: CGFloat = 8
        static let pinTip: CGFloat = 3
        /// Engineers alternate between two rows when a PM has more than this many.
        static let singleRowMax = 3
    }

    // MARK: Layout

    static func layout(_ input: BoardInput) -> BoardLayout {
        var placer = Placer()
        let coordinatorRect = CGRect(center: .zero, size: Metrics.coordinator)
        let pour = coordinatorRect.insetBy(dx: -40, dy: -34)
        placer.occupied.append(pour)
        placer.chips.append(BoardChip(item: input.coordinator, rect: coordinatorRect, labelRect: coordinatorRect,
                                      pins: [.top, .bottom, .left, .right], tier: 0))

        // ---- sectors: one per department (busiest first, centred on top) plus one for unlinked jobs
        enum SectorKind { case dept(Int), unlinked }
        var sectors: [(kind: SectorKind, weight: Double)] = input.departments.enumerated().map { i, b in
            (.dept(i), Double(1 + b.descendantCount + (input.jobs[b.item.id]?.count ?? 0)))
        }
        if !input.unlinkedJobs.isEmpty {
            let at = max(1, (sectors.count + 1) / 2)
            sectors.insert((.unlinked, max(1, Double(input.unlinkedJobs.count) * 0.6)), at: min(at, sectors.count))
        }
        let n = Double(max(sectors.count, 1))
        let total = sectors.reduce(0) { $0 + $1.weight }
        let spans = sectors.map { 2 * Double.pi * (0.5 / n + 0.5 * $0.weight / max(total, 1)) }
        var starts: [Double] = []
        var a = -Double.pi / 2 - (spans.first ?? 0) / 2
        for s in spans { starts.append(a); a += s }

        // ---- department ring
        var deptSlots: [Slot] = []
        for (k, sector) in sectors.enumerated() {
            if case .dept(let i) = sector.kind {
                deptSlots.append(Slot(item: input.departments[i].item, size: Metrics.department,
                                      angle: starts[k] + spans[k] / 2, tier: 1, pins: [.top, .bottom, .left, .right]))
            }
        }
        let ringR = placer.place(deptSlots, from: Metrics.ringRadius)

        // ---- each sector fans outward
        for (k, sector) in sectors.enumerated() {
            let start = starts[k], span = spans[k]
            switch sector.kind {
            case .unlinked:
                let slots = spread(input.unlinkedJobs, start: start, span: span).map {
                    Slot(item: $0.0, size: Metrics.crystalLabel, angle: $0.1, tier: 4, pins: [])
                }
                placer.place(slots, from: ringR + Metrics.tierStep)
            case .dept(let i):
                let branch = input.departments[i]
                var outer = ringR
                // tier 1: sub-sectors sized by how many chips fan out under each
                let shares = branch.children.map { Double(max(1, $0.children.count)) }
                let shareTotal = shares.reduce(0, +)
                var t1Slots: [Slot] = []
                var subSectors: [(Double, Double)] = []
                var s0 = start
                for (j, child) in branch.children.enumerated() {
                    let sub = span * shares[j] / max(shareTotal, 1)
                    subSectors.append((s0, sub))
                    t1Slots.append(Slot(item: child.item, size: size(for: child.item, tier: 2), angle: s0 + sub / 2,
                                        tier: 2, pins: [.top, .bottom]))
                    s0 += sub
                }
                if !t1Slots.isEmpty { outer = placer.place(t1Slots, from: ringR + Metrics.tierStep) }
                // tier 2: engineers under each PM, in one or two staggered rows
                var row0: [Slot] = [], row1: [Slot] = []
                for (j, child) in branch.children.enumerated() where !child.children.isEmpty {
                    let (ss, sp) = subSectors[j]
                    let two = child.children.count > Metrics.singleRowMax
                    for (idx, pair) in spread(child.children.map(\.item), start: ss, span: sp).enumerated() {
                        let slot = Slot(item: pair.0, size: size(for: pair.0, tier: 3), angle: pair.1, tier: 3, pins: [.top, .bottom])
                        if two && idx % 2 == 1 { row1.append(slot) } else { row0.append(slot) }
                    }
                }
                if !row0.isEmpty { outer = placer.place(row0, from: outer + Metrics.tierStep) }
                if !row1.isEmpty { outer = placer.place(row1, from: outer + Metrics.rowStep) }
                // crystals: beside the session they start, else spread over the sector
                let jobs = input.jobs[branch.item.id] ?? []
                if !jobs.isEmpty {
                    var used: [String: Int] = [:]
                    var loose: [BoardItem] = []
                    var slots: [Slot] = []
                    for j in jobs {
                        if let t = j.firesInto, let c = placer.chips.first(where: { $0.id == t }) {
                            let nth = used[t, default: 0]
                            used[t] = nth + 1
                            let ang = atan2(Double(c.rect.midY), Double(c.rect.midX) / Double(Metrics.aspect))
                            let off = Double(nth) * 0.09 * (nth % 2 == 0 ? 1 : -1)
                            slots.append(Slot(item: j, size: Metrics.crystalLabel, angle: ang + off, tier: 4, pins: []))
                        } else {
                            loose.append(j)
                        }
                    }
                    slots += spread(loose, start: start, span: span).map {
                        Slot(item: $0.0, size: Metrics.crystalLabel, angle: $0.1, tier: 4, pins: [])
                    }
                    // Same-angle crystals need separate radii; place them one at a time.
                    for s in slots { placer.place([s], from: outer + 56) }
                }
            }
        }

        // ---- frame: everything inside, with a margin
        var bounds = pour
        for c in placer.chips { bounds = bounds.union(c.labelRect.insetBy(dx: -6, dy: -6)) }
        let shift = CGAffineTransform(translationX: Metrics.margin - bounds.minX, y: Metrics.margin - bounds.minY)
        var chips = placer.chips.map { c -> BoardChip in
            var c = c
            c.rect = c.rect.applying(shift)
            c.labelRect = c.labelRect.applying(shift)
            return c
        }
        let size = CGSize(width: bounds.width + 2 * Metrics.margin, height: bounds.height + 2 * Metrics.margin)

        // ---- traces
        var router = Router(chips: chips)
        for b in input.departments {
            router.link(from: input.coordinator.id, to: b.item.id, dashed: b.item.linkDashed)
            for t1 in b.children {
                router.link(from: t1.item.linkFrom ?? b.item.id, to: t1.item.id, dashed: t1.item.linkDashed)
                for t2 in t1.children {
                    router.link(from: t2.item.linkFrom ?? t1.item.id, to: t2.item.id, dashed: t2.item.linkDashed)
                }
            }
        }
        for j in input.jobs.values.flatMap({ $0 }) + input.unlinkedJobs {
            if let t = j.firesInto { router.link(from: j.id, to: t, dashed: j.linkDashed) }
        }
        for (id, sides) in router.usedSides {
            if let i = chips.firstIndex(where: { $0.id == id }), chips[i].item.kind != .job {
                chips[i].pins.formUnion(sides)
            }
        }
        var vias: [CGPoint] = []
        for t in router.traces {
            for p in t.points.dropFirst().dropLast() where !vias.contains(where: { $0.distance(to: p) < 1 }) {
                vias.append(p)
            }
        }
        let inset: CGFloat = 14
        let holes = [CGPoint(x: inset, y: inset), CGPoint(x: size.width - inset, y: inset),
                     CGPoint(x: inset, y: size.height - inset), CGPoint(x: size.width - inset, y: size.height - inset)]
        return BoardLayout(size: size, chips: chips, traces: router.traces, vias: vias,
                           pour: pour.applying(shift), holes: holes)
    }

    static func size(for item: BoardItem, tier: Int) -> CGSize {
        switch item.kind {
        case .coordinator: Metrics.coordinator
        case .department, .idleGroup: Metrics.department
        case .doneFold: Metrics.fold
        case .job: Metrics.crystalLabel
        case .session, .engineer: tier <= 2 ? Metrics.tier1 : Metrics.tier2
        }
    }

    /// Spreads items evenly over an angular span (each in the middle of its share).
    static func spread<T>(_ items: [T], start: Double, span: Double) -> [(T, Double)] {
        let n = Double(items.count)
        return items.enumerated().map { ($0.element, start + span * (Double($0.offset) + 0.5) / n) }
    }

    /// A point on the board's ellipse at "radius" r and angle (0 = east, clockwise on screen).
    static func polar(_ r: CGFloat, _ angle: Double) -> CGPoint {
        CGPoint(x: r * Metrics.aspect * CGFloat(cos(angle)), y: r * CGFloat(sin(angle)))
    }

    nonisolated struct Slot {
        var item: BoardItem
        var size: CGSize
        var angle: Double
        var tier: Int
        var pins: Set<BoardSide>
    }

    /// Places groups of chips on rings, pushing each group outward until it touches nothing.
    nonisolated struct Placer {
        var chips: [BoardChip] = []
        var occupied: [CGRect] = []

        @discardableResult
        mutating func place(_ slots: [Slot], from radius: CGFloat) -> CGFloat {
            guard !slots.isEmpty else { return radius }
            var r = radius
            var rects: [(CGRect, CGRect)] = []
            for _ in 0..<2000 {
                rects = slots.map { s in
                    let c = RadialBoardLayout.polar(r, s.angle)
                    let label = CGRect(center: c, size: s.size)
                    if s.item.kind == .job {
                        let body = CGRect(x: c.x - Metrics.crystal.width / 2, y: label.minY,
                                          width: Metrics.crystal.width, height: Metrics.crystal.height)
                        return (body, label)
                    }
                    return (label, label)
                }
                if isClear(rects.map(\.1)) { break }
                r += 6
            }
            for (s, (body, label)) in zip(slots, rects) {
                chips.append(BoardChip(item: s.item, rect: body, labelRect: label, pins: s.pins, tier: s.tier))
                occupied.append(label)
            }
            return r
        }

        func isClear(_ rects: [CGRect]) -> Bool {
            let g = Metrics.gap / 2
            for (i, a) in rects.enumerated() {
                let pa = a.insetBy(dx: -g, dy: -g)
                if occupied.contains(where: { $0.insetBy(dx: -g, dy: -g).intersects(pa) }) { return false }
                for b in rects[(i + 1)...] where b.insetBy(dx: -g, dy: -g).intersects(pa) { return false }
            }
            return true
        }
    }

    // MARK: Routing

    /// Picks pins, avoiding pins already used on the same chip, and routes each link.
    nonisolated struct Router {
        var chips: [BoardChip]
        var traces: [BoardTrace] = []
        var usedPins: [String: [CGPoint]] = [:]
        var usedSides: [String: Set<BoardSide>] = [:]

        mutating func link(from: String, to: String, dashed: Bool) {
            guard let p = chips.first(where: { $0.id == from }), let c = chips.first(where: { $0.id == to }) else { return }
            let target = CGPoint(x: c.rect.midX, y: c.rect.midY)
            let sideP = p.item.kind == .job ? (target.x < p.rect.midX ? BoardSide.left : .right)
                : RadialBoardLayout.facingSide(of: p.rect, toward: target)
            let a = pin(on: p, side: sideP, toward: target)
            let dx = abs(target.x - a.x), dy = abs(target.y - a.y)
            let endsVertical = sideP.isVertical ? dy >= dx : dx < dy
            let sideC: BoardSide = c.item.kind == .job ? (a.x < c.rect.midX ? .left : .right)
                : endsVertical ? (a.y < target.y ? .top : .bottom) : (a.x < target.x ? .left : .right)
            let b = pin(on: c, side: sideC, toward: a)
            traces.append(BoardTrace(from: from, to: to,
                                     points: RadialBoardLayout.route(from: a, vertical: sideP.isVertical, to: b),
                                     dashed: dashed))
            usedSides[from, default: []].insert(sideP)
            usedSides[to, default: []].insert(sideC)
        }

        mutating func pin(on chip: BoardChip, side: BoardSide, toward p: CGPoint) -> CGPoint {
            let r = chip.rect
            if chip.item.kind == .job {   // a crystal's two ends
                return CGPoint(x: side == .left ? r.minX : r.maxX, y: r.midY)
            }
            let candidates = RadialBoardLayout.pins(on: r, side: side)
            let used = usedPins[chip.id, default: []]
            let along: (CGPoint) -> CGFloat = { side.isVertical ? abs($0.x - p.x) : abs($0.y - p.y) }
            let free = candidates.filter { c in !used.contains { $0.distance(to: c) < 0.5 } }
            let pick = free.min { along($0) < along($1) }
                ?? candidates.min { along($0) < along($1) } ?? CGPoint(x: r.midX, y: r.midY)
            usedPins[chip.id, default: []].append(pick)
            return pick
        }
    }

    /// The side of a chip that faces a point.
    static func facingSide(of r: CGRect, toward p: CGPoint) -> BoardSide {
        let dx = (p.x - r.midX) / max(r.width / 2, 1)
        let dy = (p.y - r.midY) / max(r.height / 2, 1)
        if abs(dy) >= abs(dx) { return dy < 0 ? .top : .bottom }
        return dx < 0 ? .left : .right
    }

    /// Pin tips along one side, on the 8 pt pitch (as in the mockup).
    static func pins(on r: CGRect, side: BoardSide) -> [CGPoint] {
        let length = side.isVertical ? r.width : r.height
        let count = max(1, Int((length - 14) / Metrics.pitch) + 1)
        return (0..<count).map { i in
            let off = 7.5 + Metrics.pitch * CGFloat(i)
            switch side {
            case .top: return CGPoint(x: r.minX + off, y: r.minY - Metrics.pinTip)
            case .bottom: return CGPoint(x: r.minX + off, y: r.maxY + Metrics.pinTip)
            case .left: return CGPoint(x: r.minX - Metrics.pinTip, y: r.minY + off)
            case .right: return CGPoint(x: r.maxX + Metrics.pinTip, y: r.minY + off)
            }
        }
    }

    /// PCB-style route: a straight run, a 45° run, a straight run. Leaves `a` vertically or horizontally.
    static func route(from a: CGPoint, vertical: Bool, to b: CGPoint) -> [CGPoint] {
        let dx = b.x - a.x, dy = b.y - a.y
        let sx: CGFloat = dx < 0 ? -1 : 1, sy: CGFloat = dy < 0 ? -1 : 1
        let adx = abs(dx), ady = abs(dy)
        var pts = [a]
        if vertical {
            if ady >= adx {
                let run = (ady - adx) / 2
                pts += [CGPoint(x: a.x, y: a.y + sy * run), CGPoint(x: b.x, y: b.y - sy * run)]
            } else {
                let stub = min(16, ady / 2)
                pts += [CGPoint(x: a.x, y: a.y + sy * stub), CGPoint(x: a.x + sx * (ady - stub), y: b.y)]
            }
        } else {
            if adx >= ady {
                let run = (adx - ady) / 2
                pts += [CGPoint(x: a.x + sx * run, y: a.y), CGPoint(x: b.x - sx * run, y: b.y)]
            } else {
                let stub = min(16, adx / 2)
                pts += [CGPoint(x: a.x + sx * stub, y: a.y), CGPoint(x: b.x, y: a.y + sy * (adx - stub))]
            }
        }
        pts.append(b)
        return simplify(pts)
    }

    /// Drops repeated points and points in the middle of a straight run.
    static func simplify(_ pts: [CGPoint]) -> [CGPoint] {
        var out: [CGPoint] = []
        for p in pts where out.last.map({ $0.distance(to: p) > 0.01 }) ?? true { out.append(p) }
        var i = 1
        while i < out.count - 1 {
            let a = out[i - 1], b = out[i], c = out[i + 1]
            let cross = (b.x - a.x) * (c.y - b.y) - (b.y - a.y) * (c.x - b.x)
            if abs(cross) < 0.01 { out.remove(at: i) } else { i += 1 }
        }
        return out
    }

    // MARK: Polylines (pulses)

    static func length(of pts: [CGPoint]) -> CGFloat {
        zip(pts, pts.dropFirst()).reduce(0) { $0 + $1.0.distance(to: $1.1) }
    }

    /// The part of a polyline between two distances from its start.
    static func segment(of pts: [CGPoint], from d0: CGFloat, to d1: CGFloat) -> [CGPoint] {
        guard pts.count > 1 else { return pts }
        let lo = max(0, min(d0, d1)), hi = max(lo, max(d0, d1))
        var out: [CGPoint] = []
        var walked: CGFloat = 0
        for (a, b) in zip(pts, pts.dropFirst()) {
            let l = a.distance(to: b)
            let s = walked, e = walked + l
            if e >= lo && s <= hi && l > 0 {
                let t0 = max(0, (lo - s) / l), t1 = min(1, (hi - s) / l)
                let p0 = a.lerp(to: b, t0), p1 = a.lerp(to: b, t1)
                if out.last.map({ $0.distance(to: p0) > 0.01 }) ?? true { out.append(p0) }
                out.append(p1)
            }
            walked = e
        }
        return out
    }
}

// MARK: Pulses

nonisolated struct BoardPulse: Equatable, Sendable {
    var trace: Int
    /// The message moves from the trace's `to` end back to its `from` end.
    var reversed: Bool
    var kind: FlowKind
}

nonisolated enum PulseRules {
    /// One pulse per trace that carries a recent message.
    static func pulses(for flows: [BoardFlow], in layout: BoardLayout) -> [BoardPulse] {
        var out: [BoardPulse] = []
        for f in flows {
            if let i = layout.traces.firstIndex(where: { $0.from == f.from && $0.to == f.to }) {
                if !out.contains(where: { $0.trace == i }) { out.append(BoardPulse(trace: i, reversed: false, kind: f.kind)) }
            } else if let i = layout.traces.firstIndex(where: { $0.from == f.to && $0.to == f.from }) {
                if !out.contains(where: { $0.trace == i }) { out.append(BoardPulse(trace: i, reversed: true, kind: f.kind)) }
            }
        }
        return out
    }

    /// Whether the pulse animation runs: only with pulses to show, not paused, window active, motion allowed.
    static func shouldAnimate(pulseCount: Int, paused: Bool, windowActive: Bool, reduceMotion: Bool) -> Bool {
        pulseCount > 0 && !paused && windowActive && !reduceMotion
    }

    /// Where the glowing segment sits at time t: progress 0...1 along the trace, looping every `period` s.
    static func progress(at t: TimeInterval, period: TimeInterval = 2.4, phase: Double = 0) -> Double {
        let p = (t / period + phase).truncatingRemainder(dividingBy: 1)
        return p < 0 ? p + 1 : p
    }
}

// MARK: Geometry helpers

extension CGRect {
    nonisolated init(center: CGPoint, size: CGSize) {
        self.init(x: center.x - size.width / 2, y: center.y - size.height / 2, width: size.width, height: size.height)
    }
}

extension CGPoint {
    nonisolated func distance(to p: CGPoint) -> CGFloat { hypot(p.x - x, p.y - y) }
    nonisolated func lerp(to p: CGPoint, _ t: CGFloat) -> CGPoint { CGPoint(x: x + (p.x - x) * t, y: y + (p.y - y) * t) }
}
