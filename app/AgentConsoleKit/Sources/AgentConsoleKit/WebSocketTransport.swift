import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// The socket was closed (by the server or the network). `code` is the RFC 6455 close code
/// (1000 normal, 1001 going away, 1008 policy, 1013 too many sockets for this device).
public struct WebSocketClosure: Error, Sendable, Equatable {
    public var code: Int
    public var reason: String?
    public init(code: Int, reason: String? = nil) {
        self.code = code
        self.reason = reason
    }
}

/// One open WebSocket, as `StreamClient` needs it: text frames in and out.
public protocol WebSocketConnection: Sendable {
    func send(text: String) async throws
    /// The next text frame. Throws `WebSocketClosure` when the socket closes, or another error
    /// when the network fails.
    func receive() async throws -> String
    func close(code: Int) async
}

/// Opens WebSockets. `URLSessionWebSocketTransport` is the real one; tests use a fake.
public protocol WebSocketTransport: Sendable {
    func connect(_ request: URLRequest) async throws -> any WebSocketConnection
}

// `URLSessionWebSocketTask` exists in swift-corelibs-foundation's FoundationNetworking as well as in
// Darwin's Foundation. If a future Linux toolchain drops it, wrap this in `#if !os(Linux)`.

/// The real transport: `URLSessionWebSocketTask`.
public struct URLSessionWebSocketTransport: WebSocketTransport {
    private let session: URLSession

    /// Uses `session` (default: an ephemeral one with cookies off).
    public init(session: URLSession? = nil) {
        if let session {
            self.session = session
        } else {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.httpShouldSetCookies = false
            cfg.httpCookieStorage = nil
            self.session = URLSession(configuration: cfg)
        }
    }

    public func connect(_ request: URLRequest) async throws -> any WebSocketConnection {
        let task = session.webSocketTask(with: request)
        task.maximumMessageSize = 8 * 1024 * 1024
        task.resume()
        return URLSessionWebSocketConnection(task: task)
    }
}

final class URLSessionWebSocketConnection: WebSocketConnection, @unchecked Sendable {
    // URLSessionWebSocketTask is documented thread-safe; it is not marked Sendable on every platform.
    private let task: URLSessionWebSocketTask
    init(task: URLSessionWebSocketTask) { self.task = task }

    func send(text: String) async throws {
        try await task.send(.string(text))
    }

    func receive() async throws -> String {
        do {
            switch try await task.receive() {
            case .string(let s): return s
            case .data(let d): return String(decoding: d, as: UTF8.self)
            @unknown default: return ""
            }
        } catch {
            // After the server closes, the task has a close code; report it as a closure.
            let code = task.closeCode.rawValue
            if code != 0 {
                let reason = task.closeReason.flatMap { String(data: $0, encoding: .utf8) }
                throw WebSocketClosure(code: code, reason: reason)
            }
            throw error
        }
    }

    func close(code: Int) async {
        task.cancel(with: URLSessionWebSocketTask.CloseCode(rawValue: code) ?? .normalClosure, reason: nil)
    }
}
