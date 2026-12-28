import SwiftUI
import AgentConsoleKit

/// Overview: big numbers, attention by cause and usage gauges on the left; the radial board (MB2d) on the right.
struct OverviewView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        HStack(alignment: .top, spacing: 20) {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if model.paused { PausedBanner(usage: model.usage) }
                    if model.allNotConfigured { NotConfiguredNote() }
                    BigNumbers()
                    AttentionList()
                    UsageGauges()
                }
                .padding(.vertical, 2)
            }
            .frame(width: 440)
            .frame(maxHeight: .infinity)   // fill the column's height so the scroll view clips and scrolls
            .scrollIndicators(.automatic)

            VStack(spacing: 16) {
                OverviewBoard()
                if let row = model.pendingPrompt { ApprovalCard(row: row) }
                ControlStatusLine(flow: model.control).frame(maxWidth: .infinity, alignment: .leading)
            }
            .frame(maxWidth: .infinity)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
        .controlSheet(model)
    }
}

// MARK: Pieces

private struct PausedBanner: View {
    var usage: Usage?

    var body: some View {
        HStack(spacing: 10) {
            LED(color: .red)
            Image(systemName: "pause.circle.fill")
            VStack(alignment: .leading, spacing: 2) {
                Text("Paused").font(.headline)
                Text(usage?.pause?.reason ?? "A usage floor was reached.")
                    .font(.caption).foregroundStyle(Theme.textSecondary)
            }
            Spacer()
        }
        .foregroundStyle(Theme.textPrimary)
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.ledRed.opacity(0.18)))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Theme.ledRed.opacity(0.5)))
        .accessibilityElement(children: .combine)
    }
}

private struct NotConfiguredNote: View {
    var body: some View {
        StatusPill(text: "No server configured: showing nothing until servers.json has real URLs",
                   icon: "gearshape", led: .unlit)
    }
}

private struct BigNumbers: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let jobs = model.jobCountsToday
        Grid(horizontalSpacing: 10, verticalSpacing: 10) {
            GridRow {
                Tile(value: model.sessionCount, label: "Sessions", icon: "rectangle.stack", led: .unlit)
                Tile(value: model.workingCount, label: "Working", icon: "gearshape.2", led: .green)
                Tile(value: model.needYouCount, label: "Need you", icon: "hand.raised.fill", led: .amber)
                Tile(value: model.failedCount, label: "Failed", icon: "xmark.octagon", led: .red)
            }
            GridRow {
                Tile(value: jobs.total, label: "Jobs today", icon: "calendar", led: .unlit)
                Tile(value: jobs.fired, label: "Fired", icon: "checkmark.circle", led: .white)
                Tile(value: jobs.missed, label: "Missed", icon: "clock.badge.exclamationmark", led: .red)
                Color.clear.frame(height: 0)
            }
        }
    }
}

private struct Tile: View {
    var value: Int
    var label: String
    var icon: String
    var led: LEDColor

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("\(value)")
                .font(.system(size: 30, weight: .semibold, design: .rounded))
                .foregroundStyle(Theme.textPrimary)
                .monospacedDigit()
            // One line always: the label never wraps ("Ses-sions"); it shrinks a little before it would.
            HStack(spacing: 4) {
                LED(color: value == 0 && led != .unlit ? .unlit : led, size: 6)
                Image(systemName: icon).font(.caption2).foregroundStyle(Theme.textSecondary)
                Text(label).font(.caption).foregroundStyle(Theme.textSecondary)
                    .lineLimit(1).minimumScaleFactor(0.75).fixedSize(horizontal: false, vertical: true)
                    .layoutPriority(1)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 8)
        .padding(.vertical, 10)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.deepPurple.opacity(0.45)))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label) \(value)")
    }
}

