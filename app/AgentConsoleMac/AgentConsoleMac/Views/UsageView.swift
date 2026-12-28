import SwiftUI
import AgentConsoleKit

/// Usage vs floors: round gauges, points to the floor, reset time, source and age, pause flag, floor events.
struct UsageView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let now = model.now()
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("Usage vs floors").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                if let usage = model.usage {
                    if model.paused { PausedNote(usage: usage) }
                    if UsageLogic.hasReading(usage) {
                        Reading(usage: usage, now: now)
                    } else {
                        NoReading(usage: usage)
                    }
                    UsageGraph(history: model.usageHistory, usage: usage, now: now)
                    HStack(alignment: .top, spacing: 16) {
                        PauseFlag(usage: usage, now: now)
                        FloorEvents(usage: usage, history: model.usageHistory, now: now)
                    }
                } else {
                    NoReading(usage: nil)
                }
            }
            .padding(24)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Theme.base)
    }
}

private struct PausedNote: View {
    var usage: Usage
    var body: some View {
        HStack(spacing: 10) {
            LED(color: .red)
            Image(systemName: "pause.circle.fill")
            Text("Paused: \(usage.pause?.reason ?? "a usage floor was reached")").font(.callout.weight(.medium))
            Spacer()
        }
        .foregroundStyle(Theme.textPrimary)
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.ledRed.opacity(0.18)))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Theme.ledRed.opacity(0.5)))
        .accessibilityElement(children: .combine)
    }
}

private struct Reading: View {
    var usage: Usage
    var now: Date

    var body: some View {
        let grey = UsageLogic.isGrey(usage, now: now)
        let age = UsageLogic.age(usage, now: now)
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 10) {
                IndicatorChip(text: grey ? "Old reading" : "Current reading",
                              icon: grey ? "clock.badge.questionmark" : "checkmark.circle",
                              indicator: grey ? Indicator(role: .unlit, dimmed: true) : Indicator(role: .green))
                Text("Source: \(usage.source ?? "unknown"), \(UsageLogic.ageText(age))")
                    .font(.callout).foregroundStyle(Theme.textSecondary)
                if grey {
                    Text("Greyed after 15 min. It never decides a pause.").font(.caption).foregroundStyle(Theme.textTertiary)
                }
            }
            HStack(alignment: .top, spacing: 16) {
                GaugeCard(title: "Weekly", pct: usage.weeklyPct, floor: usage.floors.weeklyPct,
                          resets: usage.weeklyResetsAt, usage: usage, grey: grey, now: now)
                GaugeCard(title: "5-hour", pct: usage.fiveHourPct, floor: usage.floors.fiveHourPct,
                          resets: usage.fiveHourResetsAt, usage: usage, grey: grey, now: now)
            }
        }
    }
}

private struct GaugeCard: View {
    var title: String
    var pct: Double?
    var floor: Double
    var resets: JSONValue?
    var usage: Usage
    var grey: Bool
    var now: Date

    var body: some View {
        let points = GaugeMath.pointsToFloor(pct, floor: floor)
        GlassPanel {
            VStack(spacing: 12) {
                RoundGauge(title: title, pct: pct, floor: floor, dimmed: grey)
                Divider().overlay(Theme.lavender.opacity(0.15))
                HStack(alignment: .top, spacing: 20) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("POINTS TO FLOOR").font(.caption2).tracking(1).foregroundStyle(Theme.textSecondary)
                        Text(points.map { "\($0) pts" } ?? "n/a")
                            .font(.system(size: 24, weight: .light, design: .rounded)).foregroundStyle(Theme.textPrimary)
                        Text("to the \(Int(floor))% floor").font(.caption).foregroundStyle(Theme.textSecondary)
                    }
                    VStack(alignment: .leading, spacing: 4) {
                        row("Resets", UsageLogic.resetText(resets, now: now))
                        row("Source", "\(usage.source ?? "unknown"), \(UsageLogic.ageText(UsageLogic.age(usage, now: now)))")
                    }
                    Spacer(minLength: 0)
                }
            }
            .frame(maxWidth: .infinity)
        }
        .frame(maxWidth: .infinity)
    }

    private func row(_ k: String, _ v: String) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Text(k).foregroundStyle(Theme.textSecondary).frame(width: 52, alignment: .leading)
            Text(v).foregroundStyle(Theme.textPrimary)
        }
        .font(.caption)
    }
}

private struct PauseFlag: View {
    var usage: Usage
    var now: Date

