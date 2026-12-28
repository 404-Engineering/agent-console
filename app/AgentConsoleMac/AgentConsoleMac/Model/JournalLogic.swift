import Foundation
import AgentConsoleKit

// Pure logic for the Journal screen: the list of days and the bridge's Markdown page.

nonisolated struct JournalItem: Identifiable, Equatable, Sendable {
    var id: Int
    /// The bold lead of a bullet ("workshop" in `- **workshop**: ...`), if it has one.
    var label: String?
    var text: String
}

nonisolated struct JournalSectionData: Identifiable, Equatable, Sendable {
    var id: Int
    var title: String
    var items: [JournalItem]

    var icon: String {
        switch title {
        case "What each department did": "building.2"
        case "Decisions made": "checkmark.seal"
        case "Jobs": "calendar.badge.clock"
        case "Alerts": "bell"
        case "Through the app": "hand.tap"
        case "Still waiting on you": "hourglass"
        default: "doc.text"
        }
    }
    /// True for the "nothing happened" filler lines the bridge writes ("None.", "Nothing recorded.").
    var isEmpty: Bool {
        items.count == 1 && items[0].label == nil
            && ["None.", "None recorded.", "Nothing recorded.", "Nothing.", "No job runs recorded."].contains(items[0].text)
    }
}

nonisolated struct JournalPageData: Equatable, Sendable {
    var title: String
    var sections: [JournalSectionData]
    var wordCount: Int
}

nonisolated enum JournalLogic {
    static func parse(_ markdown: String) -> JournalPageData {
        var title = "Journal"
        var sections: [JournalSectionData] = []
        var words = 0
        for raw in markdown.split(separator: "\n", omittingEmptySubsequences: true) {
            let line = String(raw).trimmingCharacters(in: .whitespaces)
            words += line.split(whereSeparator: \.isWhitespace).count
            if line.hasPrefix("# ") {
                title = String(line.dropFirst(2)); continue
            }
            if line.hasPrefix("## ") {
                sections.append(JournalSectionData(id: sections.count, title: String(line.dropFirst(3)), items: []))
                continue
            }
            guard !sections.isEmpty else { continue }
            let (label, text) = splitBullet(line)
            sections[sections.count - 1].items.append(JournalItem(id: sections[sections.count - 1].items.count,
                                                                  label: label, text: text))
        }
        return JournalPageData(title: title, sections: sections, wordCount: words)
    }

    /// `- **name**: text.` gives ("name", "text."); other bullets give (nil, text without the dash).
    static func splitBullet(_ line: String) -> (String?, String) {
        var s = line
        if s.hasPrefix("- ") { s = String(s.dropFirst(2)) }
        if s.hasPrefix("**"), let end = s.range(of: "**", range: s.index(s.startIndex, offsetBy: 2)..<s.endIndex) {
            let label = String(s[s.index(s.startIndex, offsetBy: 2)..<end.lowerBound])
            var rest = String(s[end.upperBound...])
            if rest.hasPrefix(":") { rest.removeFirst() }
            return (label, rest.trimmingCharacters(in: .whitespaces))
        }
        return (nil, s)
    }

    /// "Fri 18 Dec" for "2026-12-18"; the input itself when it is not a date.
    static func dayLabel(_ date: String) -> String {
        let p = DateFormatter()
        p.calendar = Calendar(identifier: .gregorian)
        p.locale = Locale(identifier: "en_US_POSIX")
        p.dateFormat = "yyyy-MM-dd"
        guard let d = p.date(from: date) else { return date }
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "EEE d MMM"
        return f.string(from: d)
    }

    /// All days of all servers: today first, then the rest newest first, without repeats.
    static func mergeDays(_ lists: [JournalList]) -> (today: String?, days: [String]) {
        let today = lists.map(\.today).max()
        let all = Set(lists.flatMap(\.days))
        return (today, all.sorted(by: >))
    }

    /// "About 2 min" at 200 words a minute (the page is at most about 350 words).
    static func readTime(words: Int) -> String {
        "About \(max(1, Int((Double(words) / 200).rounded()))) min"
    }
}
