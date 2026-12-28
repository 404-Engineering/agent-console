import SwiftUI
import AgentConsoleKit

// The control pieces of the Session screen and the approval cards (MB3b): the composer, the key bar,
// Approve / Edit / Reject, the confirm sheet, and the status line. All are live only when the gate is.

/// Result, failure and 429 countdown of the shared control flow.
struct ControlStatusLine: View {
    var flow: ControlFlow

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            if let until = flow.retryUntil { RetryCountdown(until: until) }
            if let f = flow.failure {
                HStack(alignment: .top, spacing: 6) {
                    LED(color: .red, size: 7).padding(.top, 4)
                    Image(systemName: "xmark.octagon").font(.caption)
                    Text(f.text).font(.callout).fixedSize(horizontal: false, vertical: true)
                }
                .foregroundStyle(Theme.textPrimary)
                .accessibilityElement(children: .combine)
            } else if let s = flow.status {
                HStack(spacing: 6) {
                    LED(color: .green, size: 7)
                    Image(systemName: "checkmark.circle").font(.caption)
                    Text(s).font(.callout)
                }
                .foregroundStyle(Theme.textPrimary)
                .accessibilityElement(children: .combine)
            }
        }
    }
}

/// The composer and the key bar for one session.
struct ControlPanel: View {
    @Environment(AppModel.self) private var model
    var row: SessionRow
    @State private var text = ""

    var body: some View {
        let gate = model.gate(for: row)
        let flow = model.control
        let live = gate.isLive && !flow.busy && !flow.isRateLimited(at: flow.now())
        let textRefusal = ControlRules.textRefusal(row.session)
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                if flow.editHint {
                    Label("Type what the agent should do instead. It can be sent once the agent is idle.",
                          systemImage: "pencil").font(.caption).foregroundStyle(Theme.lavender)
                }
                HStack(alignment: .bottom) {
                    TextField("Type to the session", text: $text, axis: .vertical)
                        .lineLimit(1...4)
                        .disabled(!gate.isLive)
                    Button("Send") {
                        let t = text
                        Task { if await flow.sendText(t, to: row) { text = ""; flow.editHint = false } }
                    }
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(!live || textRefusal != nil || ControlRules.validateText(text) != nil)
                }
                HStack(spacing: 6) {
                    ForEach(ControlKey.allCases) { k in
                        Button(k.label) { Task { await flow.sendKey(k, to: row) } }
                            .buttonStyle(.bordered)
                            .disabled(!live || ControlRules.keyRefusal(k, row.session) != nil)
                            .help(ControlRules.keyRefusal(k, row.session) ?? "Sends \(k.label) (needs a confirmation)")
                    }
                    Spacer()
                    if let last = row.session.lastSent {
                        Text("Last sent: \(last)").font(.caption).foregroundStyle(Theme.textSecondary).lineLimit(1)
                    }
                }
                if !gate.isLive {
                    Text(gate.note).font(.caption).foregroundStyle(Theme.textTertiary)
                } else if let why = textRefusal {
                    Text(why).font(.caption).foregroundStyle(Theme.textSecondary)
                }
                ControlStatusLine(flow: flow)
            }
        }
    }
}

/// Approve, Edit and Reject for a prompt card. Each goes through `/v1/approve` with the card's hash.
struct PromptActions: View {
    @Environment(AppModel.self) private var model
    var row: SessionRow
    var card: PromptCard

    var body: some View {
        let gate = model.gate(for: row)
        let flow = model.control
        let live = gate.isLive && !flow.busy && !flow.isRateLimited(at: flow.now())
        let choices = PromptChoices(card)
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                ApproveButton(enabled: live && choices.approve != nil) {
                    if let o = choices.approve { Task { await flow.answerPrompt(o, card: card, row: row) } }
                }
                .help(choices.approve.map { "Option \($0.key): \($0.label)" } ?? "No yes option on this prompt")
                Button("Edit") {
                    if let o = choices.edit { Task { await flow.answerPrompt(o, card: card, row: row, edit: true) } }
                }
                .buttonStyle(.bordered).disabled(!live || choices.edit == nil)
                .help(choices.edit.map { "Option \($0.key): \($0.label), then type what to do instead" } ?? "")
                Button("Reject") {
                    if let o = choices.reject { Task { await flow.answerPrompt(o, card: card, row: row) } }
                }
                .buttonStyle(.bordered).disabled(!live || choices.reject == nil)
                .help(choices.reject.map { "Option \($0.key): \($0.label)" } ?? "")
                Spacer()
            }
            if !gate.isLive {
                Text(gate.note).font(.caption).foregroundStyle(Theme.textTertiary)
            } else {
                Text("Each answer asks for Touch ID. Only Esc and Ctrl+C go as keys while the agent waits.")
                    .font(.caption).foregroundStyle(Theme.textTertiary)
            }
        }
    }
}

