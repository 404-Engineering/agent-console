import XCTest
import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
@testable import AgentConsoleKit

// MARK: Fakes

private extension NSLock {
    func sync<R>(_ body: () -> R) -> R { lock(); defer { unlock() }; return body() }
}

/// One scripted socket: frames to deliver, then a closure (or an open silence).
final class FakeWSConnection: WebSocketConnection, @unchecked Sendable {
    enum Item: Sendable { case text(String), close(Int, String?), fail(String) }
    private let lock = NSLock()
    private var _sent: [String] = []
    private var _closedWith: Int?
    private let stream: AsyncStream<Item>
    private let cont: AsyncStream<Item>.Continuation
    private var iterator: AsyncStream<Item>.Iterator

    init(script: [Item]) {
        var c: AsyncStream<Item>.Continuation!
        stream = AsyncStream { c = $0 }
        cont = c
        iterator = stream.makeAsyncIterator()
        for i in script { cont.yield(i) }
    }
    var sent: [String] { lock.sync { _sent } }
    var closedWith: Int? { lock.sync { _closedWith } }
    func push(_ i: Item) { cont.yield(i) }

    func send(text: String) async throws { lock.sync { _sent.append(text) } }
    func receive() async throws -> String {
        // Only the stream client's single read loop calls this.
        guard let item = await iterator.next() else { throw WebSocketClosure(code: 1000) }
        switch item {
        case .text(let s): return s
        case .close(let code, let reason): throw WebSocketClosure(code: code, reason: reason)
        case .fail(let m): throw NSError(domain: "fake", code: 1, userInfo: [NSLocalizedDescriptionKey: m])
        }
    }
    func close(code: Int) async {
        lock.sync { _closedWith = code }
        cont.finish()
    }
}

/// Hands out the scripted connections in order; after that, connecting fails.
final class FakeWSTransport: WebSocketTransport, @unchecked Sendable {
    private let lock = NSLock()
    private var scripts: [[FakeWSConnection.Item]]
    private var _connections: [FakeWSConnection] = []
    private var _requests: [URLRequest] = []
    init(_ scripts: [[FakeWSConnection.Item]]) { self.scripts = scripts }
    var connections: [FakeWSConnection] { lock.sync { _connections } }
    var requests: [URLRequest] { lock.sync { _requests } }
    func connect(_ request: URLRequest) async throws -> any WebSocketConnection {
        let c: FakeWSConnection? = lock.sync {
            _requests.append(request)
            guard !scripts.isEmpty else { return nil }
            let c = FakeWSConnection(script: scripts.removeFirst())
            _connections.append(c)
            return c
        }
        guard let c else { throw URLError(.cannotConnectToHost) }
        return c
    }
}

/// The injected clock: records each wait and returns at once, and after `limit` waits it parks
/// until the task is cancelled, so a test can end the loop with `stop()`.
final class FakeWSSleep: @unchecked Sendable {
    private let lock = NSLock()
    private var _delays: [TimeInterval] = []
    let limit: Int
    init(limit: Int = 1000) { self.limit = limit }
    var delays: [TimeInterval] { lock.sync { _delays } }
    func callAsFunction(_ seconds: TimeInterval) async throws {
        let n = lock.sync { _delays.append(seconds); return _delays.count }
        if n >= limit { try await Task.sleep(nanoseconds: 60_000_000_000) } else { await Task.yield() }
    }
}

func disconnections(_ events: [StreamEvent]) -> [(StreamError, TimeInterval?)] {
    events.compactMap { if case .disconnected(let e, let r) = $0 { return (e, r) } else { return nil } }
}

struct TimedOut: Error, CustomStringConvertible { var description: String { "timed out waiting for stream events" } }

final class StreamClientTests: XCTestCase {
    let endpoint = BridgeEndpoint(baseURL: URL(string: "http://100.100.100.60:8765")!, hostName: "server1.example.ts.net")

