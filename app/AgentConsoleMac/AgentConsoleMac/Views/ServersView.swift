import SwiftUI
import AgentConsoleKit

/// A sheet opened from the Mac and Linux dots: each server's health, version, read-only flag,
/// last contact and peer status.
struct ServersView: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text("Servers").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Spacer()
                Button("Close") { dismiss() }.buttonStyle(.bordered).keyboardShortcut(.cancelAction)
            }
            if model.links.isEmpty {
                Text("No servers in the config.").foregroundStyle(Theme.textSecondary)
            }
            HStack(alignment: .top, spacing: 14) {
                ForEach(model.links) { link in ServerCard(detail: model.detail(named: link.name), now: model.now()) }
            }
        }
        .padding(24)
        .frame(minWidth: 640)
        .background(Theme.base)
        .preferredColorScheme(.dark)
    }
}

private struct ServerCard: View {
    var detail: ServerDetail
    var now: Date

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    LED(detail.healthIndicator, size: 10)
                    Text(detail.name).font(.headline).foregroundStyle(Theme.textPrimary)
                    Spacer()
                    Text(detail.link.label).font(.caption).foregroundStyle(Theme.textSecondary)
                }
                field("Health", detail.healthText, icon: detail.healthOK == true ? "checkmark.circle" : "exclamationmark.circle")
                field("Version", detail.version ?? "unknown", icon: "number")
                field("Mode", detail.readOnlyText, icon: detail.readOnly == false ? "pencil" : "lock")
                field("Last contact", contact, icon: "clock")
                Divider().overlay(Theme.lavender.opacity(0.15))
                Text("Peers").font(.caption.weight(.semibold)).foregroundStyle(Theme.textSecondary)
                if detail.peers.isEmpty { Text("No peer data.").font(.caption).foregroundStyle(Theme.textTertiary) }
                ForEach(Array(detail.peers.enumerated()), id: \.offset) { _, p in
                    HStack(spacing: 6) {
                        LED(ServerDetail.peerIndicator(p.status), size: 7)
                        Image(systemName: "point.3.connected.trianglepath.dotted").font(.caption)
                        Text("\(p.serverId): \(ServerDetail.peerText(p.status))").font(.callout)
                    }
                    .foregroundStyle(Theme.textPrimary)
                    .accessibilityElement(children: .combine)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(maxWidth: .infinity)
        .opacity(detail.link == .notConfigured ? 0.6 : 1)
    }

    private var contact: String {
        guard let t = detail.lastContact else { return "never" }
        return UsageLogic.ageText(max(0, now.timeIntervalSince(t)))
    }

    private func field(_ k: String, _ v: String, icon: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: icon).font(.caption).foregroundStyle(Theme.textSecondary).frame(width: 16)
            Text(k).foregroundStyle(Theme.textSecondary).frame(width: 92, alignment: .leading)
            Text(v).foregroundStyle(Theme.textPrimary)
        }
        .font(.callout)
        .accessibilityElement(children: .combine)
    }
}

#Preview("Servers") {
    ServersView().environment(AppModel.preview()).frame(width: 720, height: 460)
}

#Preview("Servers · not configured") {
    ServersView().environment(AppModel()).frame(width: 720, height: 460)
}
