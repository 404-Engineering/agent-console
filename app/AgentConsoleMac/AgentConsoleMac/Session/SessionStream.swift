import Foundation
import Observation
import AgentConsoleKit

/// Feeds one terminal from either a live `StreamClient` or a list of recorded frames (previews, tests).
/// Read-only: it only opens, reads and closes the stream.
@MainActor
@Observable
final class SessionStream {
    var showSuggestionPill = false
    var frameCount = 0
    var connection = "not started"

    @ObservationIgnored let host: TerminalHost
    @ObservationIgnored private var size: TerminalSize?
    @ObservationIgnored private var task: Task<Void, Never>?
    @ObservationIgnored private var client: StreamClient?

    static let defaultCols = 120
    static let defaultRows = 40

    init(host: TerminalHost = TerminalHost()) { self.host = host }

    /// Plays recorded frames straight into the terminal, no network.
    func replay(_ frames: [FrameMessage]) {
        for f in frames { handle(f) }
        connection = "recorded sample"
    }

    /// Opens the terminal on a bridge and feeds its frames until `stop()`. Uses one stream socket,
    /// over the bridge's local Unix socket when `socketPath` is set (MB6).
    func start(endpoint: BridgeEndpoint, terminalId: String, socketPath: String? = nil) {
        stop()
        let client = BridgeTransports.stream(for: endpoint, socketPath: socketPath)
        self.client = client
        task = Task { [weak self] in
            await client.start()
            await client.open(terminalId: terminalId, cols: Self.defaultCols, rows: Self.defaultRows)
            for await event in client.events {
                guard let self else { return }
                switch event {
                case .connecting: self.connection = "connecting"
                case .connected: self.connection = "connected"
                case .disconnected(_, let retry): self.connection = retry.map { "reconnecting in \(Int($0)) s" } ?? "closed"
                case .message(.frame(let f)) where f.terminalId == terminalId: self.handle(f)
                case .message(.error(let e)) where e.terminalId == nil || e.terminalId == terminalId:
                    self.connection = Self.errorText(e)
                case .message: break
                }
            }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
        if let client { Task { await client.stop() } }
        client = nil
    }

    /// A stream `error` in plain words (device_busy: 6 terminals per device; too_many_sockets: 4).
    nonisolated static func errorText(_ e: StreamErrorMessage) -> String {
        switch e.code {
        case .deviceBusy, .tooManySockets: ControlFailure.text(for: e.code, status: 0, body: nil)
        default: "stream error: " + (e.message ?? e.code.wire)
        }
    }

    func handle(_ frame: FrameMessage) {
        let r = TerminalFeed.apply(frame, to: host, current: size)
        size = r.size
        showSuggestionPill = r.endsInSuggestion
        frameCount += 1
    }
}
