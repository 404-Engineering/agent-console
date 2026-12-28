import SwiftUI

enum Screen: String, CaseIterable, Identifiable {
    case overview, map, session, waiting, jobs, usage, coordinator
    case kanban, journal, search, audit

    var id: String { rawValue }

    var title: String { rawValue.capitalized }

    /// Items after the thin divider.
    var isSecondary: Bool {
        switch self {
        case .kanban, .journal, .search, .audit: true
        default: false
        }
    }

    var builtIn: String {
        switch self {
        case .overview, .map, .session, .waiting, .jobs, .usage: "MB2"
        default: "MB3"
        }
    }

    static var primary: [Screen] { allCases.filter { !$0.isSecondary } }
    static var secondary: [Screen] { allCases.filter(\.isSecondary) }
}

struct PlaceholderScreen: View {
    var screen: Screen

    var body: some View {
        VStack(spacing: 16) {
            GlassPanel {
                VStack(alignment: .leading, spacing: 10) {
                    Text(screen.title)
                        .font(.largeTitle.weight(.semibold))
                        .foregroundStyle(Theme.textPrimary)
                    Text("Built in \(screen.builtIn)")
                        .foregroundStyle(Theme.textSecondary)
                    StatusPill(text: "Placeholder", icon: "hammer", led: .unlit)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            Spacer()
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Theme.base)
    }
}


extension Screen {
    @ViewBuilder var view: some View {
        switch self {
        case .overview: OverviewView()
        case .map: MapView()
        case .session: SessionView()
        case .waiting: WaitingView()
        case .jobs: JobsView()
        case .usage: UsageView()
        case .coordinator: CoordinatorView()
        case .kanban: KanbanView()
        case .journal: JournalView()
        case .search: SearchView()
        case .audit: AuditView()
        }
    }
}

#Preview("Session") { SessionView() }
