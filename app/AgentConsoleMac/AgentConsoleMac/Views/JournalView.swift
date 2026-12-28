import SwiftUI
import AgentConsoleKit

/// The daily digest: a list of days, and each day's page. Read-only.
struct JournalView: View {
    @Environment(AppModel.self) private var model
    @State private var lists: [String: JournalList] = [:]
    @State private var selected: String?
    @State private var pages: [String: JournalPageData] = [:]
    @State private var pageServer: String?
    @State private var failure: String?
    @State private var loadingPage = false

    var body: some View {
        let merged = JournalLogic.mergeDays(Array(lists.values))
        HStack(alignment: .top, spacing: 20) {
            dayList(merged)
            page(today: merged.today)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
        .task { await loadList() }
        .onChange(of: selected) { _, _ in Task { await loadPage() } }
    }

    // MARK: Days

    private func dayList(_ merged: (today: String?, days: [String])) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Journal").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
            Text("a daily digest").font(.callout).foregroundStyle(Theme.textSecondary)
            if let failure {
                Label(failure, systemImage: "exclamationmark.triangle").font(.caption).foregroundStyle(Theme.textSecondary)
            }
            Text("Dates").font(.caption.weight(.semibold)).foregroundStyle(Theme.lavender).padding(.top, 4)
            ScrollView {
                LazyVStack(spacing: 6) {
                    if merged.days.isEmpty {
                        Text(model.allNotConfigured && !model.isPreview ? "No server configured." : "No days yet.")
                            .font(.callout).foregroundStyle(Theme.textTertiary).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    ForEach(merged.days, id: \.self) { day in
                        let isToday = day == merged.today
                        Button { selected = day } label: {
                            HStack(spacing: 8) {
                                LED(color: isToday ? .green : .white, size: 7)
                                Image(systemName: isToday ? "pencil.and.list.clipboard" : "doc.text").font(.caption)
                                VStack(alignment: .leading, spacing: 1) {
                                    Text(JournalLogic.dayLabel(day)).font(.callout.weight(selected == day ? .semibold : .regular))
                                    Text(isToday ? "Today, builds until 23:55" : "Ready").font(.caption2)
                                        .foregroundStyle(Theme.textSecondary)
                                }
                                Spacer(minLength: 0)
                            }
                            .foregroundStyle(Theme.textPrimary)
                            .padding(.horizontal, 10).padding(.vertical, 7)
                            .background(RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .fill(selected == day ? Theme.deepPurple : Theme.deepPurple.opacity(0.25)))
                            .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .strokeBorder(selected == day ? Theme.lavender.opacity(0.5) : .clear))
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel("\(JournalLogic.dayLabel(day)), \(isToday ? "today" : "ready")")
                    }
                }
            }
        }
        .frame(width: 240)
    }

    // MARK: Page

    @ViewBuilder
    private func page(today: String?) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            let servers = lists.filter { $0.value.days.contains(selected ?? "") }.keys.sorted()
            if let selected {
                HStack(spacing: 12) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Journal · \(JournalLogic.dayLabel(selected))").font(.title2.weight(.semibold))
                            .foregroundStyle(Theme.textPrimary)
                        if let p = currentPage {
                            Text("\(JournalLogic.readTime(words: p.wordCount)) to read · built by the bridge from the audit log, fire records, reports and spawns")
                                .font(.caption).foregroundStyle(Theme.textSecondary)
                        }
                    }
                    Spacer()
                    if servers.count > 1 {
                        Picker("Server", selection: Binding(get: { pageServer ?? servers[0] },
                                                            set: { pageServer = $0 })) {
                            ForEach(servers, id: \.self) { Text($0).tag($0) }
                        }
                        .pickerStyle(.segmented).frame(width: 150)
                    }
                    VStack(alignment: .trailing, spacing: 2) {
                        Button { } label: { Label("Read aloud by Coordinator", systemImage: "speaker.wave.2") }
                            .buttonStyle(.bordered).disabled(true)
                        Text("comes with Coordinator's move").font(.caption2).foregroundStyle(Theme.textTertiary)
                    }
                }
                if let p = currentPage {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 12) {
                            ForEach(p.sections) { JournalSectionCard(section: $0) }
                        }
                    }
                } else if loadingPage {
                    ProgressView().frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    Text("This page could not be loaded.").foregroundStyle(Theme.textSecondary)
                }
            } else {
                GlassPanel {
                    Text("Pick a day on the left.").foregroundStyle(Theme.textSecondary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
            }
            Spacer(minLength: 0)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var currentPage: JournalPageData? {
        guard let selected else { return nil }
        let server = pageServer ?? lists.filter { $0.value.days.contains(selected) }.keys.sorted().first
        return server.flatMap { pages["\($0)/\(selected)"] }
    }

    // MARK: Loading

    private func loadList() async {
        let reads = model.reads
        var found: [String: JournalList] = [:]
        var failures: [String] = []
        for s in reads.servers() {
            do { found[s] = try await reads.journalList(s) }
            catch { failures.append("\(s): \(ReadFailure.from(error).text)") }
        }
        lists = found
        failure = failures.isEmpty ? nil : failures.joined(separator: " ")
        let merged = JournalLogic.mergeDays(Array(found.values))
        if selected == nil { selected = merged.today ?? merged.days.first }
    }

    private func loadPage() async {
        guard let day = selected else { return }
        pageServer = nil
        loadingPage = true
        defer { loadingPage = false }
        let reads = model.reads
        for (server, list) in lists where list.days.contains(day) {
            if pages["\(server)/\(day)"] != nil && day != list.today { continue }
            do {
                let d = try await reads.journalDay(server, day)
                pages["\(server)/\(day)"] = JournalLogic.parse(d.markdown)
            } catch {
                failure = "\(server): \(ReadFailure.from(error).text)"
            }
        }
    }
}

private struct JournalSectionCard: View {
    var section: JournalSectionData

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    LED(color: .unlit, size: 6)
                    Image(systemName: section.icon).font(.caption)
                    Text(section.title).font(.headline)
                }
                .foregroundStyle(Theme.textPrimary)
                if section.isEmpty {
                    Text(section.items[0].text).font(.callout).foregroundStyle(Theme.textTertiary)
                } else {
                    ForEach(section.items) { item in
                        HStack(alignment: .firstTextBaseline, spacing: 10) {
                            if let label = item.label {
                                Text(label).font(.callout.weight(.semibold)).foregroundStyle(Theme.lavender)
                                    .frame(width: 130, alignment: .leading)
                            }
                            Text(item.text).font(.callout).foregroundStyle(Theme.textPrimary)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

#Preview("Journal") {
    JournalView().environment(AppModel.preview()).frame(width: 1200, height: 800)
}

#Preview("Journal · empty") {
    JournalView().environment(AppModel()).frame(width: 900, height: 400)
}
