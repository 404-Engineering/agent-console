import Foundation
import os
import AgentConsoleKit

/// Passes a server's stream events on to the Kit's `ServerStore` unchanged, and tells the app about the two
/// things the store does not keep: `flow` messages (FL1) and a (re)connect, which is when the app
/// backfills with `GET /v1/flow`. The Kit is the Linux server's, so the app taps the feed instead of changing it.
nonisolated final class FlowTappingFeed: ServerFeed, @unchecked Sendable {
    enum Tap: Sendable { case flow(FlowEvent), connected, disconnected }

    let events: AsyncStream<StreamEvent>
    private let inner: any ServerFeed
    private let continuation: AsyncStream<StreamEvent>.Continuation
    private let onTap: @Sendable (Tap) -> Void
    private let pump = OSAllocatedUnfairLock<Task<Void, Never>?>(initialState: nil)

    init(_ inner: any ServerFeed, onTap: @escaping @Sendable (Tap) -> Void) {
        self.inner = inner
        self.onTap = onTap
        var c: AsyncStream<StreamEvent>.Continuation!
        self.events = AsyncStream(bufferingPolicy: .unbounded) { c = $0 }
        self.continuation = c
    }

    func start() async {
        let source = inner.events
        let task = Task { [continuation, onTap] in
            for await event in source {
                switch event {
                case .message(.flow(let e)): onTap(.flow(e))
                case .connected: onTap(.connected)
                case .disconnected: onTap(.disconnected)
                default: break
                }
                // A flow message only proves the link is alive to the store, as before.
                continuation.yield(event)
            }
            continuation.finish()
        }
        pump.withLock { $0 = task }
        await inner.start()
    }

    func stop() async {
        let task = pump.withLock { t -> Task<Void, Never>? in defer { t = nil }; return t }
        task?.cancel()
        await inner.stop()
        continuation.finish()
    }
}

/// A weak reference a `@Sendable` closure can hold; it is only read on the main actor.
nonisolated final class WeakModel: @unchecked Sendable {
    nonisolated(unsafe) weak var model: AppModel?
    @MainActor init(_ model: AppModel) { self.model = model }
}

/// The flow events the app holds: the last hour, newest 500, no duplicates by id.
nonisolated struct FlowLog: Equatable, Sendable {
    static let keep: TimeInterval = 3600
    static let cap = 500
    private(set) var events: [FlowEvent] = []

    mutating func add(_ new: [FlowEvent], now: Date) {
        let known = Set(events.map(\.id))
        for e in new where !known.contains(e.id) && !events.contains(where: { $0.id == e.id }) { events.append(e) }
        prune(now: now)
    }

    mutating func prune(now: Date) {
        let cutoff = now.timeIntervalSince1970 - Self.keep
        events = events.filter { $0.at >= cutoff }.sorted { $0.at < $1.at }
        if events.count > Self.cap { events.removeFirst(events.count - Self.cap) }
    }

    /// The newest event time, for `GET /v1/flow?since=` (nil when empty).
    var latest: Double? { events.last?.at }
}
