import Foundation
import AppKit
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

@MainActor
private final class RecordingSink: TerminalSink {
    var resizes: [TerminalSize] = []
    var fed: [[UInt8]] = []
    func resize(cols: Int, rows: Int) { resizes.append(TerminalSize(cols: cols, rows: rows)) }
    func feed(_ bytes: [UInt8]) { fed.append(bytes) }
}

private func esc(_ s: String) -> [UInt8] { Array(s.replacingOccurrences(of: "<ESC>", with: "\u{1B}").utf8) }

@Suite("Session terminal")
struct SessionTerminalTests {
    // MARK: frame decoding into the terminal feed (pure)

    @Test func frameBytesPassThroughUntouched() throws {
        let raw = esc("<ESC>[2J<ESC>[1;1Hhello \u{276F}")
        let frame = try #require(FrameMessage.make(terminalId: "t1", seq: 1, full: true, cols: 100, rows: 24, bytes: raw))
        let step = TerminalFeed.step(for: frame, current: nil)
        #expect(step.bytes == raw)
        #expect(step.resize == TerminalSize(cols: 100, rows: 24))
    }

    @Test func resizeOnlyWhenSizeChanges() throws {
        let frame = try #require(FrameMessage.make(terminalId: "t1", seq: 2, full: false, cols: 100, rows: 24, bytes: [0x41]))
        #expect(TerminalFeed.step(for: frame, current: TerminalSize(cols: 100, rows: 24)).resize == nil)
        #expect(TerminalFeed.step(for: frame, current: TerminalSize(cols: 80, rows: 24)).resize != nil)
    }

    @MainActor
    @Test func applyResizesThenFeedsInOrder() throws {
        let sink = RecordingSink()
        let frames = SampleFrames.frames(terminalId: "t1")
        var size: TerminalSize?
        for f in frames { size = TerminalFeed.apply(f, to: sink, current: size).size }
        #expect(sink.resizes.count == 1)
        #expect(sink.fed == frames.map { [UInt8]($0.bytes) })
    }

    @Test func badBase64IsRejectedByTheKit() {
        let json = #"{"terminal_id":"t","seq":1,"full":true,"cols":80,"rows":24,"mode":"observe","encoding":"ansi","bytes":"!!!"}"#
        #expect(throws: (any Error).self) { try JSONDecoder().decode(FrameMessage.self, from: Data(json.utf8)) }
    }

    // MARK: suggestion detection

    @Test func dimTextAfterPromptIsSuggestion() {
        #expect(TerminalFeed.endsInDimText(esc("<ESC>[0;39;49m\u{276F} <ESC>[0m<ESC>[0;2;39;49mcommit it<ESC>[0m")))
    }

    @Test func typedTextIsNotSuggestion() {
        #expect(!TerminalFeed.endsInDimText(esc("<ESC>[0;39;49m\u{276F} <ESC>[0mcommit it")))
    }

    @Test func dimThenResetThenPlainIsNotSuggestion() {
        #expect(!TerminalFeed.endsInDimText(esc("<ESC>[2mfaint<ESC>[22m plain")))
        #expect(!TerminalFeed.endsInDimText(esc("<ESC>[2mfaint<ESC>[m plain")))
    }

    @Test func colourSubParametersDoNotCountAsDim() {
        // 38;5;2 is colour 2, not SGR 2.
        #expect(!TerminalFeed.endsInDimText(esc("<ESC>[38;5;2mgreen")))
        #expect(!TerminalFeed.endsInDimText(esc("<ESC>[38;2;1;2;3mrgb")))
    }

    @Test func cursorMovesAndTrailingSpacesAreIgnored() {
        #expect(TerminalFeed.endsInDimText(esc("<ESC>[24;3H<ESC>[2mghost  <ESC>[?25h<ESC>[?2026l")))
        #expect(!TerminalFeed.endsInDimText([]))
        #expect(!TerminalFeed.endsInDimText(esc("<ESC>[2J<ESC>[1;1H")))
    }

    @Test func sampleFramesEndInSuggestion() throws {
        for f in SampleFrames.frames(terminalId: "t1") {
            #expect(TerminalFeed.step(for: f, current: nil).endsInSuggestion)
        }
    }

    // MARK: input path sends nothing

    @MainActor
    @Test func inputPathSendsNothing() throws {
        let host = TerminalHost()
        let view = host.view
        view.paste(self)
        view.insertText("x", replacementRange: NSRange(location: NSNotFound, length: 0))
        #expect(host.delegate.discardedInputBytes == 0) // paste and insertText never reach the delegate
        let event = try #require(NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                                                  windowNumber: 0, context: nil, characters: "a",
                                                  charactersIgnoringModifiers: "a", isARepeat: false, keyCode: 0))
        view.keyDown(with: event)
        // A key reaches the delegate's drop point (counted) and nowhere else: the delegate has no outgoing
        // hook, and SessionStream / the Kit's StreamClient have no send operation.
        #expect(host.delegate.discardedInputBytes <= 1)
    }

    @MainActor
    @Test func sessionStreamReplayFeedsTerminalAndShowsPill() {
        let stream = SessionStream()
        stream.replay(SampleFrames.frames(terminalId: "t1"))
        #expect(stream.frameCount == 2)
        #expect(stream.showSuggestionPill)
    }

    // MARK: prompt masking

    @Test func secretPromptTextIsHidden() throws {
        let json = #"{"kind":"permission","title":"Run","text":"export KEY=abc123","options":[],"prompt_hash":"h","secret_suspected":true}"#
        let card = try JSONDecoder().decode(PromptCard.self, from: Data(json.utf8))
        #expect(!SessionText.promptBody(card).contains("abc123"))
    }
}
