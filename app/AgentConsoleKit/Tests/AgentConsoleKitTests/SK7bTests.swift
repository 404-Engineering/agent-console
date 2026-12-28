import XCTest
import Foundation
@testable import AgentConsoleKit

private final class FixedClock: @unchecked Sendable {
    var now = Date(timeIntervalSince1970: 1_000_000)
}

/// SK7b: snapshot `read_only`, waiting `free_text`, and `cancelPending`.
final class SK7bTests: XCTestCase {
    private let cfg = ServerConfig(name: "linux", baseURL: URL(string: "http://100.100.100.60:8700")!)
    private let base = URL(string: "http://100.100.100.60:8765")!

    private func snapshot(readOnly: String?) -> StreamMessage {
        let ro = readOnly.map { "\"read_only\":\($0)," } ?? ""
        let text = """
        {"v":1,"type":"snapshot","counter":1,"ts":1,\(ro)"server":{"id":"linux","name":"linux","reachable":true},
         "workspaces":[],"sessions":[]}
        """
        return StreamClient.decode(text)!
    }

    // MARK: ServerStore

    func testSnapshotReadOnlySetsFlipsAndSurvivesDisconnect() async {
        let clock = FixedClock()
        let s = ServerStore(servers: [cfg], makeFeed: { _ in FakeFeedStub() }, now: { clock.now })
        var st = await s.status(of: "linux")
        XCTAssertNil(st?.readOnly)
        await s.apply(.connected, from: "linux")
        await s.apply(.message(snapshot(readOnly: "false")), from: "linux")
        st = await s.status(of: "linux")
        XCTAssertEqual(st?.readOnly, false)
        await s.apply(.message(snapshot(readOnly: "true")), from: "linux")
        st = await s.status(of: "linux")
        XCTAssertEqual(st?.readOnly, true)
        await s.apply(.disconnected(.transport("down"), retryIn: 1), from: "linux")
        st = await s.status(of: "linux")
        XCTAssertEqual(st?.readOnly, true, "kept after a disconnect")
    }

    func testSnapshotWithoutReadOnlyLeavesItNil() async {
        let clock = FixedClock()
        let s = ServerStore(servers: [cfg], makeFeed: { _ in FakeFeedStub() }, now: { clock.now })
        await s.apply(.connected, from: "linux")
        await s.apply(.message(snapshot(readOnly: nil)), from: "linux")
        let st = await s.status(of: "linux")
        XCTAssertNil(st?.readOnly)
    }

    func testServerStatusInitDefaultsReadOnlyToNil() {
        let st = ServerStatus(config: cfg, connected: true, stale: false, indicator: Indicator(role: .green))
        XCTAssertNil(st.readOnly)
    }

    // MARK: WaitingItem

    func testFreeTextDecodes() throws {
        let on = try JSONDecoder().decode(WaitingItem.self, from: Data(
            #"{"id":"w","status":"open","kind":"decision","from":"x","free_text":true}"#.utf8))
        XCTAssertEqual(on.freeText, true)
        XCTAssertTrue(on.takesTypedAnswer)
        let absent = try JSONDecoder().decode(WaitingItem.self, from: Data(
            #"{"id":"w","status":"open","kind":"decision","from":"x"}"#.utf8))
        XCTAssertNil(absent.freeText)
        XCTAssertFalse(absent.takesTypedAnswer)
    }

    // MARK: cancelPending

    private func make(_ t: FakeTransport) -> BridgeClient {
        BridgeClient(endpoint: BridgeEndpoint(baseURL: base), transport: t)
    }

    func testCancelPendingRequestShape() async throws {
        let t = FakeTransport()
        t.enqueue(200, Data(#"{"cancelled":true,"pending_id":"a/b c"}"#.utf8))
        let r = try await make(t).cancelPending(id: "a/b c", hash: "h1")
        XCTAssertEqual(r, PendingCancelResult(cancelled: true, pendingId: "a/b c"))
        let req = try XCTUnwrap(t.requests.first)
        XCTAssertEqual(req.httpMethod, "POST")
        XCTAssertEqual(req.url?.absoluteString, "http://100.100.100.60:8765/v1/pending/a%2Fb%20c/cancel")
        XCTAssertEqual(String(decoding: req.httpBody ?? Data(), as: UTF8.self), #"{"hash":"h1"}"#)
        XCTAssertEqual(req.value(forHTTPHeaderField: "Content-Type"), "application/json")
        for name in (req.allHTTPHeaderFields ?? [:]).keys {
            XCTAssertNotEqual(name.lowercased(), "origin")
            XCTAssertFalse(name.lowercased().hasPrefix("sec-fetch-"))
        }
    }

    func testCancelPendingErrorsDecodeCodes() async throws {
        let cases: [(Int, String, ErrorCode)] = [
            (404, "no_such_pending", .noSuchPending),
            (410, "expired", .expired),
            (409, "hash_mismatch", .hashMismatch),
        ]
        for (status, code, expected) in cases {
            let t = FakeTransport()
            t.enqueue(status, Data(#"{"error":"refused","code":"\#(code)"}"#.utf8))
            do {
                _ = try await make(t).cancelPending(id: "p1", hash: "h")
                XCTFail("should throw \(code)")
            } catch let e as BridgeError {
                guard case .http(let s, let body) = e else { return XCTFail("\(e)") }
                XCTAssertEqual(s, status)
                XCTAssertEqual(body?.code, expected)
                XCTAssertEqual(e.code, expected)
            }
        }
    }
}

/// A feed that never emits; the tests push events through `apply`.
private final class FakeFeedStub: ServerFeed, @unchecked Sendable {
    let events = AsyncStream<StreamEvent> { _ in }
    func start() async {}
    func stop() async {}
}
