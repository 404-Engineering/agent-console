import Foundation
import AgentConsoleKit

// Pure logic for the Search screen and the transcript viewer.

nonisolated enum SearchRange: String, CaseIterable, Identifiable, Sendable {
    case any, last7, last30, last90
    var id: String { rawValue }
    var title: String {
        switch self {
        case .any: "Any time"
        case .last7: "Last 7 days"
        case .last30: "Last 30 days"
        case .last90: "Last 90 days"
        }
    }
    var days: Int? {
        switch self {
        case .any: nil
        case .last7: 7
        case .last30: 30
        case .last90: 90
        }
    }
}

nonisolated struct SearchFilters: Equatable, Sendable {
    var text = ""
    /// A department id, or nil for all.
    var department: String?
    /// A server name, or nil for all servers.
    var server: String?
    var range: SearchRange = .any
    /// Off hides hits from sessions that are no longer running.
    var includeFinished = true
}

nonisolated struct SearchHitRow: Identifiable, Equatable, Sendable {
    var server: String
    var hit: SearchHit
    var id: String { "\(server)/\(hit.sessionId)/\(hit.ts)/\(hit.role.wire)" }
}

nonisolated struct SearchResults: Equatable, Sendable {
    var hits: [SearchHitRow] = []
    var hidden = 0
    var total = 0
    var perServer: [String: Int] = [:]
    /// The next cursor for each server that has more.
    var cursors: [String: String] = [:]
    var indexedAt: [String: String] = [:]

    var hasMore: Bool { !cursors.isEmpty }
}