private struct AttentionList: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let items = model.attention
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                Text("Attention · by cause").font(.headline).foregroundStyle(Theme.textPrimary)
                if items.isEmpty {
                    Text("Nothing needs attention.").font(.callout).foregroundStyle(Theme.textSecondary)
                }
                ForEach(AttentionCause.allCases, id: \.self) { cause in
                    let group = items.filter { $0.cause == cause }
                    if !group.isEmpty {
                        VStack(alignment: .leading, spacing: 6) {
                            Label(cause.title, systemImage: cause.icon)
                                .font(.caption.weight(.semibold))
                                .foregroundStyle(Theme.lavender)
                            ForEach(group) { AttentionRow(item: $0) }
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct AttentionRow: View {
    var item: AttentionItem

    var body: some View {
        HStack(spacing: 8) {
            LED(item.indicator)
            Image(systemName: item.cause.icon).font(.caption).foregroundStyle(Theme.textSecondary)
            VStack(alignment: .leading, spacing: 1) {
                Text(item.title).font(.callout).foregroundStyle(Theme.textPrimary).lineLimit(1)
                if !item.detail.isEmpty {
                    Text(item.detail).font(.caption).foregroundStyle(Theme.textSecondary).lineLimit(1)
                }
            }
            Spacer(minLength: 4)
            Text(item.statusText).font(.caption.weight(.medium)).foregroundStyle(Theme.textSecondary)
        }
        .opacity(item.indicator.dimmed ? 0.5 : 1)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(item.title), \(item.detail), \(item.statusText)\(item.indicator.dimmed ? ", stale" : "")")
    }
}

private struct UsageGauges: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 12) {
                Text("Usage vs floors").font(.headline).foregroundStyle(Theme.textPrimary)
                if let u = model.usage, case .noSource = u.state {
                    Text("No usage source.").font(.callout).foregroundStyle(Theme.textSecondary)
                } else if let u = model.usage {
                    HStack(alignment: .top, spacing: 8) {
                        RoundGauge(title: "Weekly", pct: u.weeklyPct, floor: u.floors.weeklyPct,
                                   dimmed: model.usageDimmed, style: .compact)
                        RoundGauge(title: "5-hour", pct: u.fiveHourPct, floor: u.floors.fiveHourPct,
                                   dimmed: model.usageDimmed, style: .compact)
                    }
                    .frame(maxWidth: .infinity)
                    if model.usageDimmed {
                        Label("Stale reading", systemImage: "clock.badge.questionmark")
                            .font(.caption).foregroundStyle(Theme.textTertiary)
                    }
                } else {
                    Text("No reading yet.").font(.callout).foregroundStyle(Theme.textSecondary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// The radial board, scaled to fit. Clicking a chip opens it on the Map.
private struct OverviewBoard: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        if let snap = model.board {
            BoardView(layout: snap.layout, selectedID: nil, pulses: snap.pulses, pulsesPaused: model.pulsesPaused) { id in
                model.selectedChipID = id
                model.screen = .map
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .overlay(alignment: .bottomTrailing) {
                Button("Open full map") { model.screen = .map }
                    .buttonStyle(.bordered)
                    .padding(10)
            }
        } else {
            NoGraphNote().frame(maxHeight: .infinity)
        }
    }
}

private struct ApprovalCard: View {
    var row: SessionRow

    var body: some View {
        let card = row.session.promptCard
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    LED(row.indicator)
                    Text("\(row.displayName) · \(card?.title ?? "Needs approval")")
                        .font(.headline).foregroundStyle(Theme.textPrimary)
                    Spacer()
                    Text("\(row.key.server)").font(.caption).foregroundStyle(Theme.textSecondary)
                }
                Text(card.map(SessionText.promptBody) ?? "")
                    .font(.system(.callout, design: .monospaced))
                    .foregroundStyle(Theme.textPrimary)
                    .lineLimit(6)
                    .padding(8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Theme.base.opacity(0.6)))
                if let card {
                    PromptActions(row: row, card: card)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .opacity(row.isStale ? 0.55 : 1)
    }
}

#Preview("Overview") {
    OverviewView().environment(AppModel.preview()).frame(width: 1100, height: 700)
}

#Preview("Overview · paused") {
    OverviewView().environment(AppModel.preview(paused: true)).frame(width: 1100, height: 700)
}

#Preview("Overview · not configured") {
    OverviewView().environment(AppModel()).frame(width: 1100, height: 700)
}
