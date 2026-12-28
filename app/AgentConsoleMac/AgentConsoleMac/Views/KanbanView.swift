import SwiftUI
import AgentConsoleKit

/// The briefs board: five columns, one card per brief. Read-only.
struct KanbanView: View {
    @Environment(AppModel.self) private var model
    @State private var board = KanbanBoardData.empty
    @State private var project: String?
    @State private var loading = false
    @State private var failure: String?
    @State private var selected: KanbanCardRow?

    var body: some View {
        let shown = KanbanLogic.filter(board, project: project)
        VStack(alignment: .leading, spacing: 14) {
            header(shown)
            if let failure {
                Label(failure, systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(Theme.textSecondary)
            }
            if board.total == 0 && !loading {
                GlassPanel {
                    Text(model.allNotConfigured && !model.isPreview ? "No server configured, so there are no briefs to show."
                                                                    : "No briefs found.")
                        .foregroundStyle(Theme.textSecondary).frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            HStack(alignment: .top, spacing: 12) {
                ForEach(shown.columns) { column($0) }
            }
            if !board.problems.isEmpty {
                Text("Briefs that could not be read: \(board.problems.joined(separator: "; "))")
                    .font(.caption).foregroundStyle(Theme.textTertiary).lineLimit(2)
            }
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
        .task { await load() }
        .sheet(item: $selected) { KanbanDetail(row: $0) }
    }

    private func header(_ shown: KanbanBoardData) -> some View {
        HStack(spacing: 12) {
            Text("Briefs board").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
            Text("one card per brief, \(shown.total) briefs").font(.callout).foregroundStyle(Theme.textSecondary)
            if shown.guessedCount > 0 {
                IndicatorChip(text: "\(shown.guessedCount) placed by guess", icon: "questionmark.circle",
                              indicator: Indicator(role: .unlit))
                    .help("Until spawns.jsonl exists, the column is worked out from the files, so it can be wrong.")
            }
            Spacer()
            Picker("Project", selection: $project) {
                Text("All projects").tag(String?.none)
                ForEach(board.projects, id: \.self) { Text($0).tag(String?.some($0)) }
            }
            .pickerStyle(.menu).frame(width: 180)
            Button { Task { await load() } } label: { Label("Refresh", systemImage: "arrow.clockwise") }
                .buttonStyle(.bordered).disabled(loading)
        }
    }

    private func column(_ col: KanbanColumnRows) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Text(KanbanLogic.title(col.name)).font(.headline).foregroundStyle(Theme.textPrimary)
                Text("\(col.cards.count)").font(.caption.weight(.semibold)).foregroundStyle(Theme.textSecondary)
                    .padding(.horizontal, 7).padding(.vertical, 1).background(Capsule().fill(Theme.deepPurple))
            }
            ScrollView {
                LazyVStack(spacing: 8) {
                    if col.cards.isEmpty { Text("None.").font(.callout).foregroundStyle(Theme.textTertiary)
                        .frame(maxWidth: .infinity, alignment: .leading) }
                    ForEach(col.cards) { row in
                        Button { selected = row } label: { KanbanCard(row: row, now: model.now()) }
                            .buttonStyle(.plain)
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
    }

    private func load() async {
        loading = true
        defer { loading = false }
        let reads = model.reads
        var answers: [(server: String, response: KanbanResponse)] = []
        var failures: [String] = []
        for server in reads.servers() {
            do { answers.append((server, try await reads.kanban(server))) }
            catch { failures.append("\(server): \(ReadFailure.from(error).text)") }
        }
        if !answers.isEmpty { board = KanbanLogic.merge(answers) }
        failure = failures.isEmpty ? nil : failures.joined(separator: " ")
    }
}

struct KanbanCard: View {
    var row: KanbanCardRow
    var now: Date

    var body: some View {
        let card = row.card
        let chip = KanbanLogic.chip(for: card)
        VStack(alignment: .leading, spacing: 6) {
            Text(card.title).font(.callout.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                .lineLimit(2).multilineTextAlignment(.leading)
            Text([card.department, card.project].compactMap { $0 }.joined(separator: " · "))
                .font(.caption).foregroundStyle(Theme.textSecondary).lineLimit(1)
            HStack(spacing: 5) {
                Image(systemName: "cpu").font(.caption2)
                Text(card.model ?? "model unknown").font(.caption)
            }
            .foregroundStyle(Theme.textSecondary)
            Text(KanbanLogic.engineerLine(card, now: now)).font(.caption).foregroundStyle(Theme.textSecondary).lineLimit(1)
            HStack(spacing: 6) {
                IndicatorChip(text: chip.text, icon: chip.icon, indicator: chip.indicator)
                if card.placementGuessed {
                    Label("guessed", systemImage: "questionmark.circle").font(.caption2)
                        .foregroundStyle(Theme.textTertiary)
                        .help("The column was worked out from the files, not recorded.")
                }
                Spacer(minLength: 0)
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.deepPurple.opacity(0.45)))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous)
            .strokeBorder(card.column == .waitingOnOwner ? Theme.ledAmber.opacity(0.55) : Theme.lavender.opacity(0.14)))
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(card.title), \(chip.text), \(KanbanLogic.engineerLine(card, now: now))\(card.placementGuessed ? ", placement guessed" : "")")
    }
}

/// A card opened: its brief, its report, its progress file and its session.
private struct KanbanDetail: View {
    var row: KanbanCardRow
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let card = row.card
        let chip = KanbanLogic.chip(for: card)
        let session = KanbanLogic.session(for: card, server: row.server, in: model.rows)
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(card.title).font(.title3.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                    Text("\(card.name) · \(row.server)").font(.caption).foregroundStyle(Theme.textSecondary)
                }
                Spacer()
                Button("Close") { dismiss() }.buttonStyle(.bordered).keyboardShortcut(.cancelAction)
            }
            HStack(spacing: 8) {
                IndicatorChip(text: chip.text, icon: chip.icon, indicator: chip.indicator)
                IndicatorChip(text: KanbanLogic.title(card.column), icon: "rectangle.split.3x1", indicator: Indicator(role: .unlit))
                if let w = card.waitingItem {
                    IndicatorChip(text: "Waiting item \(w)", icon: "hourglass", indicator: Indicator(role: .amber))
                }
            }
            Text(KanbanLogic.engineerLine(card, now: model.now()) + " · " + (card.model ?? "model unknown"))
                .font(.callout).foregroundStyle(Theme.textSecondary)
            if !KanbanLogic.guesses(card).isEmpty {
                Label("Guessed, not recorded: \(KanbanLogic.guesses(card).joined(separator: ", ")).",
                      systemImage: "questionmark.circle").font(.caption).foregroundStyle(Theme.textTertiary)
            }
            GlassPanel {
                VStack(alignment: .leading, spacing: 10) {
                    fileRow("Brief", card.briefFile, guessed: false)
                    fileRow("Report", card.reportFile, guessed: card.reportGuessed)
                    fileRow("Progress", card.progressFile, guessed: card.progressGuessed)
                    HStack(alignment: .top, spacing: 10) {
                        Text("Session").foregroundStyle(Theme.textSecondary).frame(width: 64, alignment: .leading)
                        if let session {
                            VStack(alignment: .leading, spacing: 4) {
                                HStack(spacing: 6) { LED(session.indicator); Text(session.displayName).foregroundStyle(Theme.textPrimary) }
                                Button("Open session") {
                                    model.selectedSessionID = session.id
                                    model.screen = .session
                                    dismiss()
                                }.buttonStyle(.borderedProminent).tint(Theme.lime).foregroundStyle(.black)
                            }
                        } else if let s = card.session {
                            Text("\(s) (not running now)").foregroundStyle(Theme.textSecondary)
                        } else {
                            Text("None recorded").foregroundStyle(Theme.textTertiary)
                        }
                    }
                    if let c = card.commit { fact("Commit", c) }
                    if let e = card.exitCode { fact("Exit code", "\(e)") }
                }
                .font(.callout).frame(maxWidth: .infinity, alignment: .leading)
            }
            if !card.reasons.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Why it is in this column").font(.caption.weight(.semibold)).foregroundStyle(Theme.lavender)
                    ForEach(card.reasons, id: \.self) { Text("· \($0)").font(.caption).foregroundStyle(Theme.textSecondary) }
                }
            }
            if let m = card.malformed { Label(m, systemImage: "exclamationmark.triangle").font(.caption).foregroundStyle(Theme.ledRed) }
            Text("The files stay on \(row.server). Their text opens here once the bridge has a file route.")
                .font(.caption).foregroundStyle(Theme.textTertiary)
            Spacer(minLength: 0)
        }
        .padding(22)
        .frame(width: 560, height: 520)
        .background(Theme.base)
        .preferredColorScheme(.dark)
    }

    private func fileRow(_ label: String, _ path: String?, guessed: Bool) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Text(label).foregroundStyle(Theme.textSecondary).frame(width: 64, alignment: .leading)
            if let path {
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 6) {
                        Image(systemName: "doc.text").font(.caption)
                        Text(KanbanLogic.fileName(path) ?? path).foregroundStyle(Theme.textPrimary)
                        if guessed { Text("guessed").font(.caption2).foregroundStyle(Theme.textTertiary) }
                    }
                    Text(path).font(.system(.caption2, design: .monospaced)).foregroundStyle(Theme.textTertiary)
                        .lineLimit(2).textSelection(.enabled)
                }
            } else {
                Text(label == "Report" ? "Not written yet" : "None yet").foregroundStyle(Theme.textTertiary)
            }
        }
    }

    private func fact(_ k: String, _ v: String) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Text(k).foregroundStyle(Theme.textSecondary).frame(width: 64, alignment: .leading)
            Text(v).foregroundStyle(Theme.textPrimary).textSelection(.enabled)
        }
    }
}

#Preview("Kanban") {
    KanbanView().environment(AppModel.preview()).frame(width: 1400, height: 820)
}

#Preview("Kanban · empty") {
    KanbanView().environment(AppModel()).frame(width: 1000, height: 400)
}
