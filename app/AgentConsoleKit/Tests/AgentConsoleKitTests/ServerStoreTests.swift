import XCTest
import Foundation
@testable import AgentConsoleKit

private final class StoreClock: @unchecked Sendable {
    private let lock = NSLock()
    private var t: Date
    init(_ t: Date = Date(timeIntervalSince1970: 1_000_000)) { self.t = t }
    var now: Date { lock.withLock { t } }
    func advance(_ s: TimeInterval) { lock.withLock { t = t.addingTimeInterval(s) } }
}

private final class FakeFeed: ServerFeed, @unchecked Sendable {
    let events: AsyncStream<StreamEvent>
    private let cont: AsyncStream<StreamEvent>.Continuation
    private let lock = NSLock()
    private var _started = 0, _stopped = 0
    init() {
        var c: AsyncStream<StreamEvent>.Continuation!
        events = AsyncStream { c = $0 }
        cont = c
    }
    func push(_ e: StreamEvent) { cont.yield(e) }
    func start() async { lock.withLock { _started += 1 } }
    func stop() async { lock.withLock { _stopped += 1 }; cont.finish() }
    var started: Int { lock.withLock { _started } }
    var stopped: Int { lock.withLock { _stopped } }
}

private final class Feeds: @unchecked Sendable {
    private let lock = NSLock()
    private var m: [String: FakeFeed] = [:]
    func make(_ c: ServerConfig) -> FakeFeed {
        lock.withLock { let f = FakeFeed(); m[c.name] = f; return f }
    }
    subscript(_ n: String) -> FakeFeed? { lock.withLock { m[n] } }
}

final class ServerStoreTests: XCTestCase {
    private let a = ServerConfig(name: "linux", baseURL: URL(string: "http://100.100.100.60:8700")!, hostName: "server1")
    private let b = ServerConfig(name: "mac", baseURL: URL(string: "http://100.64.0.2:8700")!)

    private func session(_ term: String, state: String = "working", server: String, stale: Bool = false) -> String {
        """
        {"server_id":"\(server)","terminal_id":"\(term)","state":"\(state)","stale":\(stale)}
        """
    }
    private func snapshot(server: String, reachable: Bool = true, sessions: [String]) -> StreamMessage {
        let text = """
        {"v":1,"type":"snapshot","counter":1,"ts":1,"server":{"id":"\(server)","name":"\(server)","reachable":\(reachable)},
         "workspaces":[],"sessions":[\(sessions.joined(separator: ","))]}
        """
        return StreamClient.decode(text)!
    }
    private func changes(upsert: [String] = [], removed: [String] = []) -> StreamMessage {
        let text = """
        {"v":1,"type":"changes","counter":2,"ts":2,"sessions":[\(upsert.joined(separator: ","))],"removed":[\(removed.map { "\"\($0)\"" }.joined(separator: ","))]}
        """
        return StreamClient.decode(text)!
    }
    private let heartbeat = StreamMessage.heartbeat(HeartbeatMessage(counter: 3, ts: 3))

    private func store(_ clock: StoreClock, limit: TimeInterval = 45) -> ServerStore {
        ServerStore(servers: [a, b], makeFeed: { _ in FakeFeed() }, now: { clock.now }, staleAfter: limit)
    }

    func testServerConfigEndpoint() {
        XCTAssertEqual(a.endpoint, BridgeEndpoint(baseURL: a.baseURL, hostName: "server1"))
        XCTAssertEqual(a.id, "linux")
    }

    func testMergesSnapshotsKeyedByServerAndTerminal() async {
        let clock = StoreClock(); let s = store(clock)
        // Same terminal id on two servers must not collide.
        await s.apply(.connected, from: "linux")
        await s.apply(.connected, from: "mac")
        await s.apply(.message(snapshot(server: "linux", sessions: [session("t1", server: "linux"), session("t2", state: "waiting", server: "linux")])), from: "linux")
        await s.apply(.message(snapshot(server: "mac", sessions: [session("t1", state: "done", server: "mac")])), from: "mac")
        let all = await s.sessions()
        XCTAssertEqual(all.map(\.key), [SessionKey(server: "linux", terminalId: "t1"),
                                         SessionKey(server: "linux", terminalId: "t2"),
                                         SessionKey(server: "mac", terminalId: "t1")])
        let linux1 = await s.session(SessionKey(server: "linux", terminalId: "t1"))
        let mac1 = await s.session(SessionKey(server: "mac", terminalId: "t1"))
        XCTAssertEqual(linux1?.indicator, Indicator(role: .green))
        XCTAssertEqual(mac1?.indicator, Indicator(role: .white))
        let linux2 = await s.session(SessionKey(server: "linux", terminalId: "t2"))
        XCTAssertEqual(linux2?.indicator, Indicator(role: .amber, blinking: true))
        let missing = await s.session(SessionKey(server: "mac", terminalId: "t2"))
        XCTAssertNil(missing)
    }