/// The confirm sheet: the exact text, keys or prompt (masked if it may hold a secret), the target,
/// the tier, the typed name for Tier 3/3T, the 60 s and (3T) 5 s countdowns, then Touch ID.
struct ConfirmSheetView: View {
    @Environment(AppModel.self) private var model
    var state: ConfirmSheetState
    @State private var typed = ""

    private var currentCard: PromptCard? {
        model.rows.first { $0.key.server == state.server && $0.key.terminalId == state.pending.terminalId }?
            .session.promptCard
    }

    var body: some View {
        let flow = model.control
        TimelineView(.periodic(from: .now, by: 1)) { _ in
            // The flow's clock (the real one live; the frozen one in previews and tests).
            let t = flow.now()
            let left = max(0, Int(state.deadline.timeIntervalSince(t).rounded(.down)))
            let wait = max(0, Int(state.notBefore.timeIntervalSince(t).rounded(.up)))
            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 8) {
                    Image(systemName: state.content.masked ? "lock.fill" : "hand.raised.fill")
                    Text(state.content.title).font(.title3.weight(.semibold))
                    Spacer()
                    Text(TierText.text(state.pending.tier)).font(.caption.weight(.medium))
                        .padding(.horizontal, 8).padding(.vertical, 3)
                        .background(Capsule().fill(Theme.deepPurple.opacity(0.8)))
                }
                .foregroundStyle(Theme.textPrimary)
                LabeledContent("To") { Text(state.content.target).textSelection(.enabled) }
                    .foregroundStyle(Theme.textSecondary)
                ScrollView {
                    Text(state.content.body)
                        .font(.system(.body, design: .monospaced))
                        .foregroundStyle(state.content.masked ? Theme.textSecondary : Theme.textPrimary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .textSelection(.enabled)
                        .padding(10)
                }
                .frame(minHeight: 60, maxHeight: 220)
                .background(RoundedRectangle(cornerRadius: 8).fill(Theme.base.opacity(0.7)))
                if let hint = state.content.typedNameHint {
                    TextField(hint, text: $typed).textFieldStyle(.roundedBorder)
                }
                HStack(spacing: 6) {
                    Image(systemName: "timer").font(.caption)
                    Text(left > 0 ? "Confirm within \(left) s" : "Expired: nothing was sent. Start again.")
                    if wait > 0 { Text("· Confirm opens in \(wait) s").foregroundStyle(Theme.ledAmber) }
                }
                .font(.callout).foregroundStyle(Theme.textSecondary)
                ControlStatusLine(flow: flow)
                HStack {
                    Button("Cancel", role: .cancel) { flow.cancelSheet() }
                        .keyboardShortcut(.cancelAction)
                    Spacer()
                    Button {
                        Task { await flow.confirm(typedName: typed, currentCard: currentCard) }
                    } label: {
                        Label("Confirm with Touch ID", systemImage: "touchid")
                    }
                    .buttonStyle(.borderedProminent).tint(Theme.lime)
                    .disabled(flow.busy || left == 0 || wait > 0
                              || (state.needsTypedName && typed.trimmingCharacters(in: .whitespaces).isEmpty))
                }
            }
        }
        .padding(22)
        .frame(width: 560)
        .background(Theme.base)
    }
}

extension View {
    /// Shows the shared control flow's confirm sheet over this screen.
    func controlSheet(_ model: AppModel) -> some View {
        modifier(ControlSheetModifier(flow: model.control))
    }
}

private struct ControlSheetModifier: ViewModifier {
    @Bindable var flow: ControlFlow
    func body(content: Content) -> some View {
        // The setter runs only when the system or the person closes the sheet (Esc, click away); the flow's own
        // closes (confirm, expiry) set `flow.sheet` directly. Every such dismissal takes the Cancel button's path.
        let binding = Binding<ConfirmSheetState?>(
            get: { flow.sheet },
            set: { flow.sheetWasSet(to: $0) })
        content.sheet(item: binding) { ConfirmSheetView(state: $0) }
    }
}
