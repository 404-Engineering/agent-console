import Foundation
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

// PL2: the app taps each stream for `flow` messages and reconnects, and keeps the store's view unchanged.

private nonisolated final class FakeFeed: ServerFeed, @unchecked Sendable {
    let events: AsyncStream<StreamEvent>
    let cont: AsyncStream<StreamEvent>.Continuation
    init() {
        var c: AsyncStream<StreamEvent>.Continuation!
        events = AsyncStream { c = $0 }
        cont = c
    }
    func start() async {}
    func stop() async { cont.finish() }
}

private nonisolated final class TapRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var taps: [FlowTappingFeed.Tap] = []
    func add(_ t: FlowTappingFeed.Tap) { lock.lock(); taps.append(t); lock.unlock() }
    var all: [FlowTappingFeed.Tap] { lock.lock(); defer { lock.unlock() }; return taps }
}

@Suite("Flow tap")
struct FlowTapTests {
    private let event = FlowEvent(id: "f1", at: 1_797_606_000, from: "owner", to: "coordinator", kind: .input, source: "audit")

    @Test func tapSeesFlowAndConnectionAndPassesEverythingOn() async {
        let fake = FakeFeed()
        let rec = TapRecorder()
        let tap = FlowTappingFeed(fake) { rec.add($0) }
        await tap.start()
        fake.cont.yield(.connected)
        fake.cont.yield(.message(.flow(event)))
        fake.cont.yield(.connecting)
        fake.cont.yield(.disconnected(.closed(code: 1006), retryIn: 1))
        fake.cont.finish()
        var passed = 0
        for await _ in tap.events { passed += 1 }
        #expect(passed == 4)                                   // the store still gets every event
        let kinds = rec.all.map { t -> String in
            switch t { case .flow(let e): "flow:\(e.id)"; case .connected: "connected"; case .disconnected: "disconnected" }
        }
        #expect(kinds == ["connected", "flow:f1", "disconnected"])
    }

    @MainActor @Test func modelKeepsFlowEventsAndMarksTheServerAsSendingThem() async {
        let m = AppModel(config: AppConfig(servers: []), now: { Date(timeIntervalSince1970: 1_797_606_010) })
        #expect(m.flowServers.isEmpty)
        await m.handle(.flow(event), server: "Mac")
        await m.handle(.flow(event), server: "Mac")           // the same id twice: kept once
        #expect(m.flowLog.events.count == 1)
        #expect(m.flowServers == ["Mac"])
    }
}
