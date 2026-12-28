import SwiftUI
import AgentConsoleKit

/// A line that counts down a wait the bridge asked for (Retry-After). Disappears at zero.
struct RetryCountdown: View {
    var until: Date
    var body: some View {
        TimelineView(.periodic(from: .now, by: 1)) { ctx in
            let left = Int(until.timeIntervalSince(ctx.date).rounded(.up))
            if left > 0 {
                HStack(spacing: 6) {
                    LED(color: .amber, size: 7)
                    Image(systemName: "timer").font(.caption)
                    Text("Too many requests. Try again in \(left) s.").font(.callout)
                }
                .foregroundStyle(Theme.textPrimary)
                .accessibilityElement(children: .combine)
            }
        }
    }
}

/// Transcript search across the servers' indexes. Read-only; opening a transcript goes through the logged route.
struct SearchView: View {
    @Environment(AppModel.self) private var model
    @State private var filters = SearchFilters()
    @State private var results: SearchResults?
    @State private var searched: SearchFilters?
    @State private var loading = false
    @State private var failures: [String] = []
    @State private var retryAt: Date?
    @State private var opened: OpenTranscript?

    /// For previews and screenshots: search for this text as soon as the screen appears.
    var autoSearch: String?

    struct OpenTranscript: Identifiable { var server: String; var sessionId: String; var id: String { "\(server)/\(sessionId)" } }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 12) {
                Text("Transcript search").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Text("transcripts of every session, read-only").font(.callout).foregroundStyle(Theme.textSecondary)
            }
            queryRow
            filterRow
            if let retryAt { RetryCountdown(until: retryAt) }
            ForEach(failures, id: \.self) {
                Label($0, systemImage: "exclamationmark.triangle").font(.callout).foregroundStyle(Theme.textSecondary)
            }
            resultsList
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .background(Theme.base)
        .sheet(item: $opened) { TranscriptSheet(server: $0.server, sessionId: $0.sessionId) }
        .task {
            if let autoSearch, results == nil { filters.text = autoSearch; await run() }
        }
    }

    private var queryRow: some View {
        HStack(spacing: 10) {
            Image(systemName: "magnifyingglass").foregroundStyle(Theme.textSecondary)
            TextField("Search transcripts (words only; every word must match)", text: $filters.text)
                .textFieldStyle(.plain).font(.title3).foregroundStyle(Theme.textPrimary)
                .onSubmit { Task { await run() } }
            Button("Search") { Task { await run() } }
                .buttonStyle(.borderedProminent).tint(Theme.lime).foregroundStyle(.black)
                .disabled(filters.text.trimmingCharacters(in: .whitespaces).isEmpty || loading || waiting)
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.deepPurple.opacity(0.45)))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Theme.lavender.opacity(0.25)))
    }

    private var waiting: Bool { retryAt.map { $0 > Date() } ?? false }

    private var departments: [(id: String, label: String)] {
        let nodes = model.graph?.nodes.filter { $0.kind == .department } ?? []
        return nodes.compactMap { n in n.departmentId.map { ($0, n.label) } }.sorted { $0.label < $1.label }
    }

    private var filterRow: some View {
        HStack(spacing: 16) {
            Picker("Department", selection: $filters.department) {
                Text("All departments").tag(String?.none)
                ForEach(departments, id: \.id) { Text($0.label).tag(String?.some($0.id)) }
            }.frame(width: 230)
            Picker("Server", selection: $filters.server) {
                Text("All servers").tag(String?.none)
                ForEach(model.reads.servers(), id: \.self) { Text($0).tag(String?.some($0)) }
            }.frame(width: 170)
            Picker("Date", selection: $filters.range) {
                ForEach(SearchRange.allCases) { Text($0.title).tag($0) }
            }.frame(width: 200)
            Toggle("Include finished sessions", isOn: $filters.includeFinished).toggleStyle(.checkbox)
                .foregroundStyle(Theme.textPrimary)
            Spacer()
        }
        .foregroundStyle(Theme.textSecondary)
    }

    @ViewBuilder private var resultsList: some View {
        if let results {
            let shown = SearchLogic.apply(includeFinished: filters.includeFinished, to: results.hits, rows: model.rows)
            let terms = SearchLogic.terms(searched?.text ?? filters.text)
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 10) {
                    if !SearchLogic.hideEmptyNote(rateLimited: waiting, hits: results.hits.count) {
                        Text(SearchLogic.summary(results)).font(.callout).foregroundStyle(Theme.textPrimary)
                    }
                    if shown.count != results.hits.count {
                        Text("\(results.hits.count - shown.count) finished hidden by the filter")
                            .font(.caption).foregroundStyle(Theme.textTertiary)
                    }
                    Spacer()
                    Text(indexNote(results)).font(.caption).foregroundStyle(Theme.textTertiary)
                }
                if let note = SearchLogic.hiddenNote(results) {
                    IndicatorChip(text: note, icon: "eye.slash", indicator: Indicator(role: .white))
                }
                if shown.isEmpty && !SearchLogic.hideEmptyNote(rateLimited: waiting, hits: results.hits.count) {
                    GlassPanel { Text("Nothing matched.").foregroundStyle(Theme.textSecondary)
                        .frame(maxWidth: .infinity, alignment: .leading) }
                }
                ScrollView {
                    LazyVStack(spacing: 8) {
                        ForEach(shown) { row in
                            Button { opened = OpenTranscript(server: row.server, sessionId: row.hit.sessionId) } label: {
                                SearchHitCard(row: row, terms: terms,
                                              chip: SearchLogic.chip(for: row.hit, server: row.server, in: model.rows))
                            }.buttonStyle(.plain)
                        }
                        if results.hasMore {
                            Button("Load more") { Task { await run(more: true) } }
                                .buttonStyle(.bordered).disabled(loading || waiting)
                        }
                    }
                }
            }
        } else {
            GlassPanel {
                Text(loading ? "Searching..." : "Type words and press Search. The query text is never stored by the bridge.")
                    .foregroundStyle(Theme.textSecondary).frame(maxWidth: .infinity, alignment: .leading)
            }
            Spacer(minLength: 0)
        }
    }

    private func indexNote(_ r: SearchResults) -> String {
        r.indexedAt.sorted { $0.key < $1.key }.map { "\($0.key) index updated \(String($0.value.dropFirst(11).prefix(5)))" }
            .joined(separator: " · ")
    }

    private func run(more: Bool = false) async {
        loading = true
        defer { loading = false }
        failures = []
        let reads = model.reads
        let f = more ? (searched ?? filters) : filters
        let servers = more ? Array(results?.cursors.keys.sorted() ?? [])
                           : reads.servers().filter { f.server == nil || $0 == f.server }
        var pages: [(server: String, page: SearchResponse)] = []
        var wait: TimeInterval = 0
        for s in servers {
            let cursor = more ? results?.cursors[s] : nil
            do { pages.append((s, try await reads.search(s, SearchLogic.query(f, now: model.now(), cursor: cursor)))) }
            catch {
                let fail = ReadFailure.from(error)
                if case .rateLimited(let sec) = fail { wait = max(wait, Double(sec)) }
                failures.append("\(s): \(fail.text)")
            }
        }
        if wait > 0 { retryAt = Date().addingTimeInterval(wait); failures = failures.filter { !$0.contains("Try again in") } }
        if !pages.isEmpty || !more {
            var base = more ? (results ?? SearchResults()) : SearchResults()
            if more { for p in pages { base.cursors[p.server] = nil } }
            results = SearchLogic.merge(pages, into: base)
            searched = f
        }
    }
}

