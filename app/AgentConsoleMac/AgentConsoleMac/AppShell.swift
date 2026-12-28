import SwiftUI

struct AppShell: View {
    @State private var showServers = false
    @Environment(AppModel.self) private var model

    var body: some View {
        VStack(spacing: 0) {
            topBar
            Divider().overlay(Theme.lavender.opacity(0.15))
            model.screen.view
        }
        .background(Theme.base)
        .preferredColorScheme(.dark)
        .sheet(isPresented: $showServers) { ServersView() }
    }

    private var topBar: some View {
        HStack(spacing: 4) {
            ForEach(Screen.primary) { tab($0) }
            Rectangle()
                .fill(Theme.lavender.opacity(0.25))
                .frame(width: 1, height: 18)
                .padding(.horizontal, 8)
            ForEach(Screen.secondary) { tab($0) }
            Spacer()
            Button { showServers = true } label: {
                HStack(spacing: 8) {
                    ServerDot(name: "Mac", state: model.link(named: "Mac").state)
                    ServerDot(name: "Linux", state: model.link(named: "Linux").state)
                }
            }
            .buttonStyle(.plain)
            .help("Show server details")
            .accessibilityHint("Opens the servers sheet")
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
    }

    private func tab(_ screen: Screen) -> some View {
        let selected = model.screen == screen
        return Button { model.screen = screen } label: {
            Text(screen.title)
                .font(.callout.weight(selected ? .semibold : .regular))
                .foregroundStyle(selected ? Theme.lavender : Theme.textSecondary)
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(Capsule().fill(selected ? Theme.deepPurple : .clear))
        }
        .buttonStyle(.plain)
    }
}

#Preview("Shell") {
    AppShell().environment(AppModel.preview()).frame(width: 1100, height: 700)
}
