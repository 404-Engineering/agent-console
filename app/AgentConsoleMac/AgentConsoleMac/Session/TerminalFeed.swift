import Foundation
import AgentConsoleKit

/// Where terminal bytes go. The real one is SwiftTerm's `TerminalView`; tests use a recorder.
@MainActor
protocol TerminalSink: AnyObject {
    func resize(cols: Int, rows: Int)
    func feed(_ bytes: [UInt8])
}

struct TerminalSize: Equatable { var cols: Int; var rows: Int }

/// What to do with one `frame` message, as plain values.
struct FeedStep: Equatable {
    /// Set when the terminal is not yet at the frame's size.
    var resize: TerminalSize?
    /// The VT bytes exactly as the bridge sent them (already base64-decoded by the Kit).
    var bytes: [UInt8]
    /// True when the last text drawn by this frame is dim (SGR 2): a ghost suggestion.
    var endsInSuggestion: Bool
}

enum TerminalFeed {
    /// Pure: frame in, feed step out. Bytes are passed through untouched.
    /// A full frame already clears the screen itself (`ESC[2J`), so no extra reset is added.
    static func step(for frame: FrameMessage, current: TerminalSize?) -> FeedStep {
        let size = TerminalSize(cols: frame.cols, rows: frame.rows)
        let bytes = [UInt8](frame.bytes)
        return FeedStep(resize: size == current ? nil : size, bytes: bytes,
                        endsInSuggestion: endsInDimText(bytes))
    }

    /// Applies a frame to a sink; returns the size the terminal now has and whether the frame ends in a suggestion.
    @MainActor
    static func apply(_ frame: FrameMessage, to sink: TerminalSink,
                      current: TerminalSize?) -> (size: TerminalSize, endsInSuggestion: Bool) {
        let s = step(for: frame, current: current)
        if let r = s.resize { sink.resize(cols: r.cols, rows: r.rows) }
        sink.feed(s.bytes)
        return (TerminalSize(cols: frame.cols, rows: frame.rows), s.endsInSuggestion)
    }

    /// Suggestion detection (S1 finding): the input row is `❯ ` then text with SGR 2 (faint) on.
    /// Walks the bytes, tracks the faint flag through SGR (`0`, `2`, `22`; colour sub-parameters are
    /// skipped), skips every other escape sequence, and reports whether the **last visible
    /// non-space character** was drawn while faint was on. A frame with no text returns false.
    static func endsInDimText(_ bytes: [UInt8]) -> Bool {
        var dim = false
        var lastDim = false
        var i = 0
        let n = bytes.count
        while i < n {
            let b = bytes[i]
            if b == 0x1B {
                guard i + 1 < n else { break }
                let next = bytes[i + 1]
                if next == 0x5B { // CSI
                    var j = i + 2
                    while j < n, !(0x40...0x7E).contains(bytes[j]) { j += 1 }
                    guard j < n else { break }
                    if bytes[j] == 0x6D { // 'm'
                        let body = String(decoding: bytes[(i + 2)..<j], as: UTF8.self)
                        dim = applySGR(body, to: dim)
                    }
                    i = j + 1
                } else if next == 0x5D { // OSC, ends at BEL or ESC \
                    var j = i + 2
                    while j < n, bytes[j] != 0x07, !(bytes[j] == 0x1B && j + 1 < n && bytes[j + 1] == 0x5C) { j += 1 }
                    i = (j < n && bytes[j] == 0x1B) ? j + 2 : j + 1
                } else { // two-byte escape, or three bytes such as ESC ( B
                    i += (next >= 0x20 && next <= 0x2F) ? 3 : 2
                }
            } else {
                if b > 0x20 && b != 0x7F { lastDim = dim } // visible; control bytes and spaces ignored
                i += 1
            }
        }
        return lastDim
    }

    private static func applySGR(_ body: String, to current: Bool) -> Bool {
        var dim = current
        if body.isEmpty { return false } // ESC[m is a reset
        let params = body.split(separator: ";", omittingEmptySubsequences: false).map { Int($0) ?? 0 }
        var k = 0
        while k < params.count {
            switch params[k] {
            case 0, 22: dim = false
            case 2: dim = true
            case 38, 48, 58: // extended colour: skip its sub-parameters
                if k + 1 < params.count { k += params[k + 1] == 5 ? 2 : (params[k + 1] == 2 ? 4 : 1) }
            default: break
            }
            k += 1
        }
        return dim
    }
}

extension FrameMessage {
    /// Builds a frame through the wire format, since the Kit only decodes them.
    static func make(terminalId: String, seq: Int, full: Bool, cols: Int, rows: Int, bytes: [UInt8]) -> FrameMessage? {
        let b64 = Data(bytes).base64EncodedString()
        let json = #"{"terminal_id":"\#(terminalId)","seq":\#(seq),"full":\#(full),"cols":\#(cols),"rows":\#(rows),"mode":"observe","encoding":"ansi","bytes":"\#(b64)"}"#
        return try? JSONDecoder().decode(FrameMessage.self, from: Data(json.utf8))
    }
}
