import SwiftUI
import AgentConsoleKit

/// Round 3 board colours (mockup R3PcbMap and the round 2 solder-mask rules).
enum BoardPalette {
    static let mask = Color(hex: 0x0E0C13)
    static let gold = Color(hex: 0xC9A15B)
    static let drill = Color(hex: 0x07060A)
    static let chipBody = Color(hex: 0x0D0C12)
    static let silk = Color(hex: 0xEEEAF6).opacity(0.85)
    static let traceBody = Color(hex: 0xB2A1E1).opacity(0.09)
    static let promptGlow = Color(hex: 0xB2A1E1)
    static let promptCore = Color(hex: 0xE4DCFA)
    static let reportGlow = Color(hex: 0xFFE9C8)
    static let reportCore = Color(hex: 0xFFF6E6)
    static let crystalTop = Color(hex: 0x3B3656)
    static let crystalBottom = Color(hex: 0x241F38)

    static func text(for status: BoardStatus) -> Color {
        switch status.role {
        case .amber: Theme.ledAmber
        case .red: Theme.ledRed
        case .green: Theme.ledGreen
        case .white: Theme.textPrimary
        case .unlit: Theme.textSecondary
        }
    }

    static func mono(_ size: CGFloat, _ weight: Font.Weight = .medium) -> Font {
        .system(size: size, weight: weight, design: .monospaced)
    }
}

/// The radial circuit board, fitted to its frame (times `zoom`). Chips are buttons that select.
struct BoardView: View {
    var layout: BoardLayout
    var selectedID: String?
    var pulses: [BoardPulse]
    var pulsesPaused = false
    var zoom: CGFloat = 1
    var scrollable = false
    var onSelect: (String) -> Void = { _ in }

    var body: some View {
        GeometryReader { geo in
            let s = layout.fitScale(in: geo.size) * zoom
            let surface = BoardSurface(layout: layout, selectedID: selectedID, pulses: pulses,
                                       pulsesPaused: pulsesPaused, onSelect: onSelect)
                .frame(width: layout.size.width, height: layout.size.height)
                .scaleEffect(s, anchor: .topLeading)
                .frame(width: layout.size.width * s, height: layout.size.height * s, alignment: .topLeading)
            if scrollable && zoom > 1 {
                ScrollView([.horizontal, .vertical]) { surface }
            } else {
                surface.frame(width: geo.size.width, height: geo.size.height)
            }
        }
    }
}

/// The board at its own size: the mask and traces (Canvas), the pulses, then the chips on top.
private struct BoardSurface: View {
    var layout: BoardLayout
    var selectedID: String?
    var pulses: [BoardPulse]
    var pulsesPaused: Bool
    var onSelect: (String) -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.appearsActive) private var appearsActive

    var body: some View {
        let animate = PulseRules.shouldAnimate(pulseCount: pulses.count, paused: pulsesPaused,
                                               windowActive: appearsActive && scenePhase == .active,
                                               reduceMotion: reduceMotion)
        ZStack(alignment: .topLeading) {
            BoardBackdrop(layout: layout)
            if !pulses.isEmpty {
                PulseLayer(layout: layout, pulses: pulses, animate: animate)
            }
            ForEach(layout.chips) { chip in
                Button { onSelect(chip.id) } label: {
                    BoardChipView(chip: chip, selected: chip.id == selectedID)
                }
                .buttonStyle(.plain)
                .frame(width: chip.labelRect.width, height: chip.labelRect.height)
                .position(x: chip.labelRect.midX, y: chip.labelRect.midY)
                .accessibilityLabel(Self.accessibilityText(chip.item))
                .accessibilityAddTraits(chip.id == selectedID ? .isSelected : [])
            }
        }
    }

    static func accessibilityText(_ i: BoardItem) -> String {
        var parts = [i.title, i.statusText]
        if let s = i.subtitle { parts.insert(s, at: 1) }
        if let t = i.serverTag { parts.append("on \(t.capitalized)") }
        if i.dimmed { parts.append("stale") }
        return parts.joined(separator: ", ")
    }
}

