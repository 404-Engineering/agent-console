import Foundation

/// Colour roles for state LEDs. The app maps each role to a real colour; this
/// package has no SwiftUI. `unlit` is an LED that is off (idle, no source).
public enum ColourRole: String, Sendable, Equatable, Hashable, CaseIterable {
    case unlit, green, amber, white, red
}

/// What one LED shows.
public struct Indicator: Sendable, Equatable, Hashable {
    public var role: ColourRole
    public var blinking: Bool
    public var dimmed: Bool

    public init(role: ColourRole, blinking: Bool = false, dimmed: Bool = false) {
        self.role = role
        self.blinking = blinking
        self.dimmed = dimmed
    }

    /// The same LED, dimmed. A dimmed LED never blinks: stale data must not
    /// look like a live request for attention.
    public func dimmedCopy() -> Indicator {
        Indicator(role: role, blinking: false, dimmed: true)
    }
}

/// Pure state-to-LED rules (plan sections 3 and 10; mockup round 3).
///
/// Round 3 LED rules: needs-you amber blinking, working green, idle unlit,
/// done white, failed red, missed red, late amber.
public enum IndicatorRules {
    /// Default staleness limit for a server reading, in seconds. The bridge
    /// sends a heartbeat after 15 s of silence (API.md), so 45 s is three
    /// missed beats. Callers may pass another limit; Usage uses its own 30 min.
    public static let defaultServerStaleAfter: TimeInterval = 45
    /// A usage reading older than this is `stale` (API.md, usage).
    public static let usageStaleAfter: TimeInterval = 30 * 60

    // MARK: staleness

    /// True when a reading taken at `takenAt` (epoch seconds) is older than
    /// `limit` at `now`. A missing time counts as stale. A time in the future
    /// (clock skew) is not stale.
    public static func isStale(takenAt: Double?, now: Date, limit: TimeInterval) -> Bool {
        guard let takenAt else { return true }
        return now.timeIntervalSince1970 - takenAt > limit
    }

    // MARK: sessions and departments

    /// Base LED for a derived state, before dimming.
    /// - gone: red (the agent is lost, as "failed").
    /// - blocked_approval, waiting: amber blinking (needs you).
    /// - stalled: amber, steady (needs a look, but nothing is asking).
    /// - working: green. done: white. idle: unlit. unknown: unlit.
    public static func base(for state: AgentState, mayBeWaiting: Bool = false) -> Indicator {
        switch state {
        case .gone: Indicator(role: .red)
        case .blockedApproval, .waiting: Indicator(role: .amber, blinking: true)
        case .stalled: Indicator(role: .amber)
        case .working: Indicator(role: .green)
        case .done: Indicator(role: .white)
        case .idle: mayBeWaiting ? Indicator(role: .amber, blinking: true) : Indicator(role: .unlit)
        case .unknown: Indicator(role: .unlit)
        }
    }

    /// LED for a state with an explicit stale flag.
    public static func indicator(state: AgentState, mayBeWaiting: Bool = false, stale: Bool = false) -> Indicator {
        let i = base(for: state, mayBeWaiting: mayBeWaiting)
        return stale ? i.dimmedCopy() : i
    }

    /// LED for a session. It is dimmed when the bridge flagged it `stale`, or
    /// when its server was last heard from more than `staleAfter` seconds ago
    /// (`serverLastSeen`, epoch seconds; pass nil to skip that check).
    public static func indicator(
        for session: Session, serverLastSeen: Double? = nil, checkServer: Bool = false,
        now: Date, staleAfter: TimeInterval = defaultServerStaleAfter
    ) -> Indicator {
        let serverStale = checkServer && isStale(takenAt: serverLastSeen, now: now, limit: staleAfter)
        return indicator(state: session.state, mayBeWaiting: session.mayBeWaiting,
                         stale: session.stale || serverStale)
    }

    /// Precedence for "the worst state wins" (plan section 3: the derived-state
    /// priority order). Lower number = worse.
    public static func severity(of state: AgentState) -> Int {
        switch state {
        case .gone: 0
        case .blockedApproval: 1
        case .waiting: 2
        case .stalled: 3
        case .working: 4
        case .done: 5
        case .idle: 6
        case .unknown: 7
        }
    }

    /// Roll a list of states up to one. Empty means idle.
    public static func rollUp(_ states: [AgentState]) -> AgentState {
        states.min { severity(of: $0) < severity(of: $1) } ?? .idle
    }

    /// LED for a department: the worst session state wins. Dimmed only when
    /// every session is stale (a live session still tells the truth); a
    /// department with no sessions is an unlit LED.
    public static func indicator(forDepartmentSessions sessions: [Session]) -> Indicator {
        guard !sessions.isEmpty else { return Indicator(role: .unlit) }
        let live = sessions.filter { !$0.stale }
        if live.isEmpty {
            let worst = rollUp(sessions.map(\.state))
            let may = sessions.contains { $0.state == worst && $0.mayBeWaiting }
            return indicator(state: worst, mayBeWaiting: may, stale: true)
        }
        // A live session whose may-be-waiting flag outranks a quieter state.
        let worst = live.min { lhs, rhs in
            effectiveSeverity(lhs) < effectiveSeverity(rhs)
        }!
        return indicator(state: worst.state, mayBeWaiting: worst.mayBeWaiting)
    }

    private static func effectiveSeverity(_ s: Session) -> Double {
        if case .idle = s.state, s.mayBeWaiting { return Double(severity(of: .waiting)) }
        return Double(severity(of: s.state))
    }

    // MARK: jobs

    /// Job status LED: ok white (done), running green, pending unlit, late
    /// amber, missed red, failed red, unknown unlit.
    public static func indicator(for status: JobStatus) -> Indicator {
        switch status {
        case .ok: Indicator(role: .white)
        case .running: Indicator(role: .green)
        case .pending: Indicator(role: .unlit)
        case .late: Indicator(role: .amber)
        case .missed, .failed: Indicator(role: .red)
        case .unknown: Indicator(role: .unlit)
        }
    }

    // MARK: servers and usage

    /// Server LED: green when reachable and recently seen, red when
    /// unreachable (dimmed, showing the last known state), amber-dimmed never.
    public static func indicator(for server: Server, now: Date,
                                 staleAfter: TimeInterval = defaultServerStaleAfter) -> Indicator {
        if !server.reachable { return Indicator(role: .red, dimmed: true) }
        if isStale(takenAt: server.lastSeen, now: now, limit: staleAfter) {
            return Indicator(role: .green, dimmed: true)
        }
        return Indicator(role: .green)
    }

    /// Usage LED. At a floor or paused: red. Otherwise green. No source:
    /// unlit. A `stale` reading (state `.stale`, or older than 30 min at
    /// `now`) is dimmed; it shows but never decides a pause (API.md).
    public static func indicator(for usage: Usage, now: Date) -> Indicator {
        if case .noSource = usage.state { return Indicator(role: .unlit) }
        let stale: Bool
        if case .stale = usage.state { stale = true }
        else { stale = isStale(takenAt: usage.takenAt, now: now, limit: usageStaleAfter) }
        let base = (!usage.atFloor.isEmpty || usage.paused) ? Indicator(role: .red) : Indicator(role: .green)
        return stale ? base.dimmedCopy() : base
    }
}