    func testSnapshotReplacesAndChangesUpsertAndRemove() async {
        let clock = StoreClock(); let s = store(clock)
        await s.apply(.connected, from: "linux")
        await s.apply(.message(snapshot(server: "linux", sessions: [session("t1", server: "linux"), session("t2", server: "linux")])), from: "linux")
        await s.apply(.message(changes(upsert: [session("t1", state: "done", server: "linux"), session("t3", server: "linux")], removed: ["t2"])), from: "linux")
        var ids = await s.sessions(of: "linux").map(\.key.terminalId)
        XCTAssertEqual(ids, ["t1", "t3"])
        let t1 = await s.session(SessionKey(server: "linux", terminalId: "t1"))
        XCTAssertEqual(t1?.session.state, .done)
        await s.apply(.message(snapshot(server: "linux", sessions: [session("t9", server: "linux")])), from: "linux")
        ids = await s.sessions(of: "linux").map(\.key.terminalId)
        XCTAssertEqual(ids, ["t9"])
    }

    func testOneServerSilentDimsOnlyItsOwnSessions() async {
        let clock = StoreClock(); let s = store(clock)
        for n in ["linux", "mac"] {
            await s.apply(.connected, from: n)
            await s.apply(.message(snapshot(server: n, sessions: [session("t1", server: n)])), from: n)
        }
        var d = await s.isStale(server: "linux"), m = await s.isStale(server: "mac")
        XCTAssertFalse(d); XCTAssertFalse(m)

        clock.advance(30)
        await s.apply(.message(heartbeat), from: "mac")      // only the mac keeps talking
        clock.advance(20)                                      // linux: 50 s of silence, mac: 20 s
        d = await s.isStale(server: "linux"); m = await s.isStale(server: "mac")
        XCTAssertTrue(d); XCTAssertFalse(m)
        let all = await s.sessions()
        XCTAssertEqual(all.first { $0.key.server == "linux" }?.indicator, Indicator(role: .green, dimmed: true))
        XCTAssertEqual(all.first { $0.key.server == "mac" }?.indicator, Indicator(role: .green))
        // The socket still looks open: the status says stale without an error.
        let st = await s.status(of: "linux")
        XCTAssertEqual(st?.connected, true)
        XCTAssertEqual(st?.stale, true)
        XCTAssertNil(st?.lastError)
    }

    func testSilenceLimitIsExactAndAnyMessageResetsIt() async {
        let clock = StoreClock(); let s = store(clock, limit: 45)
        await s.apply(.connected, from: "linux")
        await s.apply(.message(snapshot(server: "linux", sessions: [session("t1", server: "linux")])), from: "linux")
        clock.advance(45)
        var d = await s.isStale(server: "linux")
        XCTAssertFalse(d, "exactly at the limit is not yet stale")
        clock.advance(0.5)
        d = await s.isStale(server: "linux")
        XCTAssertTrue(d)
        // Each kind of message counts as proof of life.
        let frame = StreamClient.decode("""
        {"v":1,"type":"frame","terminal_id":"t1","seq":1,"full":true,"cols":80,"rows":24,"mode":"live","encoding":"vt","bytes":"aGk="}
        """)
        let pong = StreamMessage.pong(PongMessage(id: "x"))
        for message in [heartbeat, changes(), pong, frame!] {
            clock.advance(40)
            await s.apply(.message(message), from: "linux")
            clock.advance(40)
            d = await s.isStale(server: "linux")
            XCTAssertFalse(d)
        }
        // An event that is not a message (connecting / connected) does not count.
        clock.advance(10)
        await s.apply(.connected, from: "linux")
        d = await s.isStale(server: "linux")
        XCTAssertTrue(d)
    }