/// Matte black solder mask, faint raised traces, gold only at pads, vias and pins.
private struct BoardBackdrop: View {
    var layout: BoardLayout

    var body: some View {
        Canvas { ctx, _ in
            let board = CGRect(origin: .zero, size: layout.size)
            let maskPath = Path(roundedRect: board, cornerRadius: 14)
            ctx.fill(maskPath, with: .color(BoardPalette.mask))
            ctx.stroke(maskPath, with: .color(Theme.textPrimary.opacity(0.14)), lineWidth: 1)

            // Faint Linux copper pour under Coordinator: hatch, then a dashed silkscreen edge.
            let pour = Path(roundedRect: layout.pour, cornerRadius: 12)
            ctx.fill(pour, with: .color(Theme.lavender.opacity(0.035)))
            ctx.drawLayer { l in
                l.clip(to: pour)
                var hatch = Path()
                let r = layout.pour
                var x = r.minX - r.height
                while x < r.maxX {
                    hatch.move(to: CGPoint(x: x, y: r.maxY))
                    hatch.addLine(to: CGPoint(x: x + r.height, y: r.minY))
                    x += 10
                }
                l.stroke(hatch, with: .color(Theme.lavender.opacity(0.06)), lineWidth: 2)
            }
            ctx.stroke(pour, with: .color(Theme.textPrimary.opacity(0.22)), style: StrokeStyle(lineWidth: 1.2, dash: [6, 4]))
            ctx.draw(Text("LINUX · COPPER POUR").font(BoardPalette.mono(11)).foregroundStyle(BoardPalette.silk.opacity(0.7)),
                     at: CGPoint(x: layout.pour.midX, y: layout.pour.maxY - 9), anchor: .center)

            // Mounting holes.
            for h in layout.holes { drawVia(&ctx, h, outer: 3.4, inner: 1.6) }

            // Traces under the mask: a faint body, a shadow below and a highlight above.
            for t in layout.traces {
                var p = Path()
                p.addLines(t.points)
                let dash: [CGFloat] = t.dashed ? [5, 4] : []
                ctx.stroke(p, with: .color(BoardPalette.traceBody),
                           style: StrokeStyle(lineWidth: 2.2, lineCap: .butt, lineJoin: .round, dash: dash))
                ctx.stroke(p.offsetBy(dx: 0, dy: 0.6), with: .color(.black.opacity(0.5)),
                           style: StrokeStyle(lineWidth: 1, lineJoin: .round, dash: dash))
                ctx.stroke(p.offsetBy(dx: 0, dy: -0.6), with: .color(Theme.textPrimary.opacity(0.07)),
                           style: StrokeStyle(lineWidth: 1, lineJoin: .round, dash: dash))
                for end in [t.points.first, t.points.last].compactMap({ $0 }) {
                    let pad = Path(ellipseIn: CGRect(center: end, size: CGSize(width: 4.8, height: 4.8)))
                    ctx.fill(pad, with: .color(BoardPalette.gold))
                }
            }
            for v in layout.vias { drawVia(&ctx, v, outer: 4, inner: 2.1) }

            // Chip pins: exposed gold stubs on the 8 pt pitch.
            for chip in layout.chips where chip.item.kind != .job {
                for side in chip.pins {
                    for tip in RadialBoardLayout.pins(on: chip.rect, side: side) {
                        let r: CGRect
                        switch side {
                        case .top: r = CGRect(x: tip.x - 1.5, y: chip.rect.minY - 6, width: 3, height: 5)
                        case .bottom: r = CGRect(x: tip.x - 1.5, y: chip.rect.maxY + 1, width: 3, height: 5)
                        case .left: r = CGRect(x: chip.rect.minX - 6, y: tip.y - 1.5, width: 5, height: 3)
                        case .right: r = CGRect(x: chip.rect.maxX + 1, y: tip.y - 1.5, width: 5, height: 3)
                        }
                        ctx.fill(Path(r), with: .color(BoardPalette.gold.opacity(0.9)))
                    }
                }
            }
        }
        .frame(width: layout.size.width, height: layout.size.height)
        .accessibilityHidden(true)
    }