private struct SearchHitCard: View {
    var row: SearchHitRow
    var terms: [String]
    var chip: SearchLogic.StateChip

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(row.hit.department ?? "no department").font(.callout.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                Text("\(row.server) · \(row.hit.role.wire)\(row.hit.subagent ? " · sub-agent" : "")")
                    .font(.caption).foregroundStyle(Theme.textSecondary)
                Text(Self.time(row.hit.ts)).font(.caption).foregroundStyle(Theme.textSecondary)
                Spacer()
                IndicatorChip(text: chip.text, icon: chip.icon, indicator: chip.indicator)
            }
            highlighted.font(.callout).foregroundStyle(Theme.textSecondary).lineLimit(3).multilineTextAlignment(.leading)
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12, style: .continuous).fill(Theme.deepPurple.opacity(0.35)))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Theme.lavender.opacity(0.14)))
        .accessibilityElement(children: .combine)
        .accessibilityHint("Opens the transcript")
    }

    /// The snippet with each match bold and bright. The run count varies per snippet, so the runs are
    /// joined as an AttributedString (Text values can't be joined with `+` any more).
    private var highlighted: Text {
        var out = AttributedString()
        for run in SearchLogic.highlight(row.hit.snippet, terms: terms) {
            var piece = AttributedString(run.text)
            if run.match {
                piece.font = Font.callout.bold()
                piece.foregroundColor = Theme.textPrimary
            }
            out += piece
        }
        return Text(out)
    }

    static func time(_ ts: Double) -> String {
        let f = DateFormatter(); f.dateFormat = "EEE d MMM HH:mm"
        return f.string(from: Date(timeIntervalSince1970: ts))
    }
}

