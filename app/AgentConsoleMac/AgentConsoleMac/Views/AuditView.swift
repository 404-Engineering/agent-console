import SwiftUI
import AppKit
import UniformTypeIdentifiers
import AgentConsoleKit

/// The audit log: filters, the table, and the CSV export of the filtered rows.
struct AuditView: View {
    @Environment(AppModel.self) private var model
    @State private var filters = AuditFilters()
    @State private var table = AuditTable()
    @State private var loading = false
    @State private var failures: [String] = []
    @State private var retryAt: Date?
    @State private var loaded = false
    @State private var exporting = false
    @State private var exportNote: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 12) {
                Text("Audit log").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Text("every input and approval, newest first").font(.callout).foregroundStyle(Theme.textSecondary)
                Spacer()
                VStack(alignment: .trailing, spacing: 2) {
                    Button { Task { await export() } } label: { Label("Export CSV…", systemImage: "square.and.arrow.up") }
                        .buttonStyle(.bordered).disabled(exporting || servers.isEmpty)
                    Text(exportNote ?? "the filtered rows, masked as the bridge masks them; the export is logged")
                        .font(.caption2).foregroundStyle(Theme.textTertiary)
                }
            }
            filterRow
            if let retryAt { RetryCountdown(until: retryAt) }
            ForEach(failures, id: \.self) {
                Label($0, systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(Theme.textSecondary)
            }
            tableView
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
        .task { if !loaded { loaded = true; await load() } }
    }

    private var servers: [String] { model.reads.servers() }
    private var departments: [String] {
        (model.graph?.nodes.filter { $0.kind == .department }.compactMap(\.departmentId) ?? []).sorted()
    }

    private var filterRow: some View {
        HStack(spacing: 14) {
            Picker("Device", selection: $filters.device) {
                Text("All devices").tag(String?.none)
                ForEach(table.devices, id: \.self) { Text($0).tag(String?.some($0)) }
            }.frame(width: 190)
            Picker("Server", selection: $filters.server) {
                Text("All servers").tag(String?.none)
                ForEach(servers, id: \.self) { Text($0).tag(String?.some($0)) }
            }.frame(width: 170)
            Picker("Department", selection: $filters.department) {
                Text("All departments").tag(String?.none)
                ForEach(departments, id: \.self) { Text($0).tag(String?.some($0)) }
            }.frame(width: 220)
            Picker("Action", selection: $filters.action) {
                Text("All actions").tag(String?.none)
                ForEach(table.actions, id: \.self) { Text($0).tag(String?.some($0)) }
            }.frame(width: 190)
            Picker("Tier", selection: $filters.tier) {
                Text("All tiers").tag(String?.none)
                ForEach(AuditLogic.tiers, id: \.self) { Text("Tier \($0)").tag(String?.some($0)) }
            }.frame(width: 150)
            Picker("Date", selection: $filters.range) {
                ForEach(AuditRange.allCases) { Text($0.title).tag($0) }
            }.frame(width: 170)
            Button("Apply") { Task { await load() } }.buttonStyle(.bordered).disabled(loading || waiting)
            Spacer()
        }
        .foregroundStyle(Theme.textSecondary)
    }

    private var waiting: Bool { retryAt.map { $0 > Date() } ?? false }

    private var tableView: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("\(table.lines.count) rows").font(.callout).foregroundStyle(Theme.textPrimary)
                    if table.malformedSkipped > 0 {
                        Text("\(table.malformedSkipped) damaged lines skipped").font(.caption).foregroundStyle(Theme.textTertiary)
                    }
                    Spacer()
                }
                if table.lines.isEmpty {
                    Text(loading ? "Loading..." : (model.allNotConfigured && !model.isPreview ? "No server configured."
                                                                                          : "No rows match."))
                        .foregroundStyle(Theme.textSecondary)
                }
                ScrollView([.vertical, .horizontal]) {
                    Grid(alignment: .leading, horizontalSpacing: 16, verticalSpacing: 8) {
                        GridRow {
                            ForEach(["Time", "Device", "Server", "Session", "Action", "Tier", "Text or keys sent", "Result"], id: \.self) {
                                Text($0).font(.caption.weight(.semibold)).foregroundStyle(Theme.textSecondary)
                            }
                        }
                        Divider().gridCellUnsizedAxes(.horizontal)
                        ForEach(table.lines) { l in
                            GridRow {
                                Text(l.timeText).monospacedDigit()
                                Text(l.device)
                                Text(l.serverText)
                                Text(l.session).lineLimit(1)
                                Text(l.action)
                                Text(l.tier)
                                Text(l.text).font(.system(.callout, design: .monospaced)).lineLimit(1)
                                    .frame(maxWidth: 360, alignment: .leading)
                                IndicatorChip(text: l.result, icon: l.resultIcon, indicator: l.resultIndicator)
                            }
                            .font(.callout).foregroundStyle(Theme.textPrimary)
                            .accessibilityElement(children: .combine)
                        }
                    }
                    if table.hasMore {
                        Button("Load more") { Task { await load(more: true) } }
                            .buttonStyle(.bordered).disabled(loading || waiting).padding(.top, 8)
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
    }

    private func load(more: Bool = false) async {
        loading = true
        defer { loading = false }
        failures = []
        let reads = model.reads
        let targets = more ? table.cursors.keys.sorted() : servers.filter { filters.server == nil || $0 == filters.server }
        var pages: [(server: String, page: AuditPage)] = []
        var wait: TimeInterval = 0
        for s in targets {
            // The server filter is applied by choosing which servers to ask, so it is not sent as a name.
            var f = filters; f.server = nil
            let q = AuditLogic.filter(f, now: model.now(), cursor: more ? table.cursors[s] : nil)
            do { pages.append((s, try await reads.audit(s, q))) }
            catch {
                let fail = ReadFailure.from(error)
                if case .rateLimited(let sec) = fail { wait = max(wait, Double(sec)) }
                failures.append("\(s): \(fail.text)")
            }
        }
        if wait > 0 { retryAt = Date().addingTimeInterval(wait) }
        if !pages.isEmpty || !more { table = AuditLogic.merge(pages, into: more ? table : AuditTable()) }
    }

    /// Asks each chosen bridge for the filtered rows (`/v1/audit/export`, logged on the bridge), lays
    /// them out as the bridge's CSV, and saves them where Owner picks. A tier 0 read: no gate.
    private func export() async {
        exporting = true
        defer { exporting = false }
        exportNote = nil
        let writes = model.writes
        let targets = servers.filter { filters.server == nil || $0 == filters.server }
        let q = AuditExportLogic.exportFilter(filters, now: model.now())
        var rows: [AuditRow] = []
        var problems: [String] = []
        var truncated = false
        for s in targets {
            do {
                let e = try await writes.auditExport(s, q)
                rows += e.rows ?? []
                truncated = truncated || e.truncated
            } catch {
                problems.append("\(s): \(ReadFailure.from(error).text)")
            }
        }
        failures = problems
        if rows.isEmpty && !problems.isEmpty { exportNote = "Nothing exported."; return }
        let csv = AuditExportLogic.csv(rows)
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.commaSeparatedText]
        panel.nameFieldStringValue = AuditExportLogic.filename(now: Date())
        panel.canCreateDirectories = true
        guard panel.runModal() == .OK, let url = panel.url else { exportNote = "Export cancelled."; return }
        do {
            try Data(csv.utf8).write(to: url, options: .atomic)
            exportNote = "Saved \(rows.count) rows" + (truncated ? " (cut at 10 000 per server)" : "") + "."
        } catch {
            exportNote = "Could not save: \(error.localizedDescription)"
        }
    }
}

#Preview("Audit") {
    AuditView().environment(AppModel.preview()).frame(width: 1400, height: 800)
}

#Preview("Audit · empty") {
    AuditView().environment(AppModel()).frame(width: 1000, height: 400)
}
