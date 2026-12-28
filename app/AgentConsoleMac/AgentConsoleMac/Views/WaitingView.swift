import SwiftUI
import AgentConsoleKit

/// Waiting on you: decisions, questions and approvals in three columns. Read-only until MB3.
struct WaitingView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let now = model.now()
        let rows = model.waiting
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 12) {
                Text("Waiting on you").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Text(summary(rows)).font(.callout).foregroundStyle(Theme.textSecondary)
                Spacer()
                ControlStatusLine(flow: model.control)
            }
            if rows.isEmpty {
                GlassPanel {
                    Text(model.allNotConfigured ? "No server configured, so nothing to show."
                                                : "Nothing is waiting on you.")
                        .foregroundStyle(Theme.textSecondary).frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            HStack(alignment: .top, spacing: 16) {
                column("Decisions", .decision, rows, now)
                column("Questions", .question, rows, now)
                column("Approvals", .approval, rows, now)
            }
            Spacer(minLength: 0)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
    }

    private func summary(_ rows: [WaitingRow]) -> String {
        let d = WaitingLogic.column(rows, kind: .decision).count
        let q = WaitingLogic.column(rows, kind: .question).count
        let a = WaitingLogic.column(rows, kind: .approval).count
        return "\(d) decisions, \(q) questions, \(a) approvals"
    }

    private func column(_ title: String, _ kind: WaitingKind, _ rows: [WaitingRow], _ now: Date) -> some View {
        let items = WaitingLogic.column(rows, kind: kind)
        return VStack(alignment: .leading, spacing: 10) {
            Text("\(title) · \(items.count)").font(.headline).foregroundStyle(Theme.textPrimary)
            ScrollView {
                VStack(spacing: 10) {
                    if items.isEmpty { Text("None.").foregroundStyle(Theme.textSecondary).frame(maxWidth: .infinity, alignment: .leading) }
                    ForEach(items) { WaitingCard(row: $0, now: now) }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }
}

private struct WaitingCard: View {
    @Environment(AppModel.self) private var model
    var row: WaitingRow
    var now: Date
    @State private var draft: AnswerDraft?

    var body: some View {
        let gate = model.gate(server: row.server)
        let text = WaitingLogic.split(row.item.body)
        let options = WaitingLogic.options(row.item)
        let typing = WaitingLogic.offersTyping(row.item)
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    IndicatorChip(text: "Needs you", icon: "hand.raised.fill",
                                  indicator: Indicator(role: .amber, blinking: false))
                    if !row.seen {
                        IndicatorChip(text: "Not seen yet", icon: "eye.slash", indicator: Indicator(role: .white))
                    }
                    Spacer()
                }
                Text("\(row.item.from) · \(WaitingLogic.askedAgo(row.item.created, now: now))")
                    .font(.caption).foregroundStyle(Theme.textSecondary)
                Text(text.title).font(.headline).foregroundStyle(Theme.textPrimary)
                if !text.detail.isEmpty {
                    Text(text.detail).font(.callout).foregroundStyle(Theme.textSecondary).lineLimit(4)
                }
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(Array(options.enumerated()), id: \.offset) { _, o in
                        HStack(spacing: 8) {
                            Image(systemName: o.recommended ? "star.fill" : "circle")
                                .font(.caption).foregroundStyle(o.recommended ? Theme.lavender : Theme.textTertiary)
                            Text(o.id).foregroundStyle(Theme.textPrimary)
                            if o.recommended {
                                Text("Recommended").font(.caption2.weight(.semibold)).foregroundStyle(Theme.lavender)
                            }
                            Spacer()
                        }
                        .font(.callout)
                        .accessibilityElement(children: .combine)
                        .accessibilityLabel("\(o.id)\(o.recommended ? ", recommended" : "")")
                    }
                }
                HStack {
                    ForEach(Array(options.enumerated()), id: \.offset) { _, o in
                        Button(o.id) { draft = AnswerDraft(row: row, answer: o.id) }
                            .buttonStyle(.bordered).disabled(!gate.isLive)
                    }
                    if typing {
                        // The typing field lives in the answer sheet; the button is off while read-only.
                        if options.isEmpty {
                            Button("Answer…") { draft = AnswerDraft(row: row, answer: "") }
                                .buttonStyle(.bordered).disabled(!gate.isLive)
                        } else {
                            Button("Other…") { draft = AnswerDraft(row: row, answer: "") }
                                .buttonStyle(.borderless).disabled(!gate.isLive)
                        }
                    } else if options.isEmpty {
                        Text("The bridge takes no answer to this item.").font(.caption).foregroundStyle(Theme.textTertiary)
                    }
                    Spacer()
                }
                if !gate.isLive {
                    Text(gate.note).font(.caption2).foregroundStyle(Theme.textTertiary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .sheet(item: $draft) { AnswerSheet(draft: $0) }
    }
}

/// An answer about to be sent: the item and the text.
struct AnswerDraft: Identifiable, Equatable {
    var row: WaitingRow
    var answer: String
    var id: String { row.id }
}

/// Shows exactly what will be written and where, then sends it with one tap (Tier 1 on the bridge:
/// no pending step, so no Touch ID, as in plan section 8's table).
struct AnswerSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State var draft: AnswerDraft
    @State private var tell = false

    var body: some View {
        let flow = model.control
        let invalid = ControlRules.validateAnswer(draft.answer)
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Image(systemName: "text.bubble")
                Text("Answer \(draft.row.item.id)").font(.title3.weight(.semibold))
                Spacer()
                Text("Tier 1").font(.caption.weight(.medium)).padding(.horizontal, 8).padding(.vertical, 3)
                    .background(Capsule().fill(Theme.deepPurple.opacity(0.8)))
            }
            .foregroundStyle(Theme.textPrimary)
            LabeledContent("To") { Text("\(draft.row.item.from) · \(draft.row.server)") }
                .foregroundStyle(Theme.textSecondary)
            TextField(WaitingLogic.offersTyping(draft.row.item) ? "Your answer (one line)" : "Pick one of the options on the card",
                      text: $draft.answer)
                .textFieldStyle(.roundedBorder)
                .disabled(!WaitingLogic.offersTyping(draft.row.item) || !model.gate(server: draft.row.server).isLive)
            Text("Will be written exactly as: \(draft.answer.trimmingCharacters(in: .whitespaces))")
                .font(.system(.callout, design: .monospaced)).foregroundStyle(Theme.textPrimary)
                .textSelection(.enabled)
            if draft.row.item.session != nil {
                Toggle("Also tell the asking session (sent only if it is idle and in \(draft.row.item.from))", isOn: $tell)
                    .foregroundStyle(Theme.textSecondary)
            }
            if let invalid, !draft.answer.isEmpty { Text(invalid).font(.caption).foregroundStyle(Theme.ledAmber) }
            ControlStatusLine(flow: flow)
            HStack {
                Button("Cancel", role: .cancel) { dismiss() }.keyboardShortcut(.cancelAction)
                Spacer()
                Button("Send answer") {
                    Task {
                        if await flow.answerWaiting(draft.row, answer: draft.answer, tellSession: tell) {
                            dismiss()
                            await model.pollOnce()
                        }
                    }
                }
                .buttonStyle(.borderedProminent).tint(Theme.lime)
                .disabled(invalid != nil || flow.busy || flow.isRateLimited(at: flow.now())
                          || !model.gate(server: draft.row.server).isLive)
            }
        }
        .padding(22)
        .frame(width: 520)
        .background(Theme.base)
        .task {
            // Opening an item to answer it counts as seeing it (the first device and time stay).
            guard model.gate(server: draft.row.server).isLive, !draft.row.seen else { return }
            _ = try? await model.writes.markSeen(draft.row.server, draft.row.item.id)
        }
    }
}

#Preview("Waiting") {
    WaitingView().environment(AppModel.preview()).frame(width: 1300, height: 800)
}

#Preview("Waiting · control live") {
    WaitingView().environment(AppModel.preview(writable: true)).frame(width: 1300, height: 800)
}

#Preview("Waiting · empty") {
    WaitingView().environment(AppModel()).frame(width: 1000, height: 400)
}
