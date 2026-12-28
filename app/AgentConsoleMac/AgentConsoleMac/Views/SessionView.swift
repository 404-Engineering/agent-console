import SwiftUI
import AgentConsoleKit

/// Pure text helpers for the Session screen.
enum SessionText {
    static func stateText(_ s: AgentState) -> (text: String, icon: String) {
        switch s {
        case .gone: ("Failed", "xmark.octagon")
        case .blockedApproval: ("Needs approval", "hand.raised.fill")
        case .waiting: ("Waiting", "hourglass")
        case .stalled: ("Stalled", "pause.circle")
        case .working: ("Working", "gearshape.2")
        case .done: ("Done", "checkmark.circle")
        case .idle: ("Idle", "moon.zzz")
        case .unknown(let w): (w, "questionmark.circle")
        }
    }

    /// "last output 3 min ago". The API has no "in this state since" field yet, so this is the closest reading.
    static func sinceOutput(_ lastOutputAt: Double?, now: Date) -> String {
        guard let t = lastOutputAt else { return "no output yet" }
        let s = max(0, Int(now.timeIntervalSince1970 - t))
        if s < 60 { return "last output \(s) s ago" }
        if s < 3600 { return "last output \(s / 60) min ago" }
        return "last output \(s / 3600) h ago"
    }

    /// A prompt card that may hold a secret never shows its text.
    static func promptBody(_ card: PromptCard) -> String {
        card.secretSuspected ? "Hidden: this prompt may contain a secret." : card.text
    }
}

struct SessionView: View {
    @Environment(AppModel.self) private var model
    @State private var stream = SessionStream()
    @State private var started: String?

    private var row: SessionRow? {
        if let id = model.selectedSessionID, let r = model.rows.first(where: { $0.id == id }) { return r }
        return model.pendingPrompt ?? model.rows.first
    }

    var body: some View {
        VStack(spacing: 12) {
            if let row {
                header(row)
                terminal(row)
                if let card = row.session.promptCard { PromptCardView(row: row, card: card) }
                ControlPanel(row: row)
            } else {
                GlassPanel {
                    Text("No session selected.").foregroundStyle(Theme.textSecondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                Spacer()
            }
        }
        .padding(20)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Theme.base)
        .controlSheet(model)
        .task(id: row?.id) { await attach() }
        .onDisappear { stream.stop(); started = nil }
    }

    private func attach() async {
        guard let row, started != row.id else { return }
        started = row.id
        if model.isPreview {
            stream.replay(SampleFrames.frames(terminalId: row.key.terminalId))
        } else if let server = model.configuredServers.first(where: { $0.name == row.key.server }) {
            stream.start(endpoint: server.endpoint, terminalId: row.key.terminalId,
                         socketPath: model.socketPath(for: server.name))
        } else {
            stream.connection = "server not configured"
        }
    }

    private func header(_ row: SessionRow) -> some View {
        let s = row.session
        let st = SessionText.stateText(s.state)
        return GlassPanel {
            HStack(spacing: 12) {
                LED(row.indicator, size: 10)
                VStack(alignment: .leading, spacing: 2) {
                    Text(row.displayName).font(.title3.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                    Text("\(s.departmentId ?? "no department") · \(row.key.server)")
                        .font(.caption).foregroundStyle(Theme.textSecondary)
                }
                Spacer()
                VStack(alignment: .trailing, spacing: 2) {
                    HStack(spacing: 6) {
                        Image(systemName: st.icon)
                        Text(row.isStale ? "\(st.text) · stale" : st.text).font(.callout.weight(.medium))
                    }
                    .foregroundStyle(Theme.textPrimary)
                    Text(SessionText.sinceOutput(s.lastOutputAt, now: model.now()))
                        .font(.caption).foregroundStyle(Theme.textSecondary)
                }
            }
            .accessibilityElement(children: .combine)
        }
        .opacity(row.isStale ? 0.7 : 1)
    }

    private func terminal(_ row: SessionRow) -> some View {
        ZStack(alignment: .bottomTrailing) {
            TerminalPane(host: stream.host)
                .clipShape(RoundedRectangle(cornerRadius: 10))
            if stream.showSuggestionPill {
                HStack(spacing: 6) {
                    Image(systemName: "text.cursor")
                    Text("Suggestion, not typed").font(.caption.weight(.medium))
                }
                .foregroundStyle(Theme.textPrimary)
                .padding(.horizontal, 10).padding(.vertical, 4)
                .background(Capsule().fill(Theme.deepPurple.opacity(0.9)))
                .padding(10)
            }
        }
        .overlay(alignment: .topTrailing) {
            Text(stream.connection).font(.caption2).foregroundStyle(Theme.textTertiary).padding(8)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .opacity(row.isStale ? 0.7 : 1)
    }
}

private struct PromptCardView: View {
    var row: SessionRow
    var card: PromptCard

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Image(systemName: card.secretSuspected ? "lock.fill" : "hand.raised.fill")
                    Text(card.title).font(.headline)
                }
                .foregroundStyle(Theme.textPrimary)
                Text(SessionText.promptBody(card))
                    .font(.system(.callout, design: .monospaced))
                    .foregroundStyle(Theme.textPrimary)
                    .lineLimit(5)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if !card.options.isEmpty {
                    Text(card.options.map { "\($0.selected ? "▸ " : "")\($0.key). \($0.label)" }.joined(separator: "   "))
                        .font(.caption).foregroundStyle(Theme.textSecondary)
                }
                PromptActions(row: row, card: card)
            }
        }
    }
}

#Preview("Session · read-only") {
    SessionView().environment(AppModel.preview()).frame(width: 1100, height: 760)
}

#Preview("Session · control live") {
    SessionView().environment(AppModel.preview(writable: true)).frame(width: 1100, height: 760)
}