    func fixture(_ name: String) throws -> String {
        let url = try XCTUnwrap(Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures"))
        let text = try String(contentsOf: url, encoding: .utf8)
        // Compact, as the bridge sends it.
        let obj = try JSONSerialization.jsonObject(with: Data(text.utf8))
        return String(decoding: try JSONSerialization.data(withJSONObject: obj), as: UTF8.self)
    }

    /// Reads events until `done` says stop; fails the test after 5 real seconds.
    func collect(_ client: StreamClient, until done: @escaping @Sendable ([StreamEvent]) -> Bool) async throws -> [StreamEvent] {
        try await withThrowingTaskGroup(of: [StreamEvent].self) { group in
            group.addTask {
                var seen: [StreamEvent] = []
                for await e in client.events {
                    seen.append(e)
                    if done(seen) { break }
                }
                return seen
            }
            group.addTask {
                try await Task.sleep(nanoseconds: 5_000_000_000)
                throw TimedOut()
            }
            let first = try await group.next()!
            group.cancelAll()
            return first
        }
    }

    // MARK: Request

    func testRequestIsWebSocketURLWithHostAndNoOrigin() async throws {
        let client = StreamClient(endpoint: endpoint, transport: FakeWSTransport([]))
        let req = client.makeRequest()
        XCTAssertEqual(req.url?.absoluteString, "ws://100.100.100.60:8765/v1/stream")
        XCTAssertEqual(req.value(forHTTPHeaderField: "Host"), "server1.example.ts.net")
        let names = (req.allHTTPHeaderFields ?? [String: String]()).keys.map { $0.lowercased() }
        XCTAssertFalse(names.contains("origin"))
        XCTAssertFalse(names.contains { $0.hasPrefix("sec-fetch-") })
        let secure = StreamClient(endpoint: BridgeEndpoint(baseURL: URL(string: "https://x.example.ts.net/")!),
                                  transport: FakeWSTransport([]))
        XCTAssertEqual(secure.makeRequest().url?.absoluteString, "wss://x.example.ts.net/v1/stream")
        XCTAssertNil(secure.makeRequest().value(forHTTPHeaderField: "Host"))
    }

    // MARK: Messages

    func testDeliversSnapshotChangesAndFrameWithDecodedBytes() async throws {
        let transport = FakeWSTransport([[
            .text(try fixture("stream_snapshot")),
            .text(try fixture("stream_changes")),
            .text(try fixture("stream_frame")),
            .text(try fixture("stream_heartbeat")),
        ]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 1).callAsFunction)
        await client.start()
        let events = try await collect(client) { $0.filter { if case .message = $0 { return true } else { return false } }.count == 4 }
        await client.stop()
        let messages: [StreamMessage] = events.compactMap { if case .message(let m) = $0 { return m } else { return nil } }
        guard case .snapshot = messages[0], case .changes = messages[1],
              case .frame(let frame) = messages[2], case .heartbeat = messages[3] else {
            return XCTFail("wrong message order: \(messages)")
        }
        XCTAssertFalse(frame.bytes.isEmpty)
        XCTAssertEqual(events.first, .connecting)
        XCTAssertEqual(events[1], .connected)
    }

    func testSnapshotWithoutServerIdIsFilledFromServer() async throws {
        // The shortened example in API.md section 4: sessions carry no server_id.
        let text = #"{"v":1,"type":"snapshot","counter":6,"ts":1797606000.0,"server":{"id":"linux","reachable":true},"workspaces":[{"workspace_id":"w1","label":"workshop","department_id":"workshop"}],"sessions":[{"terminal_id":"term_aaa1","state":"working","department_id":"workshop"}]}"#
        let changes = #"{"v":1,"type":"changes","counter":7,"ts":1797606001.0,"sessions":[{"terminal_id":"term_aaa1","state":"idle"}],"removed":[]}"#
        let transport = FakeWSTransport([[.text(text), .text(changes)]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 1).callAsFunction)
        await client.start()
        let events = try await collect(client) { $0.filter { if case .message = $0 { return true } else { return false } }.count == 2 }
        await client.stop()
        let messages: [StreamMessage] = events.compactMap { if case .message(let m) = $0 { return m } else { return nil } }
        guard case .snapshot(let snap) = messages[0], case .changes(let ch) = messages[1] else { return XCTFail("\(messages)") }
        XCTAssertEqual(snap.sessions.first?.serverId, "linux")
        XCTAssertEqual(snap.workspaces.first?.serverId, "linux")
        XCTAssertEqual(snap.server.id, "linux")
        // A changes message with no `server` block uses the id from the earlier snapshot.
        XCTAssertEqual(ch.sessions.first?.serverId, "linux")
        XCTAssertEqual(ch.sessions.first?.state, .idle)
    }

    func testUnknownTypeAndGarbageDoNotBreakTheStream() async throws {
        let transport = FakeWSTransport([[
            .text("not json"),
            .text(#"{"v":1,"type":"from_the_future","x":1}"#),
            .text(try fixture("stream_heartbeat")),
        ]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 1).callAsFunction)
        await client.start()
        let events = try await collect(client) { $0.filter { if case .message = $0 { return true } else { return false } }.count == 2 }
        await client.stop()
        let messages: [StreamMessage] = events.compactMap { if case .message(let m) = $0 { return m } else { return nil } }
        XCTAssertEqual(messages[0], .unknown(type: "from_the_future"))
        guard case .heartbeat = messages[1] else { return XCTFail() }
    }

    // MARK: Ops

    func testOpenCloseResnapshotPingMessages() async throws {
        let transport = FakeWSTransport([[.text(try fixture("stream_heartbeat"))]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 1).callAsFunction)
        await client.start()
        _ = try await collect(client) { $0.contains(.connected) }
        let conn = try XCTUnwrap(transport.connections.first)
        await client.open(terminalId: "term_aaa1", cols: 120, rows: 40)
        await client.ping(id: "p1")
        await client.resnapshot()
        await client.close(terminalId: "term_aaa1")
        await client.stop()
        let sent = try conn.sent.map { try XCTUnwrap(try JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any]) }
        XCTAssertEqual(sent.map { $0["op"] as? String }, ["open", "ping", "resnapshot", "close"])
        XCTAssertEqual(sent[0]["terminal_id"] as? String, "term_aaa1")
        XCTAssertEqual(sent[0]["cols"] as? Int, 120)
        XCTAssertEqual(sent[0]["rows"] as? Int, 40)
        XCTAssertEqual(sent[1]["id"] as? String, "p1")
        XCTAssertEqual(sent[3]["terminal_id"] as? String, "term_aaa1")
        let openTerminals = await client.openTerminals
        XCTAssertEqual(openTerminals, [])
        XCTAssertEqual(conn.closedWith, 1000)
    }

    func testOpenTerminalsAreReopenedAfterReconnect() async throws {
        let transport = FakeWSTransport([[.close(1001, "going away")], [.text(try fixture("stream_heartbeat"))]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 3).callAsFunction)
        await client.open(terminalId: "term_x", cols: 100, rows: 30)   // before start: remembered
        await client.start()
        _ = try await collect(client) { $0.filter { $0 == .connected }.count == 2 }
        await client.stop()
        for conn in transport.connections {
            let ops = try conn.sent.map { try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any]) }
            XCTAssertEqual(ops.count, 1)
            XCTAssertEqual(ops[0]["op"] as? String, "open")
            XCTAssertEqual(ops[0]["terminal_id"] as? String, "term_x")
        }
    }

    // MARK: Reconnect

    func testBackoffDoublesFromOneToThirtyThenStays() async throws {
        // Every connect fails.
        let sleep = FakeWSSleep(limit: 8)
        let client = StreamClient(endpoint: endpoint, transport: FakeWSTransport([]), sleep: sleep.callAsFunction)
        await client.start()
        let events = try await collect(client) { disconnections($0).count == 8 }
        await client.stop()
        XCTAssertEqual(disconnections(events).compactMap { $0.1 }, [1, 2, 4, 8, 16, 30, 30, 30])
        XCTAssertEqual(sleep.delays, [1, 2, 4, 8, 16, 30, 30, 30])
        guard case .transport = disconnections(events)[0].0 else { return XCTFail() }
    }

    func testBackoffResetsAfterAMessageArrives() async throws {
        let transport = FakeWSTransport([
            [.close(1001, nil)], [.close(1001, nil)],                       // 1 s, 2 s
            [.text(try fixture("stream_heartbeat")), .close(1001, nil)],    // a message: reset, so 1 s
        ])
        let sleep = FakeWSSleep(limit: 4)
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: sleep.callAsFunction)
        await client.start()
        _ = try await collect(client) { disconnections($0).count == 4 }
        await client.stop()
        XCTAssertEqual(Array(sleep.delays.prefix(4)), [1, 2, 1, 2])
    }

    func testClose1013IsTypedAndWaitsTheLongestStepNotOneSecond() async throws {
        let transport = FakeWSTransport([[.text(#"{"v":1,"type":"error","code":"too_many_sockets","message":"x"}"#), .close(1013, "too many sockets")]])
        let sleep = FakeWSSleep(limit: 1)
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: sleep.callAsFunction)
        await client.start()
        let events = try await collect(client) { !disconnections($0).isEmpty }
        await client.stop()
        let d = disconnections(events)
        XCTAssertEqual(d[0].0, .tooManySockets)
        XCTAssertEqual(d[0].1, 30)
        XCTAssertEqual(sleep.delays, [30])
        // The error frame that came before the close was passed on too.
        XCTAssertTrue(events.contains { if case .message(.error(let e)) = $0 { return e.code == .tooManySockets } else { return false } })
    }

    func testClose1008IsPolicyAndOtherCodesAreClosed() async throws {
        let transport = FakeWSTransport([[.close(1008, "device removed")], [.close(1001, nil)]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 2).callAsFunction)
        await client.start()
        let events = try await collect(client) { disconnections($0).count == 2 }
        await client.stop()
        let d = disconnections(events)
        XCTAssertEqual(d[0].0, .policy(reason: "device removed"))
        XCTAssertEqual(d[0].1, 30)
        XCTAssertEqual(d[1].0, .closed(code: 1001))
    }

    func testNetworkFailureMidStreamReconnects() async throws {
        let transport = FakeWSTransport([[.fail("connection reset")], [.text(try fixture("stream_heartbeat"))]])
        let client = StreamClient(endpoint: endpoint, transport: transport, sleep: FakeWSSleep(limit: 2).callAsFunction)
        await client.start()
        let events = try await collect(client) { $0.filter { $0 == .connected }.count == 2 }
        await client.stop()
        guard case .transport(let text) = disconnections(events)[0].0 else { return XCTFail() }
        XCTAssertTrue(text.contains("connection reset"))
    }

    func testStopEndsTheEventStream() async throws {
        let transport = FakeWSTransport([[]])
        let client = StreamClient(endpoint: endpoint, transport: transport)
        await client.start()
        _ = try await collect(client) { $0.contains(.connected) }
        await client.stop()
        var count = 0
        for await _ in client.events { count += 1 }   // finishes, does not hang
        XCTAssertEqual(transport.connections.first?.closedWith, 1000)
        XCTAssertGreaterThanOrEqual(count, 0)
    }

    func testBackoffValueType() {
        var b = StreamBackoff()
        XCTAssertEqual((0..<7).map { _ in b.advance() }, [1, 2, 4, 8, 16, 30, 30])
        b.reset()
        XCTAssertEqual(b.advance(), 1)
        XCTAssertEqual(b.advanceToMaximum(), 30)
    }
}
