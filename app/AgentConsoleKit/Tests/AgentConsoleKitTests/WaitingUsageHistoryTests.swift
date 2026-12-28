import XCTest
import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
@testable import AgentConsoleKit

/// SK4: waiting recommended / seen, and usage history.
final class WaitingUsageHistoryTests: XCTestCase {
    let base = URL(string: "http://100.100.100.60:8765")!

    func item(_ json: String) throws -> WaitingItem {
        try JSONDecoder().decode(WaitingItem.self, from: Data(json.utf8))
    }

    func testOptionListFlagsTheRecommendedOne() throws {
        let i = try item(#"{"id":"w","status":"open","kind":"decision","from":"e","options":["A","B"],"recommended":"B","seen_at":5.0,"seen_by":"iPhone"}"#)
        XCTAssertEqual(i.optionList, [WaitingOption(id: "A", recommended: false), WaitingOption(id: "B", recommended: true)])
        XCTAssertTrue(i.isSeen)
        XCTAssertEqual(i.seenBy, "iPhone")
    }

    func testOldWaitingJSONWithoutNewFieldsStillDecodes() throws {
        let i = try item(#"{"id":"w","status":"open","kind":"question","from":"e","options":["A"]}"#)
        XCTAssertNil(i.recommended)
        XCTAssertNil(i.seenAt)
        XCTAssertNil(i.seenBy)
        XCTAssertFalse(i.isSeen)
        XCTAssertEqual(i.optionList, [WaitingOption(id: "A", recommended: false)])
        let none = try item(#"{"id":"w","status":"open","kind":"fyi","from":"e","recommended":null,"seen_at":null}"#)
        XCTAssertEqual(none.optionList, [])
    }

    func testUnknownUsageEventKind() throws {
        let json = #"{"generated_at":1,"hours":24,"readings":[{"t":1,"five_hour_pct":null,"weekly_pct":2.0}],"events":[{"t":1,"kind":"future_kind","floor":null,"five_hour_pct":1.0,"weekly_pct":null}],"skipped_lines":3}"#
        let h = try JSONDecoder().decode(UsageHistory.self, from: Data(json.utf8))
        XCTAssertEqual(h.events[0].kind, .unknown("future_kind"))
        XCTAssertEqual(h.events[0].kind.wire, "future_kind")
        XCTAssertNil(h.readings[0].fiveHourPct)
        XCTAssertEqual(h.skippedLines, 3)
    }

    func testKnownEventKinds() {
        XCTAssertEqual(UsageEventKind(wire: "floor_reached"), .floorReached)
        XCTAssertEqual(UsageEventKind(wire: "floor_cleared"), .floorCleared)
        XCTAssertEqual(UsageEventKind(wire: "pause_set"), .pauseSet)
        XCTAssertEqual(UsageEventKind(wire: "pause_cleared"), .pauseCleared)
    }

    func testPublicInits() {
        let r = UsageReading(t: 1, fiveHourPct: 2, weeklyPct: 3)
        let e = UsageEvent(t: 1, kind: .pauseSet)
        let h = UsageHistory(generatedAt: 1, hours: 24, readings: [r], events: [e])
        XCTAssertEqual(h.skippedLines, 0)
        XCTAssertNil(e.floor)
        let s = WaitingSeenResult(seen: true, already: false)
        XCTAssertNil(s.seenAt)
    }

    // MARK: client, through URLSession with a URLProtocol stub

    func stubbedClient(_ body: String) -> BridgeClient {
        StubURLProtocol.reset(handler: { _ in (200, Data(body.utf8), [:]) })
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubURLProtocol.self]
        return BridgeClient(endpoint: BridgeEndpoint(baseURL: base), session: URLSession(configuration: cfg))
    }

    func assertNoOrigin(_ r: URLRequest) {
        for name in (r.allHTTPHeaderFields ?? [:]).keys {
            let l = name.lowercased()
            XCTAssertNotEqual(l, "origin")
            XCTAssertFalse(l.hasPrefix("sec-fetch-"))
        }
    }

    func testUsageHistoryClientCall() async throws {
        let c = stubbedClient(#"{"generated_at":1,"hours":6,"readings":[],"events":[],"skipped_lines":0}"#)
        let h = try await c.usageHistory(hours: 6)
        XCTAssertEqual(h.hours, 6)
        let seen = StubURLProtocol.snapshot()
        XCTAssertEqual(seen.count, 1)
        XCTAssertEqual(seen[0].httpMethod, "GET")
        XCTAssertEqual(seen[0].url?.path, "/v1/usage/history")
        XCTAssertEqual(seen[0].url?.query, "hours=6")
        assertNoOrigin(seen[0])
    }

    func testUsageHistoryDefaultsTo24() async throws {
        let c = stubbedClient(#"{"generated_at":1,"hours":24,"readings":[],"events":[],"skipped_lines":0}"#)
        _ = try await c.usageHistory()
        XCTAssertEqual(StubURLProtocol.snapshot().first?.url?.query, "hours=24")
    }

    func testUsageHistoryChecksRangeLocally() async throws {
        let c = stubbedClient("{}")
        for bad in [0, -1, 169] {
            do { _ = try await c.usageHistory(hours: bad); XCTFail("accepted \(bad)") }
            catch let e as BridgeError {
                guard case .invalidRequest = e else { return XCTFail("\(e)") }
            }
        }
        XCTAssertEqual(StubURLProtocol.snapshot().count, 0)
        _ = try? await stubbedClient(#"{"generated_at":1,"hours":1,"readings":[],"events":[],"skipped_lines":0}"#).usageHistory(hours: 1)
        _ = try? await stubbedClient(#"{"generated_at":1,"hours":168,"readings":[],"events":[],"skipped_lines":0}"#).usageHistory(hours: 168)
    }

    func testMarkWaitingSeenClientCall() async throws {
        let c = stubbedClient(#"{"seen":true,"already":false,"seen_at":9.0,"seen_by":"iPhone"}"#)
        let r = try await c.markWaitingSeen(id: "2026-12-18-workshop-001")
        XCTAssertTrue(r.seen)
        XCTAssertFalse(r.already)
        XCTAssertEqual(r.seenBy, "iPhone")
        let seen = StubURLProtocol.snapshot()
        XCTAssertEqual(seen.count, 1)
        XCTAssertEqual(seen[0].httpMethod, "POST")
        XCTAssertEqual(seen[0].url?.path, "/v1/waiting/2026-12-18-workshop-001/seen")
        assertNoOrigin(seen[0])
    }

    func testMarkWaitingSeenReadOnly404IsHTTPError() async {
        StubURLProtocol.reset(handler: { _ in (404, Data(#"{"error":"not found"}"#.utf8), [:]) })
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubURLProtocol.self]
        let c = BridgeClient(endpoint: BridgeEndpoint(baseURL: base), session: URLSession(configuration: cfg))
        do { _ = try await c.markWaitingSeen(id: "w1"); XCTFail("no error") }
        catch let e as BridgeError {
            guard case .http(let status, _) = e else { return XCTFail("\(e)") }
            XCTAssertEqual(status, 404)
        } catch { XCTFail("\(error)") }
    }
}
