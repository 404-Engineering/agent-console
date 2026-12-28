import Foundation
import AgentConsoleKit

/// Preview sample. These frames are built by hand (no recorded pane text) to match the structure
/// herdr's observe stream sends: a synchronized full frame (`?2026`, `ESC[2J`, absolute moves and SGR),
/// then a small delta, with a `❯ ` input row followed by dim (`ESC[0;2;39;49m`) ghost text.
enum SampleFrames {
    private static let esc = "\u{1B}"

    private static func at(_ r: Int, _ c: Int) -> String { "\(esc)[\(r);\(c)H" }

    static func frames(terminalId: String, cols: Int = 100, rows: Int = 24) -> [FrameMessage] {
        var full = "\(esc)[?2026h\(esc)[?25l\(esc)[2J\(esc)[1;1H"
        full += at(1, 1) + "\(esc)[0;1;38;5;141m● agent-console PM\(esc)[0m"
        full += at(3, 1) + "\(esc)[0;38;5;245m> run the Kit tests and report\(esc)[0m"
        full += at(5, 1) + "\(esc)[0;39;49m⏺ Running swift test in app/AgentConsoleKit\(esc)[0m"
        full += at(6, 3) + "\(esc)[0;38;5;245m⎿  Test run with 41 tests passed after 0.8 seconds\(esc)[0m"
        full += at(8, 1) + "\(esc)[0;39;49m⏺ All Kit tests pass. Next: the Session screen.\(esc)[0m"
        full += at(rows - 3, 1) + "\(esc)[0;38;5;240m" + String(repeating: "─", count: cols) + "\(esc)[0m"
        full += at(rows - 2, 1) + "\(esc)[0;39;49m❯ \(esc)[0m"
        full += at(rows - 1, 1) + "\(esc)[0;38;5;240m" + String(repeating: "─", count: cols) + "\(esc)[0m"
        full += at(rows - 2, 3) + "\(esc)[0;2;39;49mcommit the Session screen\(esc)[0m\(esc)[?25h\(esc)[?2026l"
        let delta = "\(esc)[?2026h" + at(9, 1) + "\(esc)[0;39;49m⏺ Reading MB2b brief.\(esc)[0m"
            + at(rows - 2, 3) + "\(esc)[0;2;39;49mcommit the Session screen\(esc)[0m\(esc)[?2026l"
        return [
            FrameMessage.make(terminalId: terminalId, seq: 1, full: true, cols: cols, rows: rows, bytes: Array(full.utf8)),
            FrameMessage.make(terminalId: terminalId, seq: 2, full: false, cols: cols, rows: rows, bytes: Array(delta.utf8)),
        ].compactMap { $0 }
    }

    /// The first frame only, which ends in the ghost suggestion.
    static func suggestionFrame(terminalId: String) -> FrameMessage? { frames(terminalId: terminalId).first }
}