    private func drawVia(_ ctx: inout GraphicsContext, _ p: CGPoint, outer: CGFloat, inner: CGFloat) {
        ctx.fill(Path(ellipseIn: CGRect(center: p, size: CGSize(width: outer * 2, height: outer * 2))), with: .color(BoardPalette.gold))
        ctx.fill(Path(ellipseIn: CGRect(center: p, size: CGSize(width: inner * 2, height: inner * 2))), with: .color(BoardPalette.drill))
    }
}

/// Soft light glowing through the mask where a message moves. The TimelineView runs only while
/// `animate` is true; otherwise each glow holds still in the middle of its trace.
private struct PulseLayer: View {
    var layout: BoardLayout
    var pulses: [BoardPulse]
    var animate: Bool
    static let segmentLength: CGFloat = 70

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: !animate)) { tl in
            Canvas { ctx, _ in
                let t = tl.date.timeIntervalSinceReferenceDate
                for (k, pulse) in pulses.enumerated() where layout.traces.indices.contains(pulse.trace) {
                    var pts = layout.traces[pulse.trace].points
                    if pulse.reversed { pts.reverse() }
                    let len = RadialBoardLayout.length(of: pts)
                    let seg = min(Self.segmentLength, max(len * 0.6, 12))
                    let prog = animate ? PulseRules.progress(at: t, phase: Double(k) * 0.37) : 0.5
                    let head = CGFloat(prog) * (len + seg)
                    let part = RadialBoardLayout.segment(of: pts, from: head - seg, to: head)
                    guard part.count > 1 else { continue }
                    var path = Path()
                    path.addLines(part)
                    let glow = pulse.kind == .prompt ? BoardPalette.promptGlow : BoardPalette.reportGlow
                    let core = pulse.kind == .prompt ? BoardPalette.promptCore : BoardPalette.reportCore
                    ctx.drawLayer { l in
                        l.addFilter(.blur(radius: 5))
                        l.stroke(path, with: .color(glow.opacity(0.42)), style: StrokeStyle(lineWidth: 12, lineCap: .round, lineJoin: .round))
                    }
                    ctx.drawLayer { l in
                        l.addFilter(.blur(radius: 1.2))
                        l.stroke(path, with: .color(core.opacity(0.9)), style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round))
                    }
                }
            }
        }
        .frame(width: layout.size.width, height: layout.size.height)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

/// One chip: a matte package with a pin-1 dot, crisp silkscreen text and an LED + icon + text row.
struct BoardChipView: View {
    var chip: BoardChip
    var selected: Bool

    var body: some View {
        if chip.item.kind == .job { crystal } else { package }
    }

    private var item: BoardItem { chip.item }
    private var indicator: Indicator {
        Indicator(role: item.status.role, blinking: item.status.blinking, dimmed: item.dimmed)
    }

    private var rim: Color {
        switch item.status {
        case .needsYou: Theme.ledAmber.opacity(0.85)
        case .failed, .duplicate, .missed: Theme.ledRed.opacity(0.8)
        default: Theme.textPrimary.opacity(0.30)
        }
    }

    private var ledRow: some View {
        HStack(spacing: 4) {
            LED(indicator, size: 7)
            Image(systemName: item.status.icon).font(.system(size: 9, weight: .semibold))
            Text(item.statusText).font(BoardPalette.mono(11)).lineLimit(1).truncationMode(.tail)
        }
        .foregroundStyle(BoardPalette.text(for: item.status))
    }

