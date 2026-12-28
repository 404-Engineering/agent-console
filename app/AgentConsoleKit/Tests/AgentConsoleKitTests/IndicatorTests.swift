import XCTest
@testable import AgentConsoleKit

final class IndicatorTests: XCTestCase {
    let now = Date(timeIntervalSince1970: 1_800_000_000)

    func session(_ state: String, stale: Bool = false, maybe: Bool = false) throws -> Session {
        let json = #"{"server_id":"linux","terminal_id":"t","state":"\#(state)","stale":\#(stale),"may_be_waiting":\#(maybe)}"#
        return try JSONDecoder().decode(Session.self, from: Data(json.utf8))
    }

    func server(reachable: Bool, lastSeen: Double?) throws -> Server {
        let ls = lastSeen.map { ",\"last_seen\":\($0)" } ?? ""
        let json = #"{"id":"linux","name":"Linux","reachable":\#(reachable)\#(ls)}"#
        return try JSONDecoder().decode(Server.self, from: Data(json.utf8))
    }

    func ind(_ s: String) throws -> Indicator { IndicatorRules.indicator(for: try session(s), now: now) }

    // MARK: every state

    func testEveryState() throws {
        XCTAssertEqual(try ind("gone"), Indicator(role: .red))
        XCTAssertEqual(try ind("blocked_approval"), Indicator(role: .amber, blinking: true))
        XCTAssertEqual(try ind("waiting"), Indicator(role: .amber, blinking: true))
        XCTAssertEqual(try ind("stalled"), Indicator(role: .amber))
        XCTAssertEqual(try ind("working"), Indicator(role: .green))
        XCTAssertEqual(try ind("done"), Indicator(role: .white))
        XCTAssertEqual(try ind("idle"), Indicator(role: .unlit))
        XCTAssertEqual(try ind("something_new"), Indicator(role: .unlit))
    }

    func testIdleMayBeWaitingBlinksAmber() throws {
        let s = try session("idle", maybe: true)
        XCTAssertEqual(IndicatorRules.indicator(for: s, now: now), Indicator(role: .amber, blinking: true))
        // The flag does not change other states.
        let w = try session("working", maybe: true)
        XCTAssertEqual(IndicatorRules.indicator(for: w, now: now), Indicator(role: .green))
    }

    func testJobStatuses() {
        XCTAssertEqual(IndicatorRules.indicator(for: .ok), Indicator(role: .white))
        XCTAssertEqual(IndicatorRules.indicator(for: .running), Indicator(role: .green))
        XCTAssertEqual(IndicatorRules.indicator(for: .pending), Indicator(role: .unlit))
        XCTAssertEqual(IndicatorRules.indicator(for: .late), Indicator(role: .amber))
        XCTAssertEqual(IndicatorRules.indicator(for: .missed), Indicator(role: .red))
        XCTAssertEqual(IndicatorRules.indicator(for: .failed), Indicator(role: .red))
        XCTAssertEqual(IndicatorRules.indicator(for: .unknown("x")), Indicator(role: .unlit))
    }

    // MARK: precedence

    func testRollUpWorstWins() {
        XCTAssertEqual(IndicatorRules.rollUp([.idle, .done, .working]), .working)
        XCTAssertEqual(IndicatorRules.rollUp([.working, .stalled]), .stalled)
        XCTAssertEqual(IndicatorRules.rollUp([.stalled, .waiting, .working]), .waiting)
        XCTAssertEqual(IndicatorRules.rollUp([.waiting, .blockedApproval]), .blockedApproval)
        XCTAssertEqual(IndicatorRules.rollUp([.blockedApproval, .gone, .idle]), .gone)
        XCTAssertEqual(IndicatorRules.rollUp([]), .idle)
        XCTAssertEqual(IndicatorRules.rollUp([.unknown("x"), .idle]), .idle)
    }

    func testDepartmentIndicator() throws {
        let i = IndicatorRules.indicator(forDepartmentSessions:
            [try session("idle"), try session("working"), try session("waiting")])
        XCTAssertEqual(i, Indicator(role: .amber, blinking: true))
        XCTAssertEqual(IndicatorRules.indicator(forDepartmentSessions: []), Indicator(role: .unlit))
        // May-be-waiting idle outranks working.
        let m = IndicatorRules.indicator(forDepartmentSessions:
            [try session("working"), try session("idle", maybe: true)])
        XCTAssertEqual(m, Indicator(role: .amber, blinking: true))
    }