// MARK: Transcript

/// One transcript, opened through the logged route (every open and every page is an audit line).
struct TranscriptSheet: View {
    var server: String
    var sessionId: String
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    @State private var state: TranscriptState
    @State private var failure: ReadFailure?
    @State private var retryAt: Date?
    @State private var loading = false

    init(server: String, sessionId: String) {
        self.server = server; self.sessionId = sessionId
        _state = State(initialValue: TranscriptState(server: server, sessionId: sessionId))
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("Transcript").font(.title3.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                    Text("\(server) · \(state.department ?? "no department") · \(String(sessionId.prefix(13)))")
                        .font(.caption).foregroundStyle(Theme.textSecondary)
                }
                Spacer()
                Button("Close") { dismiss() }.buttonStyle(.bordered).keyboardShortcut(.cancelAction)
            }
            Label("Opening a transcript is written to the audit log. Pages: 10 a minute.", systemImage: "list.bullet.rectangle")
                .font(.caption).foregroundStyle(Theme.textTertiary)
            if let retryAt { RetryCountdown(until: retryAt) }
            content(for: failure)
        }
        .padding(22)
        .frame(width: 720, height: 640)
        .background(Theme.base)
        .preferredColorScheme(.dark)
        .task { if !state.opened && failure == nil { await load(.first) } }
    }

    @ViewBuilder private func content(for failure: ReadFailure?) -> some View {
        if case .olderThanRetention(let days)? = failure {
            GlassPanel {
                HStack(spacing: 12) {
                    Image(systemName: "clock.arrow.circlepath").font(.title2).foregroundStyle(Theme.textTertiary)
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 6) { LED(color: .unlit, size: 7); Image(systemName: "archivebox").font(.caption)
                            Text("Older than \(days) days").font(.headline) }
                            .foregroundStyle(Theme.textPrimary)
                        Text("The bridge keeps transcripts for \(days) days, so this one is no longer available.")
                            .font(.callout).foregroundStyle(Theme.textSecondary)
                    }
                    Spacer()
                }
            }
            Spacer(minLength: 0)
        } else if let failure, !state.opened {
            Label(failure.text, systemImage: "exclamationmark.triangle").foregroundStyle(Theme.textSecondary)
            if case .rateLimited = failure {} else { Button("Try again") { Task { await load(.first) } }.buttonStyle(.bordered) }
            Spacer(minLength: 0)
        } else if !state.opened {
            ProgressView().frame(maxWidth: .infinity)
            Spacer(minLength: 0)
        } else {
            pageControls
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 10) {
                    if state.olderCursor != nil {
                        Button("Load older messages") { Task { await load(.older) } }
                            .buttonStyle(.bordered).disabled(loading || waiting)
                    } else {
                        Text(state.olderCut > 0 ? "Start of the kept window: \(state.olderCut) older messages are past the retention limit."
                                                : "Start of the transcript.")
                            .font(.caption).foregroundStyle(Theme.textTertiary)
                    }
                    ForEach(Array(state.messages.enumerated()), id: \.offset) { _, m in MessageRow(message: m) }
                    if state.messages.isEmpty { Text("No messages in this page.").foregroundStyle(Theme.textSecondary) }
                    Button("Check for newer messages") { Task { await load(.newer) } }
                        .buttonStyle(.bordered).disabled(loading || waiting || state.newerCursor == nil)
                }
            }
        }
    }

    private var waiting: Bool { retryAt.map { $0 > Date() } ?? false }

    private var pageControls: some View {
        HStack(spacing: 10) {
            Text("\(state.messages.count) messages loaded").font(.caption).foregroundStyle(Theme.textSecondary)
            if state.hiddenLines > 0 {
                IndicatorChip(text: "\(state.hiddenLines) lines hidden", icon: "eye.slash", indicator: Indicator(role: .white))
            }
            if state.partial {
                Text("Page ended early; load more to continue.").font(.caption).foregroundStyle(Theme.textTertiary)
            }
            if state.skippedSubagentFiles > 0 {
                Text("\(state.skippedSubagentFiles) sub-agent files skipped").font(.caption).foregroundStyle(Theme.textTertiary)
            }
        }
    }

    private enum Page { case first, older, newer }

    private func load(_ page: Page) async {
        loading = true
        defer { loading = false }
        let reads = model.reads
        do {
            switch page {
            case .first:
                state.applyFirst(try await reads.transcript(server, sessionId, nil, nil, 200))
            case .older:
                guard let c = state.olderCursor else { return }
                state.applyOlder(try await reads.transcript(server, sessionId, c, nil, 200))
            case .newer:
                guard let c = state.newerCursor else { return }
                state.applyNewer(try await reads.transcript(server, sessionId, nil, c, 200))
            }
            failure = nil
        } catch {
            let f = ReadFailure.from(error)
            if case .rateLimited(let s) = f { retryAt = Date().addingTimeInterval(Double(s)) }
            if state.opened, case .rateLimited = f { failure = nil } else { failure = f }
        }
    }
}

