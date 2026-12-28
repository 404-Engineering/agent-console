import SwiftUI
import AgentConsoleKit

enum LEDColor: String, CaseIterable {
    case amber, green, unlit, white, red

    var color: Color {
        switch self {
        case .amber: Theme.ledAmber
        case .green: Theme.ledGreen
        case .unlit: Theme.ledUnlit
        case .white: Theme.ledWhite
        case .red: Theme.ledRed
        }
    }
}

extension LEDColor {
    init(_ role: ColourRole) {
        switch role {
        case .unlit: self = .unlit
        case .green: self = .green
        case .amber: self = .amber
        case .white: self = .white
        case .red: self = .red
        }
    }
}

struct LED: View {
    var color: LEDColor
    var size: CGFloat = 8
    var blinking = false
    var dimmed = false
    @State private var lit = true
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    init(color: LEDColor, size: CGFloat = 8) {
        self.color = color
        self.size = size
    }

    /// An LED for a Kit indicator: dimmed readings are faint and never blink.
    init(_ indicator: Indicator, size: CGFloat = 8) {
        self.color = LEDColor(indicator.role)
        self.size = size
        self.blinking = indicator.blinking && !indicator.dimmed
        self.dimmed = indicator.dimmed
    }

    var body: some View {
        Circle()
            .fill(color.color)
            .frame(width: size, height: size)
            .shadow(color: color == .unlit || dimmed ? .clear : color.color.opacity(0.7), radius: size / 2)
            .opacity(dimmed ? 0.4 : (blinking && !lit ? 0.35 : 1))
            .onAppear {
                guard blinking, !reduceMotion else { return }
                withAnimation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true)) { lit = false }
            }
            .accessibilityHidden(true)
    }
}

struct GlassPanel<Content: View>: View {
    @ViewBuilder var content: Content

    var body: some View {
        content
            .padding(16)
            .background(
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .fill(Theme.deepPurple.opacity(0.45))
                    .overlay(
                        RoundedRectangle(cornerRadius: 16, style: .continuous)
                            .strokeBorder(Theme.lavender.opacity(0.18), lineWidth: 1)
                    )
            )
    }
}

/// Every status shows as LED + icon + text.
struct StatusPill: View {
    var text: String
    var icon: String
    var led: LEDColor

    var body: some View {
        HStack(spacing: 6) {
            LED(color: led)
            Image(systemName: icon).font(.caption)
            Text(text).font(.caption.weight(.medium))
        }
        .foregroundStyle(Theme.textPrimary)
        .padding(.horizontal, 10)
        .padding(.vertical, 4)
        .background(Capsule().fill(Theme.deepPurple.opacity(0.7)))
        .overlay(Capsule().strokeBorder(led.color.opacity(0.4), lineWidth: 1))
        .accessibilityElement(children: .combine)
    }
}

/// Approve button. Lime means an action that works, so while control is off it is dimmed like Edit and Reject.
struct ApproveButton: View {
    var enabled = false
    var action: () -> Void = {}

    var body: some View {
        Button("Approve", action: action)
            .buttonStyle(.borderedProminent)
            .tint(enabled ? Theme.lime : Theme.deepPurple)
            .disabled(!enabled)
    }
}

/// A status chip from a Kit indicator: LED + icon + text.
struct IndicatorChip: View {
    var text: String
    var icon: String
    var indicator: Indicator

    var body: some View {
        HStack(spacing: 6) {
            LED(indicator, size: 7)
            Image(systemName: icon).font(.caption)
            Text(text).font(.caption.weight(.medium))
        }
        .foregroundStyle(Theme.textPrimary)
        .padding(.horizontal, 10)
        .padding(.vertical, 4)
        .background(Capsule().fill(Theme.deepPurple.opacity(0.7)))
        .overlay(Capsule().strokeBorder(LEDColor(indicator.role).color.opacity(0.4), lineWidth: 1))
        .opacity(indicator.dimmed ? 0.55 : 1)
        .accessibilityElement(children: .combine)
    }
}

/// Server up/down indicator for the Mac and the Linux server.
struct ServerDot: View {
    var name: String
    var state: LinkState

    var body: some View {
        HStack(spacing: 5) {
            LED(color: state == .up ? .green : (state == .down ? .red : .unlit))
            Text(name).font(.caption).foregroundStyle(Theme.textSecondary)
            if state == .notConfigured {
                Text("not configured").font(.caption2).foregroundStyle(Theme.textTertiary)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(name) \(state.label)")
    }
}

#Preview("Components") {
    VStack(alignment: .leading, spacing: 12) {
        HStack { ForEach(LEDColor.allCases, id: \.self) { LED(color: $0) } }
        StatusPill(text: "Waiting", icon: "hourglass", led: .amber)
        StatusPill(text: "Failed", icon: "xmark.octagon", led: .red)
        GlassPanel { Text("Glass panel").foregroundStyle(Theme.textPrimary) }
        HStack { ServerDot(name: "Mac", state: .up); ServerDot(name: "Linux", state: .down); ServerDot(name: "Spare", state: .notConfigured) }
    }
    .padding(24)
    .background(Theme.base)
}