    var body: some View {
        let set = usage.pauseFlag ?? usage.paused
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                Text("Pause flag").font(.headline).foregroundStyle(Theme.textPrimary)
                HStack(spacing: 8) {
                    LED(color: set ? .red : .unlit)
                    Image(systemName: set ? "pause.circle.fill" : "play.circle")
                    Text(set ? "Set: new work is paused" : "Not set: nothing is paused").font(.callout.weight(.medium))
                }
                .foregroundStyle(Theme.textPrimary)
                if usage.pauseRecommended && !set {
                    Label("The reading recommends a pause.", systemImage: "exclamationmark.triangle")
                        .font(.caption).foregroundStyle(Theme.textSecondary)
                }
                ForEach(Array(steps.enumerated()), id: \.offset) { i, s in
                    HStack(alignment: .top, spacing: 8) {
                        Text("\(i + 1)").font(.caption2).foregroundStyle(Theme.lavender)
                            .frame(width: 18, height: 18)
                            .overlay(Circle().strokeBorder(Theme.lavender.opacity(0.4)))
                        Text(s).font(.caption).foregroundStyle(Theme.textSecondary)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(maxWidth: .infinity)
    }

    private let steps = [
        "The bridge writes the pause flag. New starts decline.",
        "Running sessions keep going and show a banner.",
        "One push per floor. Acknowledging it silences the reminder.",
        "The flag clears when the window resets.",
    ]
}

/// The last 24 hours of both percentages with the two floor lines and a marker for each past floor event.
private struct UsageGraph: View {
    var history: UsageHistory?
    var usage: Usage
    var now: Date

    private let fiveColor = Theme.lavender
    private let weekColor = Theme.ledWhite.opacity(0.8)   // lime is for actions only

    var body: some View {
        let hours = history?.hours ?? 24
        let five = history.map { UsageHistoryLogic.segments($0.readings, series: .fiveHour, hours: hours, now: now) } ?? []
        let week = history.map { UsageHistoryLogic.segments($0.readings, series: .weekly, hours: hours, now: now) } ?? []
        let events = history?.events ?? []
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 14) {
                    Text("Last \(hours) hours").font(.headline).foregroundStyle(Theme.textPrimary)
                    legend(fiveColor, "5-hour", solid: true)
                    legend(weekColor, "Weekly", solid: false)
                    Spacer()
                    if let h = history, h.skippedLines > 0 {
                        Text("\(h.skippedLines) damaged lines skipped").font(.caption2).foregroundStyle(Theme.textTertiary)
                    }
                }
                if five.isEmpty && week.isEmpty {
                    HStack(spacing: 6) {
                        LED(color: .unlit, size: 7)
                        Image(systemName: "info.circle").font(.caption)
                        Text(history == nil ? "No history yet from the bridge." : "No readings in the last \(hours) hours.")
                            .font(.callout)
                    }
                    .foregroundStyle(Theme.textSecondary)
                    .frame(maxWidth: .infinity, minHeight: 90, alignment: .leading)
                } else {
                    Canvas { ctx, size in
                        draw(ctx, size, five, week, events, hours)
                    }
                    .frame(height: 170)
                    .accessibilityLabel("Usage over the last \(hours) hours")
                    axis(hours)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func legend(_ c: Color, _ text: String, solid: Bool) -> some View {
        HStack(spacing: 5) {
            Rectangle().fill(c).frame(width: 16, height: 2)
                .overlay { if !solid { Rectangle().fill(Theme.base).frame(width: 3, height: 2) } }
            Text(text).font(.caption).foregroundStyle(Theme.textSecondary)
        }
    }

    private func axis(_ hours: Int) -> some View {
        HStack {
            Text("\(hours) h ago")
            Spacer()
            Text("\(hours / 2) h ago")
            Spacer()
            Text("now")
        }
        .font(.caption2).foregroundStyle(Theme.textTertiary)
    }

    private func draw(_ ctx: GraphicsContext, _ size: CGSize, _ five: [[UsageHistoryLogic.Point]],
                      _ week: [[UsageHistoryLogic.Point]], _ events: [UsageEvent], _ hours: Int) {
        let left: CGFloat = 34, h = size.height - 4
        let w = size.width - left
        func pt(_ p: UsageHistoryLogic.Point) -> CGPoint { CGPoint(x: left + p.x * w, y: 2 + (1 - p.y) * h) }
        // grid at 0, 25, 50, 75, 100 %
        for g in [0, 25, 50, 75, 100] {
            let y = 2 + (1 - Double(g) / 100) * h
            var line = Path(); line.move(to: CGPoint(x: left, y: y)); line.addLine(to: CGPoint(x: size.width, y: y))
            ctx.stroke(line, with: .color(Theme.lavender.opacity(0.10)), lineWidth: 1)
            ctx.draw(Text("\(g)%").font(.caption2).foregroundStyle(Theme.textTertiary),
                     at: CGPoint(x: left - 6, y: y), anchor: .trailing)
        }
        // floor lines
        for (floor, color) in [(usage.floors.fiveHourPct, fiveColor), (usage.floors.weeklyPct, weekColor)] {
            let y = 2 + (1 - floor / 100) * h
            var line = Path(); line.move(to: CGPoint(x: left, y: y)); line.addLine(to: CGPoint(x: size.width, y: y))
            ctx.stroke(line, with: .color(color.opacity(0.55)), style: StrokeStyle(lineWidth: 1, dash: [5, 4]))
        }
        // events
        for e in events {
            guard let x = UsageHistoryLogic.x(of: e.t, hours: hours, now: now) else { continue }
            let up = e.kind == .floorReached || e.kind == .pauseSet
            let px = left + x * w
            var line = Path(); line.move(to: CGPoint(x: px, y: 2)); line.addLine(to: CGPoint(x: px, y: 2 + h))
            ctx.stroke(line, with: .color((up ? Theme.ledRed : Theme.ledGreen).opacity(0.45)), lineWidth: 1)
            let dot = Path(ellipseIn: CGRect(x: px - 3, y: 2 + h - 6, width: 6, height: 6))
            ctx.fill(dot, with: .color(up ? Theme.ledRed : Theme.ledGreen))
        }
        func stroke(_ segs: [[UsageHistoryLogic.Point]], _ color: Color, dashed: Bool) {
            for seg in segs {
                var path = Path()
                for (i, p) in seg.enumerated() { i == 0 ? path.move(to: pt(p)) : path.addLine(to: pt(p)) }
                if seg.count == 1, let p = seg.first {
                    ctx.fill(Path(ellipseIn: CGRect(x: pt(p).x - 2, y: pt(p).y - 2, width: 4, height: 4)), with: .color(color))
                }
                ctx.stroke(path, with: .color(color),
                           style: StrokeStyle(lineWidth: 2, lineCap: .round, lineJoin: .round, dash: dashed ? [6, 3] : []))
            }
        }
        stroke(week, weekColor, dashed: true)
        stroke(five, fiveColor, dashed: false)
    }
}

private struct FloorEvents: View {
    var usage: Usage
    var history: UsageHistory?
    var now: Date

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                Text("Floor events").font(.headline).foregroundStyle(Theme.textPrimary)
                if usage.atFloor.isEmpty && usage.pause == nil {
                    Text("No floor reached.").font(.callout).foregroundStyle(Theme.textSecondary)
                }
                ForEach(Array(usage.atFloor.enumerated()), id: \.offset) { _, f in
                    HStack(spacing: 8) {
                        LED(color: .red, size: 7)
                        Image(systemName: "exclamationmark.triangle.fill").font(.caption)
                        Text("\(UsageLogic.floorName(f)) floor reached").font(.callout)
                    }
                    .foregroundStyle(Theme.textPrimary)
                }
                if let p = usage.pause {
                    Text(p.reason).font(.caption).foregroundStyle(Theme.textSecondary)
                    if let t = p.setAt {
                        Text("Flag set \(UsageLogic.ageText(max(0, now.timeIntervalSince1970 - t)))")
                            .font(.caption).foregroundStyle(Theme.textTertiary)
                    }
                }
                let past = UsageHistoryLogic.eventLines(history?.events ?? [])
                if !past.isEmpty {
                    Divider().overlay(Theme.lavender.opacity(0.15))
                    Text("Past events").font(.caption.weight(.semibold)).foregroundStyle(Theme.lavender)
                    ForEach(past.prefix(8)) { e in
                        HStack(spacing: 8) {
                            LED(e.indicator, size: 7)
                            Image(systemName: e.icon).font(.caption)
                            VStack(alignment: .leading, spacing: 0) {
                                Text(e.text).font(.callout)
                                Text(UsageLogic.ageText(max(0, now.timeIntervalSince1970 - e.t)))
                                    .font(.caption2).foregroundStyle(Theme.textTertiary)
                            }
                        }
                        .foregroundStyle(Theme.textPrimary)
                        .accessibilityElement(children: .combine)
                    }
                } else if history != nil {
                    Text("No floor events in the last 24 hours.").font(.caption2).foregroundStyle(Theme.textTertiary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(width: 350)
    }
}

private struct NoReading: View {
    var usage: Usage?

    var body: some View {
        GlassPanel {
            HStack(spacing: 16) {
                Image(systemName: "gauge.with.dots.needle.0percent").font(.system(size: 34))
                    .foregroundStyle(Theme.textTertiary)
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        LED(color: .unlit, size: 7)
                        Image(systemName: "info.circle").font(.caption)
                        Text("No reading yet").font(.headline)
                    }
                    .foregroundStyle(Theme.textPrimary)
                    Text(usage?.problem ?? "Nothing has written a usage value. Nothing pauses by itself without a source.")
                        .font(.callout).foregroundStyle(Theme.textSecondary)
                }
                Spacer()
            }
        }
        .accessibilityElement(children: .combine)
    }
}

#Preview("Usage") {
    UsageView().environment(AppModel.preview()).frame(width: 1200, height: 800)
}

#Preview("Usage · paused") {
    UsageView().environment(AppModel.preview(paused: true)).frame(width: 1200, height: 800)
}

#Preview("Usage · no reading") {
    UsageView().environment(AppModel()).frame(width: 1000, height: 400)
}