private struct MessageRow: View {
    var message: TranscriptMessage

    var body: some View {
        let user = message.role == .user
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                IndicatorChip(text: user ? "Owner" : "Agent", icon: user ? "person" : "sparkles",
                              indicator: Indicator(role: user ? .white : .green))
                if message.subagent { Text("sub-agent").font(.caption2).foregroundStyle(Theme.textTertiary) }
                Text(Self.time(message.ts)).font(.caption).foregroundStyle(Theme.textSecondary)
            }
            Text(message.text).font(.callout).foregroundStyle(Theme.textPrimary).textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(Theme.deepPurple.opacity(user ? 0.5 : 0.25)))
    }

    static func time(_ ts: Double) -> String {
        let f = DateFormatter(); f.dateFormat = "d MMM HH:mm"
        return f.string(from: Date(timeIntervalSince1970: ts))
    }
}

#Preview("Search") {
    SearchView(autoSearch: "bridge whois").environment(AppModel.preview()).frame(width: 1200, height: 800)
}

#Preview("Search · rate limited") {
    let m = AppModel.preview()
    m.readsOverride = .preview(.rateLimited)
    return SearchView(autoSearch: "bridge whois").environment(m).frame(width: 1200, height: 500)
}

#Preview("Transcript") {
    TranscriptSheet(server: "Linux", sessionId: "aaaaaaaa-1111-2222-3333-444444444444")
        .environment(AppModel.preview())
}

#Preview("Transcript · older than 90 days") {
    let m = AppModel.preview()
    m.readsOverride = .preview(.olderThanRetention)
    return TranscriptSheet(server: "Linux", sessionId: "aaaaaaaa-1111-2222-3333-444444444444").environment(m)
}

#Preview("Search · empty") {
    SearchView().environment(AppModel()).frame(width: 900, height: 400)
}