    func testDisconnectDimsAtOnceKeepsLastStateAndRecoversOnSnapshot() async {
        let clock = StoreClock(); let s = store(clock)
        for n in ["linux", "mac"] {
            await s.apply(.connected, from: n)
            await s.apply(.message(snapshot(server: n, sessions: [session("t1", state: "waiting", server: n)])), from: n)
        }
        await s.apply(.disconnected(.transport("down"), retryIn: 1), from: "mac")
        let mac = await s.session(SessionKey(server: "mac", terminalId: "t1"))
        XCTAssertEqual(mac?.indicator, Indicator(role: .amber, blinking: false, dimmed: true), "dimmed never blinks")
        XCTAssertEqual(mac?.session.state, .waiting, "last known state is kept")
        let linux = await s.session(SessionKey(server: "linux", terminalId: "t1"))
        XCTAssertEqual(linux?.indicator, Indicator(role: .amber, blinking: true))
        var st = await s.status(of: "mac")
        XCTAssertEqual(st?.lastError, .transport("down"))
        XCTAssertEqual(st?.indicator, Indicator(role: .red, dimmed: true))

        // Reconnected but no message yet: still stale. The snapshot makes it live.
        await s.apply(.connected, from: "mac")
        clock.advance(100)
        var stale = await s.isStale(server: "mac")
        XCTAssertTrue(stale)
        await s.apply(.message(snapshot(server: "mac", sessions: [session("t1", state: "done", server: "mac")])), from: "mac")
        stale = await s.isStale(server: "mac")
        XCTAssertFalse(stale)
        st = await s.status(of: "mac")
        XCTAssertNil(st?.lastError)
        XCTAssertEqual(st?.indicator, Indicator(role: .green))
    }

    func testUnreachableServerBlockDims() async {
        let clock = StoreClock(); let s = store(clock)
        await s.apply(.connected, from: "linux")
        await s.apply(.message(snapshot(server: "linux", reachable: false, sessions: [session("t1", server: "linux")])), from: "linux")
        let stale = await s.isStale(server: "linux")
        XCTAssertTrue(stale)
        let st = await s.status(of: "linux")
        XCTAssertEqual(st?.indicator, Indicator(role: .red, dimmed: true))
    }

    func testBridgeStaleFlagStillDimsOnALiveServer() async {
        let clock = StoreClock(); let s = store(clock)
        await s.apply(.connected, from: "linux")
        await s.apply(.message(snapshot(server: "linux", sessions: [session("t1", server: "linux", stale: true)])), from: "linux")
        let t1 = await s.session(SessionKey(server: "linux", terminalId: "t1"))
        XCTAssertEqual(t1?.serverStale, false)
        XCTAssertEqual(t1?.indicator.dimmed, true)
    }

    func testNeverHeardAndUnknownServersAreStale() async {
        let clock = StoreClock(); let s = store(clock)
        var stale = await s.isStale(server: "linux")
        XCTAssertTrue(stale)
        stale = await s.isStale(server: "nope")
        XCTAssertTrue(stale)
        await s.apply(.connected, from: "nope")      // ignored, no crash
        let st = await s.status(of: "nope")
        XCTAssertNil(st)
        let statuses = await s.statuses()
        XCTAssertEqual(statuses.map(\.config.name), ["linux", "mac"])
    }

    func testDuplicateServerNamesKeepTheFirst() async {
        let dup = ServerConfig(name: "linux", baseURL: URL(string: "http://example.invalid")!)
        let s = ServerStore(servers: [a, dup, b])
        XCTAssertEqual(s.servers, [a, b])
    }

    func testUpdatesYieldOnDataChangesOnly() async {
        let clock = StoreClock(); let s = store(clock)
        var it = s.updates.makeAsyncIterator()
        await s.apply(.connecting, from: "linux")                    // no update
        await s.apply(.connected, from: "linux")
        let first = await it.next()
        XCTAssertEqual(first, 1)
        await s.apply(.message(heartbeat), from: "linux")
        let second = await it.next()
        XCTAssertEqual(second, 2)
    }

    func testStartReadsFeedsAndStopStopsThem() async throws {
        let clock = StoreClock(); let feeds = Feeds()
        let s = ServerStore(servers: [a, b], makeFeed: { feeds.make($0) }, now: { clock.now })
        await s.start()
        await s.start()   // second call does nothing
        XCTAssertEqual(feeds["linux"]?.started, 1)
        XCTAssertEqual(feeds["mac"]?.started, 1)
        feeds["linux"]!.push(.connected)
        feeds["linux"]!.push(.message(snapshot(server: "linux", sessions: [session("t1", server: "linux")])))
        feeds["mac"]!.push(.connected)
        feeds["mac"]!.push(.disconnected(.tooManySockets, retryIn: 30))
        for _ in 0..<300 {
            let n = await s.sessions().count
            let mac = await s.status(of: "mac")?.lastError
            if n == 1 && mac != nil { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        let all = await s.sessions()
        XCTAssertEqual(all.map(\.key), [SessionKey(server: "linux", terminalId: "t1")])
        let macErr = await s.status(of: "mac")?.lastError
        XCTAssertEqual(macErr, .tooManySockets)
        await s.stop()
        XCTAssertEqual(feeds["linux"]?.stopped, 1)
        XCTAssertEqual(feeds["mac"]?.stopped, 1)
    }
}
