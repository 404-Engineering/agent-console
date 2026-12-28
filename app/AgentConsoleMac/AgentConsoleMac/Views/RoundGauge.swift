import SwiftUI
import AgentConsoleKit

/// Upper half circle, left end to right end.
private struct HalfArc: Shape {
    nonisolated func path(in rect: CGRect) -> Path {
        var p = Path()
        let r = min(rect.width / 2, rect.height)
        p.addArc(center: CGPoint(x: rect.midX, y: rect.maxY), radius: r,
                 startAngle: .degrees(180), endAngle: .degrees(0), clockwise: false)
        return p
    }
}

/// The one round gauge, shared by the Usage screen (large) and the Overview (compact).
/// Shows the used percent, a floor tick, and a status of LED + icon + text.
struct RoundGauge: View {
    enum Style { case large, compact }

    var title: String
    var pct: Double?
    var floor: Double
    var dimmed = false
    var style: Style = .large

    private var atFloor: Bool { GaugeMath.atFloor(pct, floor: floor) && pct != nil }
    private var width: CGFloat { style == .large ? 300 : 150 }
    private var line: CGFloat { style == .large ? 20 : 12 }

    private var status: (text: String, icon: String, led: LEDColor) {
        if pct == nil { return ("No reading", "info.circle", .unlit) }
        if atFloor { return ("At floor", "exclamationmark.triangle.fill", .red) }
        return ("Under floor", "checkmark.circle", .green)
    }

    var body: some View {
        VStack(spacing: style == .large ? 10 : 6) {
            ZStack(alignment: .bottom) {
                arcs
                    .frame(width: width, height: width / 2 + line / 2)
                VStack(spacing: 0) {
                    Text(pct.map { "\(Int($0.rounded()))%" } ?? "n/a")
                        .font(.system(size: style == .large ? 48 : 26, weight: .light, design: .rounded))
                        .monospacedDigit()
                        .foregroundStyle(Theme.textPrimary)
                    Text(title.uppercased())
                        .font(style == .large ? .caption : .caption2)
                        .tracking(1)
                        .foregroundStyle(Theme.textSecondary)
                }
                .padding(.bottom, 2)
            }
            .frame(width: width + line)
            HStack(spacing: 6) {
                LED(color: status.led, size: 7)
                Image(systemName: status.icon).font(.caption)
                Text(status.text).font(.caption.weight(.medium))
                Text("· floor \(Int(floor))%").font(.caption).foregroundStyle(Theme.textSecondary)
            }
            .foregroundStyle(Theme.textPrimary)
        }
        .opacity(dimmed ? 0.5 : 1)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(
            "\(title) gauge, \(pct.map { "\(Int($0.rounded())) percent used" } ?? "no reading"), floor \(Int(floor)) percent, \(status.text)\(dimmed ? ", stale" : "")")
    }

    private var arcs: some View {
        let tick = GaugeMath.arcPoint(GaugeMath.floorFraction(floor))
        let r = width / 2
        return ZStack {
            HalfArc()
                .stroke(pct == nil ? Theme.textTertiary : Theme.lavender.opacity(0.18),
                        style: StrokeStyle(lineWidth: line, lineCap: .round, dash: pct == nil ? [3, 6] : []))
            if pct != nil {
                HalfArc()
                    .trim(from: 0, to: GaugeMath.fraction(pct))
                    .stroke(atFloor ? Theme.ledRed : Theme.lavender,
                            style: StrokeStyle(lineWidth: line, lineCap: .round))
            }
            // Floor tick: a short radial line across the track.
            Path { p in
                let cx = r, cy = r + line / 2   // the arc's centre: the frame's bottom edge
                let inner = r - line / 2 - 3, outer = r + line / 2 + 5
                p.move(to: CGPoint(x: cx + inner * tick.x, y: cy - inner * tick.y))
                p.addLine(to: CGPoint(x: cx + outer * tick.x, y: cy - outer * tick.y))
            }
            .stroke(Theme.ledAmber, style: StrokeStyle(lineWidth: 3, lineCap: .round))
        }
    }
}

#Preview("Gauges") {
    HStack(spacing: 24) {
        RoundGauge(title: "Weekly", pct: 71, floor: 85)
        RoundGauge(title: "5-hour", pct: 83, floor: 80)
        RoundGauge(title: "5-hour", pct: nil, floor: 80)
        RoundGauge(title: "Weekly", pct: 71, floor: 85, style: .compact)
        RoundGauge(title: "5-hour", pct: 58, floor: 80, dimmed: true, style: .compact)
    }
    .padding(24).background(Theme.base)
}
