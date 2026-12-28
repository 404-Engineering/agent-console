import SwiftUI
import AppKit
import SwiftTerm

/// Counts what the terminal tried to send. Nothing is ever forwarded: there is no outgoing hook at all.
@MainActor
final class ReadOnlyTerminalDelegate: NSObject, TerminalViewDelegate {
    private(set) var discardedInputBytes = 0

    func sizeChanged(source: TerminalView, newCols: Int, newRows: Int) {}
    func setTerminalTitle(source: TerminalView, title: String) {}
    func hostCurrentDirectoryUpdate(source: TerminalView, directory: String?) {}
    /// Keystrokes and replies from the terminal end here and go nowhere (MB3 adds control).
    func send(source: TerminalView, data: ArraySlice<UInt8>) { discardedInputBytes += data.count }
    func scrolled(source: TerminalView, position: Double) {}
    func requestOpenLink(source: TerminalView, link: String, params: [String: String]) {}
    func clipboardCopy(source: TerminalView, content: Data) {}
    func rangeChanged(source: TerminalView, startY: Int, endY: Int) {}
}

/// SwiftTerm's view with its input path switched off: paste and text insertion are ignored, and the
/// delegate drops every key or reply the terminal tries to send (`keyDown` is not open for override).
final class ReadOnlyTerminalView: TerminalView {
    override func paste(_ sender: Any) {}
    override func insertText(_ string: Any, replacementRange: NSRange) {}
}

@MainActor
final class TerminalHost: TerminalSink {
    let view: ReadOnlyTerminalView
    let delegate = ReadOnlyTerminalDelegate()

    init() {
        view = ReadOnlyTerminalView(frame: NSRect(x: 0, y: 0, width: 900, height: 500))
        view.terminalDelegate = delegate
        view.font = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
        view.nativeBackgroundColor = NSColor(red: 0.06, green: 0.04, blue: 0.10, alpha: 1)
        view.nativeForegroundColor = NSColor(white: 0.92, alpha: 1)
    }

    func resize(cols: Int, rows: Int) { view.resize(cols: cols, rows: rows) }
    func feed(_ bytes: [UInt8]) { view.feed(byteArray: bytes[...]) }
}

/// SwiftUI wrapper. The host is owned by the caller so the stream can feed it.
struct TerminalPane: NSViewRepresentable {
    var host: TerminalHost
    func makeNSView(context: Context) -> ReadOnlyTerminalView { host.view }
    func updateNSView(_ nsView: ReadOnlyTerminalView, context: Context) {}
}