    private var package: some View {
        let isCoordinator = item.kind == .coordinator
        let tagInTitle = item.kind != .department && item.kind != .idleGroup
        return VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 4) {
                Text(item.title)
                    .font(isCoordinator ? BoardPalette.mono(18, .semibold) : BoardPalette.mono(11))
                    .foregroundStyle(Theme.textPrimary)
                    .lineLimit(1).truncationMode(.tail)
                Spacer(minLength: 2)
                if tagInTitle, let t = item.serverTag { ServerTag(text: t) }
            }
            if let s = item.subtitle {
                Text(s).font(BoardPalette.mono(11, .regular)).foregroundStyle(Theme.textSecondary)
                    .lineLimit(1).truncationMode(.tail)
            }
            if isCoordinator { Spacer(minLength: 0) }
            HStack(spacing: 4) {
                ledRow
                Spacer(minLength: 2)
                if !tagInTitle, let t = item.serverTag { ServerTag(text: t) }
            }
            if isCoordinator { Spacer(minLength: 0) }
        }
        .padding(.leading, 10).padding(.trailing, 6).padding(.vertical, isCoordinator ? 12 : 5)
        .frame(width: chip.rect.width, height: chip.rect.height, alignment: .topLeading)
        .background(RoundedRectangle(cornerRadius: 3).fill(BoardPalette.chipBody))
        .overlay(RoundedRectangle(cornerRadius: 3).strokeBorder(rim, lineWidth: 1))
        .overlay(alignment: .topLeading) {
            Circle().fill(Theme.lavender.opacity(0.7)).frame(width: 4, height: 4).offset(x: 3, y: 3)
        }
        .shadow(color: item.status == .needsYou && !item.dimmed ? Theme.ledAmber.opacity(0.35) : .clear, radius: 7)
        .overlay {
            if selected {
                RoundedRectangle(cornerRadius: 5).strokeBorder(Theme.lavender, lineWidth: 2).padding(-3)
                    .shadow(color: Theme.lavender.opacity(0.55), radius: 9)
            }
        }
        .opacity(item.dimmed ? 0.55 : 1)
        .contentShape(Rectangle())
    }

    private var crystal: some View {
        VStack(spacing: 3) {
            Capsule()
                .fill(LinearGradient(colors: [BoardPalette.crystalTop, BoardPalette.crystalBottom], startPoint: .top, endPoint: .bottom))
                .overlay(Capsule().strokeBorder(Theme.lavender, lineWidth: 1))
                .overlay(Capsule().inset(by: 1.5).strokeBorder(Color(hex: 0x15131D), lineWidth: 1.5))
                .frame(width: RadialBoardLayout.Metrics.crystal.width, height: RadialBoardLayout.Metrics.crystal.height)
                .overlay {
                    if selected {
                        Capsule().strokeBorder(Theme.lavender, lineWidth: 2).padding(-3)
                            .shadow(color: Theme.lavender.opacity(0.55), radius: 8)
                    }
                }
            Text(item.title).font(BoardPalette.mono(11)).foregroundStyle(Theme.textPrimary)
                .lineLimit(1).truncationMode(.middle)
            ledRow
        }
        .frame(width: chip.labelRect.width, height: chip.labelRect.height, alignment: .top)
        .opacity(item.dimmed ? 0.55 : 1)
        .contentShape(Rectangle())
    }
}

/// The MAC / LINUX silkscreen tag.
struct ServerTag: View {
    var text: String
    var body: some View {
        Text(text)
            .font(BoardPalette.mono(11))
            .tracking(0.6)
            .foregroundStyle(BoardPalette.silk)
            .padding(.horizontal, 3)
            .overlay(RoundedRectangle(cornerRadius: 3).strokeBorder(Theme.textPrimary.opacity(0.35), lineWidth: 1))
            .fixedSize()
    }
}

#Preview("Board · preview data") {
    let model = AppModel.preview()
    let snap = model.board!
    return BoardView(layout: snap.layout, selectedID: "session:mac:term_mac4", pulses: snap.pulses)
        .frame(width: 1000, height: 820)
        .background(Theme.base)
}