nonisolated enum SearchLogic {
    /// The query the bridge gets: words only, a date-only `from`, and no `to` (open to now).
    static func query(_ f: SearchFilters, now: Date, cursor: String? = nil, calendar: Calendar = .current) -> SearchQuery {
        var from: String?
        if let days = f.range.days, let d = calendar.date(byAdding: .day, value: -days, to: now) {
            let fm = DateFormatter()
            fm.calendar = calendar; fm.timeZone = calendar.timeZone
            fm.locale = Locale(identifier: "en_US_POSIX"); fm.dateFormat = "yyyy-MM-dd"
            from = fm.string(from: d)
        }
        return SearchQuery(q: f.text.trimmingCharacters(in: .whitespacesAndNewlines),
                           department: f.department, from: from, cursor: cursor, limit: 20)
    }

    /// The words the bridge matches on: at most 12, split on spaces.
    static func terms(_ text: String) -> [String] {
        Array(text.split(whereSeparator: { $0.isWhitespace }).prefix(12)).map(String.init)
    }

    /// Joins one page per server into the results, newest first. `appending` keeps the earlier hits.
    static func merge(_ pages: [(server: String, page: SearchResponse)], into old: SearchResults = SearchResults()) -> SearchResults {
        var r = old
        for (server, page) in pages {
            r.hits += page.hits.map { SearchHitRow(server: server, hit: $0) }
            r.hidden += page.hidden
            r.total += page.total
            r.perServer[server, default: 0] += page.hits.count
            if let c = page.nextCursor { r.cursors[server] = c } else { r.cursors[server] = nil }
            if let i = page.indexedAt { r.indexedAt[server] = i }
        }
        r.hits.sort { $0.hit.ts > $1.hit.ts }
        return r
    }

    /// While a 429 wait runs and nothing came back, "0 results" and "Nothing matched." would be
    /// misleading (the search didn't run), so both are hidden; the countdown says what happened.
    static func hideEmptyNote(rateLimited: Bool, hits: Int) -> Bool {
        rateLimited && hits == 0
    }

    /// "6 results · Mac 4 · Linux 2".
    static func summary(_ r: SearchResults) -> String {
        let per = r.perServer.sorted { $0.key < $1.key }.map { "\($0.key) \($0.value)" }.joined(separator: " · ")
        let n = r.hits.count
        return "\(n) result\(n == 1 ? "" : "s")" + (per.isEmpty ? "" : " · " + per)
    }

    /// "N hidden": hits the bridge would not show because they looked secret. Nil when none.
    static func hiddenNote(_ r: SearchResults) -> String? {
        r.hidden > 0 ? "\(r.hidden) hidden: the bridge withheld results that looked like secrets." : nil
    }

    /// The live session a hit belongs to, matched by the Claude session id.
    static func liveSession(for hit: SearchHit, server: String, in rows: [SessionRow]) -> SessionRow? {
        rows.first { $0.session.agentSession == hit.sessionId && $0.key.server.lowercased() == server.lowercased() }
            ?? rows.first { $0.session.agentSession == hit.sessionId }
    }

    struct StateChip: Equatable { var text: String; var icon: String; var indicator: Indicator }

    /// The state chip of a hit: the session's own state while it runs, "Finished" after.
    static func chip(for hit: SearchHit, server: String, in rows: [SessionRow]) -> StateChip {
        guard let row = liveSession(for: hit, server: server, in: rows) else {
            return StateChip(text: "Finished", icon: "checkmark.circle", indicator: Indicator(role: .white))
        }
        switch row.session.state {
        case .working: return StateChip(text: "Working", icon: "gearshape.2", indicator: row.indicator)
        case .blockedApproval, .waiting: return StateChip(text: "Needs you", icon: "hand.raised.fill", indicator: row.indicator)
        case .stalled: return StateChip(text: "Stalled", icon: "pause.circle", indicator: row.indicator)
        case .gone: return StateChip(text: "Failed", icon: "xmark.octagon", indicator: row.indicator)
        case .done: return StateChip(text: "Done", icon: "checkmark.circle", indicator: row.indicator)
        case .idle, .unknown: return StateChip(text: "Idle", icon: "moon.zzz", indicator: row.indicator)
        }
    }

    /// With "include finished" off, only hits from running sessions stay.
    static func apply(includeFinished: Bool, to hits: [SearchHitRow], rows: [SessionRow]) -> [SearchHitRow] {
        includeFinished ? hits : hits.filter { liveSession(for: $0.hit, server: $0.server, in: rows) != nil }
    }

    /// Splits a snippet into runs, marking the ones that match a search word (case-insensitive, whole text match).
    static func highlight(_ snippet: String, terms: [String]) -> [(text: String, match: Bool)] {
        let words = terms.map { $0.lowercased() }.filter { !$0.isEmpty }
        guard !words.isEmpty else { return [(snippet, false)] }
        var runs: [(String, Bool)] = []
        var current = ""
        var currentMatch = false
        func flush() { if !current.isEmpty { runs.append((current, currentMatch)); current = "" } }
        // Walk word by word, keeping the separators.
        var token = ""
        func endToken() {
            guard !token.isEmpty else { return }
            let isMatch = words.contains { token.lowercased().contains($0) }
            if isMatch != currentMatch { flush(); currentMatch = isMatch }
            current += token; token = ""
        }
        for ch in snippet {
            if ch.isLetter || ch.isNumber || ch == "_" || ch == "-" { token.append(ch) }
            else { endToken(); if currentMatch { flush(); currentMatch = false }; current.append(ch) }
        }
        endToken(); flush()
        return runs.map { (text: $0.0, match: $0.1) }
    }
}

// MARK: Transcript pages

/// The state of an open transcript: the pages loaded so far, oldest message first.
nonisolated struct TranscriptState: Equatable, Sendable {
    var server: String
    var sessionId: String
    var messages: [TranscriptMessage] = []
    var department: String?
    /// Cursor for older messages; nil when the start (or the retention window) is reached.
    var olderCursor: String?
    var newerCursor: String?
    var hiddenLines = 0
    var olderCut = 0
    var partial = false
    var skippedSubagentFiles = 0
    var opened = false

    mutating func applyFirst(_ p: TranscriptPage) {
        messages = p.messages
        department = p.department
        olderCursor = p.beforeCursor
        newerCursor = p.afterCursor
        hiddenLines = p.hiddenLines
        olderCut = p.olderMessagesCut
        partial = p.partial
        skippedSubagentFiles = p.subagentFilesSkipped
        opened = true
    }
    /// An older page goes in front. Only its `before_cursor` moves; the newer cursor stays.
    mutating func applyOlder(_ p: TranscriptPage) {
        messages = p.messages + messages
        olderCursor = p.beforeCursor
        hiddenLines += p.hiddenLines
        olderCut += p.olderMessagesCut
        partial = p.partial
    }
    /// A newer page goes at the end. An empty page means nothing new yet; its cursor is kept when it has none.
    mutating func applyNewer(_ p: TranscriptPage) {
        messages += p.messages
        if let c = p.afterCursor { newerCursor = c }
        hiddenLines += p.hiddenLines
        partial = p.partial
    }
}
