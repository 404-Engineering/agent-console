import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// Where one bridge is, and the name it expects in the `Host` header.
///
/// The bridge checks `Host` first (API.md section 1, FX1): it must be `listen_host` or one of
/// `host_names`, with no port or the server's own port. Connect by the vpn IP or a listed
/// name. If `hostName` is set, it is sent as `Host` explicitly (use it when `baseURL` is an IP but
/// the config lists a name). If nil, URLSession sends the URL's own host, which is right when
/// `baseURL` already uses the vpn IP or a `host_names` name.
public struct BridgeEndpoint: Sendable, Equatable {
    public var baseURL: URL
    public var hostName: String?
    public init(baseURL: URL, hostName: String? = nil) {
        self.baseURL = baseURL
        self.hostName = hostName
    }
}

/// What `BridgeClient` needs from the network: one request in, one response out.
/// `URLSession` conforms; tests may inject a fake or a session with a `URLProtocol` stub.
public protocol HTTPTransport: Sendable {
    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse)
}

extension URLSession: HTTPTransport {
    public func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await self.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        return (data, http)
    }
}

/// Everything `BridgeClient` can throw.
public enum BridgeError: Error, Sendable, Equatable {
    /// 429. `retryAfter` is seconds: the `Retry-After` header, else the body's `retry_after`,
    /// else 1. Nothing waits for it: the caller decides when to try again.
    case rateLimited(retryAfter: TimeInterval, body: ErrorBody?)
    /// Any other non-2xx answer. `body` is nil when the bridge sent none (or none that parses).
    case http(status: Int, body: ErrorBody?)
    /// The request never got an answer (no route, timeout, TLS...). The text is the underlying error.
    case transport(String)
    /// A 2xx answer that does not decode as the expected type.
    case decoding(String)
    /// The request was refused before it was sent (bad arguments).
    case invalidRequest(String)

    /// The bridge's code for this failure: the body's `code` / `error`, or, for an answer with no
    /// body, the one the status implies (403 `forbidden`, 404 `not_found`, 429 `rate_limited`...).
    public var code: ErrorCode? {
        switch self {
        case .rateLimited: return .rateLimited
        case .http(let status, let body):
            if let c = body?.effectiveCode { return c }
            return BridgeError.code(forStatus: status)
        case .transport, .decoding, .invalidRequest: return nil
        }
    }

    /// The HTTP status, when there was an answer.
    public var status: Int? {
        switch self {
        case .rateLimited: return 429
        case .http(let status, _): return status
        default: return nil
        }
    }

    public var body: ErrorBody? {
        switch self {
        case .rateLimited(_, let b): return b
        case .http(_, let b): return b
        default: return nil
        }
    }

    /// Status-only mapping, for answers without a body (API.md section 1, Errors).
    public static func code(forStatus status: Int) -> ErrorCode? {
        switch status {
        case 400, 408, 411, 415: return .badRequest
        case 403: return .forbidden
        case 404: return .notFound
        case 405: return .methodNotAllowed
        case 410: return .olderThanRetention
        case 413: return .bodyTooLarge
        case 414: return .uriTooLong
        case 429: return .rateLimited
        case 500: return .internalError
        case 503: return .unavailable
        default: return nil
        }
    }
}