    func testDepartmentStaleOnlyWhenAllStale() throws {
        // A stale gone session does not drown a live working one.
        let mixed = IndicatorRules.indicator(forDepartmentSessions:
            [try session("gone", stale: true), try session("working")])
        XCTAssertEqual(mixed, Indicator(role: .green))
        let all = IndicatorRules.indicator(forDepartmentSessions:
            [try session("waiting", stale: true), try session("working", stale: true)])
        XCTAssertEqual(all, Indicator(role: .amber, blinking: false, dimmed: true))
    }

    // MARK: staleness

    func testStaleFlagDimsAndStopsBlinking() throws {
        let s = try session("blocked_approval", stale: true)
        XCTAssertEqual(IndicatorRules.indicator(for: s, now: now),
                       Indicator(role: .amber, blinking: false, dimmed: true))
        let r = try session("gone", stale: true)
        XCTAssertEqual(IndicatorRules.indicator(for: r, now: now), Indicator(role: .red, dimmed: true))
    }

    func testServerAgeDimsSessionWithInjectedNow() throws {
        let s = try session("working")
        let t = now.timeIntervalSince1970
        let fresh = IndicatorRules.indicator(for: s, serverLastSeen: t - 10, checkServer: true, now: now)
        XCTAssertFalse(fresh.dimmed)
        let atLimit = IndicatorRules.indicator(for: s, serverLastSeen: t - 45, checkServer: true, now: now)
        XCTAssertFalse(atLimit.dimmed)
        let old = IndicatorRules.indicator(for: s, serverLastSeen: t - 46, checkServer: true, now: now)
        XCTAssertEqual(old, Indicator(role: .green, dimmed: true))
        let never = IndicatorRules.indicator(for: s, serverLastSeen: nil, checkServer: true, now: now)
        XCTAssertTrue(never.dimmed)
        // The limit is a parameter.
        let custom = IndicatorRules.indicator(for: s, serverLastSeen: t - 100, checkServer: true, now: now, staleAfter: 120)
        XCTAssertFalse(custom.dimmed)
        // Not checked unless asked.
        XCTAssertFalse(IndicatorRules.indicator(for: s, serverLastSeen: nil, now: now).dimmed)
    }

    func testIsStaleEdges() {
        XCTAssertTrue(IndicatorRules.isStale(takenAt: nil, now: now, limit: 10))
        XCTAssertFalse(IndicatorRules.isStale(takenAt: now.timeIntervalSince1970 + 5, now: now, limit: 10))
    }

    func testServerIndicator() throws {
        let t = now.timeIntervalSince1970
        XCTAssertEqual(IndicatorRules.indicator(for: try server(reachable: true, lastSeen: t - 5), now: now),
                       Indicator(role: .green))
        XCTAssertEqual(IndicatorRules.indicator(for: try server(reachable: true, lastSeen: t - 600), now: now),
                       Indicator(role: .green, dimmed: true))
        XCTAssertEqual(IndicatorRules.indicator(for: try server(reachable: false, lastSeen: t - 5), now: now),
                       Indicator(role: .red, dimmed: true))
    }

    func testUsageIndicator() throws {
        let t = now.timeIntervalSince1970
        func usage(_ state: String, taken: Double?, floor: [String] = [], paused: Bool = false) throws -> Usage {
            let tk = taken.map { "\($0)" } ?? "null"
            let fl = floor.map { "\"\($0)\"" }.joined(separator: ",")
            let json = #"{"generated_at":\#(t),"state":"\#(state)","taken_at":\#(tk),"at_floor":[\#(fl)],"pause_recommended":false,"paused":\#(paused),"floors":{"weekly_pct":85.0,"five_hour_pct":80.0}}"#
            return try JSONDecoder().decode(Usage.self, from: Data(json.utf8))
        }
        XCTAssertEqual(IndicatorRules.indicator(for: try usage("ok", taken: t - 60), now: now), Indicator(role: .green))
        XCTAssertEqual(IndicatorRules.indicator(for: try usage("ok", taken: t - 60, floor: ["weekly"]), now: now), Indicator(role: .red))
        XCTAssertEqual(IndicatorRules.indicator(for: try usage("ok", taken: t - 60, paused: true), now: now), Indicator(role: .red))
        XCTAssertEqual(IndicatorRules.indicator(for: try usage("stale", taken: t - 4000), now: now), Indicator(role: .green, dimmed: true))
        // An old reading dims even if the bridge said ok.
        XCTAssertTrue(IndicatorRules.indicator(for: try usage("ok", taken: t - 1801), now: now).dimmed)
        XCTAssertFalse(IndicatorRules.indicator(for: try usage("ok", taken: t - 1800), now: now).dimmed)
        XCTAssertEqual(IndicatorRules.indicator(for: try usage("no_source", taken: nil), now: now), Indicator(role: .unlit))
    }
}
