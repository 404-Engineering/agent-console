import SwiftUI
import AgentConsoleKit

/// The board, its layout and the pulses to show, built from the model's graph.
struct BoardSnapshot {
    var input: BoardInput
    var layout: BoardLayout
    var pulses: [BoardPulse]
}

extension AppModel {
    /// Nil until a graph has arrived.
    var board: BoardSnapshot? {
        guard let graph else { return nil }
        let input = BoardBuilder.make(graph: graph, rows: rows, jobs: jobs, now: now(), includeFinished: showFinished,
                                      flowEvents: flowLog.events, flowServers: flowServers)
        let layout = RadialBoardLayout.layout(input)
        return BoardSnapshot(input: input, layout: layout, pulses: PulseRules.pulses(for: input.flows, in: layout))
    }

    /// "Open session": select the session and go to the Session screen.
    func openSession(rowID: String) {
        selectedSessionID = rowID
        screen = .session
    }
}

/// Map: the radial circuit board with the legend, the selected chip and the controls (mockup R3PcbMap).
struct MapView: View {
    @Environment(AppModel.self) private var model
    @State private var zoom: CGFloat = 1

    var body: some View {
        let snap = model.board
        HStack(alignment: .top, spacing: 20) {
            VStack(spacing: 12) {
                Group {
                    if let snap {
                        BoardView(layout: snap.layout, selectedID: model.selectedChipID, pulses: snap.pulses,
                                  pulsesPaused: model.pulsesPaused, zoom: zoom, scrollable: true) { id in
                            model.selectedChipID = id
                        }
                    } else {
                        NoGraphNote()
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                MapControls(zoom: $zoom)
            }
            VStack(spacing: 16) {
                MapLegend()
                SelectedChipPanel(chip: snap.flatMap { s in model.selectedChipID.flatMap { s.layout.chip($0) } })
                Spacer(minLength: 0)
            }
            .frame(width: 340)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Theme.base)
        .onChange(of: model.showFinished) { Task { await model.pollGraph() } }
    }
}

struct NoGraphNote: View {
    var body: some View {
        GlassPanel {
            VStack(spacing: 10) {
                Image(systemName: "cpu").font(.system(size: 40)).foregroundStyle(Theme.purple)
                Text("No graph yet").font(.title3.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Text("The board appears when a bridge answers /v1/graph.")
                    .font(.callout).foregroundStyle(Theme.textSecondary)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }
}

// MARK: Controls

private struct MapControls: View {
    @Environment(AppModel.self) private var model
    @Binding var zoom: CGFloat

    var body: some View {
        @Bindable var model = model
        HStack(spacing: 16) {
            HStack(spacing: 4) {
                Button { zoom = max(0.5, zoom - 0.25) } label: { Image(systemName: "minus") }
                    .accessibilityLabel("Zoom out")
                Text("\(Int((zoom * 100).rounded()))%")
                    .font(BoardPalette.mono(12)).foregroundStyle(Theme.textPrimary)
                    .frame(width: 52)
                Button { zoom = min(3, zoom + 0.25) } label: { Image(systemName: "plus") }
                    .accessibilityLabel("Zoom in")
                Button("Fit") { zoom = 1 }.disabled(zoom == 1)
            }
            .buttonStyle(.bordered)
            Toggle("Show finished (24 h)", isOn: $model.showFinished)
                .toggleStyle(.checkbox)
            Toggle("Pause pulses", isOn: $model.pulsesPaused)
                .toggleStyle(.checkbox)
            Spacer(minLength: 8)
            Text("Rendering: 2D board in SwiftUI Canvas; pulses run only while messages flow and pause in the background.")
                .font(.caption).foregroundStyle(Theme.textSecondary)
                .multilineTextAlignment(.trailing)
                .frame(maxWidth: 420, alignment: .trailing)
        }
        .foregroundStyle(Theme.textPrimary)
        .padding(.horizontal, 16).padding(.vertical, 10)
        .background(RoundedRectangle(cornerRadius: 16, style: .continuous).fill(Theme.deepPurple.opacity(0.45)))
        .overlay(RoundedRectangle(cornerRadius: 16, style: .continuous).strokeBorder(Theme.lavender.opacity(0.18)))
    }
}

// MARK: Legend

private struct MapLegend: View {
    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 6) {
                Text("LEGEND").font(.caption.weight(.semibold)).tracking(1).foregroundStyle(Theme.textSecondary)
                ForEach([BoardStatus.needsYou, .stalled, .working, .idle, .done, .failed, .missed], id: \.self) { st in
                    HStack(spacing: 8) {
                        LED(Indicator(role: st.role, blinking: st.blinking), size: 8)
                        Image(systemName: st.icon).font(.caption).foregroundStyle(BoardPalette.text(for: st))
                        Text(Self.ledText(st)).font(.callout).foregroundStyle(Theme.textPrimary)
                    }
                    .accessibilityElement(children: .combine)
                }
                Divider().overlay(Theme.lavender.opacity(0.15)).padding(.vertical, 2)
                row(TraceSample(dashed: false), "Routed trace = known link (started / reports to)")
                row(TraceSample(dashed: true), "Ratsnest (dashed) = guessed link")
                row(TraceSample(dashed: false, pulse: .prompt), "Pulse, lavender = prompt sent")
                row(TraceSample(dashed: false, pulse: .report), "Pulse, warm white = report back")
                row(CrystalSample(), "Crystal = scheduled job; no trace = starts no session")
                row(HStack(spacing: 3) { ServerTag(text: "MAC"); ServerTag(text: "LINUX") }, "Server tag: which machine runs the chip")
                row(PourSample(), "Faint copper pour around Coordinator = the Linux server")
                row(Text("+3 done").font(BoardPalette.mono(11)).foregroundStyle(Theme.textPrimary)
                        .padding(.horizontal, 4)
                        .background(RoundedRectangle(cornerRadius: 3).fill(BoardPalette.chipBody))
                        .overlay(RoundedRectangle(cornerRadius: 3).strokeBorder(Theme.textPrimary.opacity(0.3))),
                    "Finished engineers fold into a count; live ones stay full size")
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    static func ledText(_ s: BoardStatus) -> String {
        switch s {
        case .needsYou: "Amber, blinking = needs you"
        case .stalled: "Amber, steady = stalled, no output (not needs you)"
        case .working: "Green = working"
        case .idle: "Unlit = idle"
        case .done: "White = done or fired"
        case .failed: "Red = failed or duplicate"
        case .missed: "Red on a crystal = missed job"
        default: s.text
        }
    }

    private func row<V: View>(_ sample: V, _ text: String) -> some View {
        HStack(spacing: 8) {
            sample.frame(width: 64, alignment: .leading)
            Text(text).font(.caption).foregroundStyle(Theme.textPrimary).fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(text)
    }
}

private struct TraceSample: View {
    var dashed: Bool
    var pulse: FlowKind?

    var body: some View {
        Canvas { ctx, size in
            ctx.fill(Path(roundedRect: CGRect(origin: .zero, size: size), cornerRadius: 3), with: .color(BoardPalette.mask))
            var p = Path()
            p.move(to: CGPoint(x: 4, y: size.height / 2))
            p.addLine(to: CGPoint(x: size.width - 4, y: size.height / 2))
            let dash: [CGFloat] = dashed ? [5, 4] : []
            ctx.stroke(p, with: .color(Theme.lavender.opacity(0.25)), style: StrokeStyle(lineWidth: 2, dash: dash))
            ctx.stroke(p.offsetBy(dx: 0, dy: -0.6), with: .color(Theme.textPrimary.opacity(0.12)), style: StrokeStyle(lineWidth: 1, dash: dash))
            if let pulse {
                var g = Path()
                g.move(to: CGPoint(x: size.width * 0.3, y: size.height / 2))
                g.addLine(to: CGPoint(x: size.width * 0.7, y: size.height / 2))
                let glow = pulse == .prompt ? BoardPalette.promptGlow : BoardPalette.reportGlow
                let core = pulse == .prompt ? BoardPalette.promptCore : BoardPalette.reportCore
                ctx.drawLayer { l in
                    l.addFilter(.blur(radius: 3))
                    l.stroke(g, with: .color(glow.opacity(0.5)), lineWidth: 8)
                }
                ctx.drawLayer { l in
                    l.addFilter(.blur(radius: 0.8))
                    l.stroke(g, with: .color(core), lineWidth: 2)
                }
            }
        }
        .frame(width: 48, height: 14)
    }
}

private struct CrystalSample: View {
    var body: some View {
        Capsule()
            .fill(LinearGradient(colors: [BoardPalette.crystalTop, BoardPalette.crystalBottom], startPoint: .top, endPoint: .bottom))
            .overlay(Capsule().strokeBorder(Theme.textPrimary.opacity(0.5)))
            .frame(width: 32, height: 12)
    }
}

private struct PourSample: View {
    var body: some View {
        RoundedRectangle(cornerRadius: 3)
            .fill(Theme.lavender.opacity(0.08))
            .overlay(RoundedRectangle(cornerRadius: 3).strokeBorder(Theme.textPrimary.opacity(0.45), style: StrokeStyle(lineWidth: 1, dash: [3, 2])))
            .frame(width: 34, height: 16)
    }
}

// MARK: Selected chip

private struct SelectedChipPanel: View {
    @Environment(AppModel.self) private var model
    var chip: BoardChip?

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                Text("SELECTED CHIP").font(.caption.weight(.semibold)).tracking(1).foregroundStyle(Theme.textSecondary)
                if let chip {
                    content(chip.item)
                } else {
                    Text("Click a chip on the board to see where it came from.")
                        .font(.callout).foregroundStyle(Theme.textSecondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    @ViewBuilder
    private func content(_ item: BoardItem) -> some View {
        let d = item.detail
        HStack(spacing: 8) {
            Text([item.title, item.subtitle].compactMap { $0 }.joined(separator: " · "))
                .font(BoardPalette.mono(15)).foregroundStyle(Theme.textPrimary).lineLimit(2)
            Spacer(minLength: 4)
            HStack(spacing: 5) {
                LED(Indicator(role: item.status.role, blinking: item.status.blinking, dimmed: item.dimmed), size: 8)
                Image(systemName: item.status.icon).font(.caption)
                Text(item.statusText).font(.caption.weight(.medium))
            }
            .foregroundStyle(BoardPalette.text(for: item.status))
            .accessibilityElement(children: .combine)
        }
        VStack(spacing: 0) {
            fact("Parent", d.parent)
            fact("Started by", d.startedBy)
            fact("Server", d.server)
            fact("State", d.state)
            fact("Time in state", d.timeInState)
            fact("Brief file", d.briefFile, mono: true)
            if !d.members.isEmpty {
                fact(item.kind == .idleGroup ? "Departments" : "Folded", d.members.joined(separator: ", "))
            }
        }
        if let rowID = d.sessionRowID {
            Button { model.openSession(rowID: rowID) } label: {
                Text("Open session").font(.callout.weight(.semibold)).frame(maxWidth: .infinity, minHeight: 28)
            }
            .buttonStyle(.borderedProminent)
            .tint(Theme.lime)
            .foregroundStyle(Theme.base)
        } else {
            Button {} label: { Text("Open session").frame(maxWidth: .infinity, minHeight: 28) }
                .buttonStyle(.bordered)
                .disabled(true)
            Text(item.kind == .engineer || item.kind == .doneFold
                 ? "Engineers run as claude -p, with no herdr pane to open."
                 : "This chip has no herdr pane to open.")
                .font(.caption).foregroundStyle(Theme.textTertiary)
        }
    }

    private func fact(_ key: String, _ value: String, mono: Bool = false) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 10) {
            Text(key).font(.caption).foregroundStyle(Theme.textSecondary).frame(width: 84, alignment: .leading)
            Text(value).font(mono ? BoardPalette.mono(11, .regular) : .caption)
                .foregroundStyle(Theme.textPrimary)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
            Spacer(minLength: 0)
        }
        .padding(.vertical, 4)
        .overlay(alignment: .top) { Rectangle().fill(Theme.lavender.opacity(0.12)).frame(height: 1) }
        .accessibilityElement(children: .combine)
    }
}

#Preview("Map") {
    let model = AppModel.preview()
    model.selectedChipID = "session:mac:term_mac4"
    return MapView().environment(model).frame(width: 1440, height: 900)
}

#Preview("Map · no graph") {
    MapView().environment(AppModel()).frame(width: 1100, height: 700)
}
