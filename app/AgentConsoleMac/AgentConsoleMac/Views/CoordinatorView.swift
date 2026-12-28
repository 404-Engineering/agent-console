import SwiftUI
import AgentConsoleKit

/// Coordinator, read-only: its replies from the outbox, where it runs, its tasks and the departments it routes to.
/// The composer and hold-to-talk are shown disabled for now.
struct CoordinatorView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        HStack(alignment: .top, spacing: 20) {
            chat
            VStack(spacing: 14) {
                WhereCoordinatorRuns(location: CoordinatorLogic.location(rows: model.rows))
                CoordinatorTasks(tasks: CoordinatorLogic.tasks(rows: model.rows, waiting: model.waiting, now: model.now()))
                CoordinatorRoutes(routes: CoordinatorLogic.routes(graph: model.graph, rows: model.rows))
                Spacer(minLength: 0)
            }
            .frame(width: 360)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
    }

    private var chat: some View {
        let messages = CoordinatorLogic.chat(model.coordinatorOutbox)
        return VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                Text("Coordinator").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Text("replies, from the coordinator's outbox").font(.callout).foregroundStyle(Theme.textSecondary)
            }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    if messages.isEmpty {
                        GlassPanel {
                            VStack(alignment: .leading, spacing: 6) {
                                HStack(spacing: 6) {
                                    LED(color: .unlit, size: 7); Image(systemName: "tray").font(.caption)
                                    Text("No replies to show").font(.headline)
                                }
                                .foregroundStyle(Theme.textPrimary)
                                Text("The bridge does not serve Coordinator's outbox yet, so the chat is empty here.")
                                    .font(.callout).foregroundStyle(Theme.textSecondary)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                    ForEach(messages) { CoordinatorBubble(message: $0) }
                }
            }
            composer
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    /// Shown, never active: talking to Coordinator needs the write routes.
    private var composer: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 10) {
                TextField("Type to Coordinator", text: .constant(""))
                    .textFieldStyle(.roundedBorder).disabled(true)
                Button { } label: { Label("Hold to talk", systemImage: "mic.fill") }
                    .buttonStyle(.bordered).disabled(true)
                Button("Send to Coordinator") { }.buttonStyle(.borderedProminent).tint(Theme.deepPurple).disabled(true)
            }
            Label("Talking to the coordinator is not available yet.", systemImage: "lock")
                .font(.caption).foregroundStyle(Theme.textTertiary)
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.deepPurple.opacity(0.3)))
    }
}

private struct CoordinatorBubble: View {
    var message: CoordinatorMessage

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 6) {
                LED(color: .green, size: 6)
                Image(systemName: "bubble.left").font(.caption)
                Text("Coordinator, \(CoordinatorLogic.stamp(message.time))").font(.caption.weight(.semibold))
            }
            .foregroundStyle(Theme.lavender)
            Text(message.text).font(.callout).foregroundStyle(Theme.textPrimary).textSelection(.enabled)
        }
        .padding(12)
        .frame(maxWidth: 620, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 14, style: .continuous).fill(Theme.deepPurple.opacity(0.45)))
        .overlay(RoundedRectangle(cornerRadius: 14, style: .continuous).strokeBorder(Theme.lavender.opacity(0.14)))
        .accessibilityElement(children: .combine)
    }
}

private struct WhereCoordinatorRuns: View {
    var location: CoordinatorLocation?

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                Text("Where Coordinator runs").font(.headline).foregroundStyle(Theme.textPrimary)
                if let l = location {
                    HStack(spacing: 6) {
                        IndicatorChip(text: l.stateText, icon: l.icon, indicator: l.indicator)
                        Text("\(l.server) · \(l.paneNote)").font(.callout).foregroundStyle(Theme.textSecondary)
                    }
                } else {
                    IndicatorChip(text: "No pane found", icon: "questionmark.circle", indicator: Indicator(role: .unlit))
                    Text("No session for the coordinator department is listed.").font(.caption).foregroundStyle(Theme.textTertiary)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct CoordinatorTasks: View {
    var tasks: [CoordinatorTask]

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                Text("Her current tasks").font(.headline).foregroundStyle(Theme.textPrimary)
                if tasks.isEmpty { Text("None known.").font(.callout).foregroundStyle(Theme.textTertiary) }
                ForEach(tasks) { t in
                    HStack(alignment: .top, spacing: 8) {
                        LED(t.indicator).padding(.top, 4)
                        Image(systemName: t.icon).font(.caption).padding(.top, 3)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(t.stateText).font(.caption.weight(.semibold)).foregroundStyle(Theme.textSecondary)
                            Text(t.text).font(.callout).foregroundStyle(Theme.textPrimary)
                        }
                    }
                    .accessibilityElement(children: .combine)
                }
                Text("Only what the bridge shows: the coordinator's session state and the questions it raised.")
                    .font(.caption2).foregroundStyle(Theme.textTertiary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct CoordinatorRoutes: View {
    var routes: [CoordinatorRoute]

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                Text("Departments it routes to").font(.headline).foregroundStyle(Theme.textPrimary)
                if routes.isEmpty { Text("No routes in the graph yet.").font(.callout).foregroundStyle(Theme.textTertiary) }
                ForEach(routes) { r in
                    HStack(spacing: 8) {
                        LED(color: r.needsYou ? .amber : (r.sessionCount > 0 ? .green : .unlit), size: 7)
                        Image(systemName: r.needsYou ? "hand.raised.fill" : (r.sessionCount > 0 ? "play.circle" : "moon.zzz")).font(.caption)
                        Text(r.label).font(.callout).foregroundStyle(Theme.textPrimary)
                        if r.guessed { Text("guessed").font(.caption2).foregroundStyle(Theme.textTertiary) }
                        Spacer()
                        Text(r.sessionCount == 0 ? "no session" : "\(r.sessionCount) session\(r.sessionCount == 1 ? "" : "s")")
                            .font(.caption).foregroundStyle(Theme.textSecondary)
                    }
                    .accessibilityElement(children: .combine)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

#Preview("Coordinator") {
    CoordinatorView().environment(AppModel.preview()).frame(width: 1200, height: 800)
}

#Preview("Coordinator · no outbox") {
    CoordinatorView().environment(AppModel()).frame(width: 1000, height: 600)
}
