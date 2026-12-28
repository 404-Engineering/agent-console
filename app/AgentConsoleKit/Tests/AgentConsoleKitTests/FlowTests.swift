import XCTest
import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
@testable import AgentConsoleKit

/// SK5b: flow events, the `flow` stream message, `BridgeClient.flow(since:)` and Coordinator's node state.
final class FlowTests: XCTestCase {
    let base = URL(string: "http://100.100.100.60:8765")!

    func real(_ name: String) throws -> Data {
        let url = try XCTUnwrap(Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures/real"))
        return try Data(contentsOf: url)
    }

    // MARK: models

    func testFlowKindsDecodeAndRoundTrip() throws {
        for (wire, kind) in [("spawn", FlowKind.spawn), ("input", .input), ("waiting_new", .waitingNew),
                             ("waiting_answer", .waitingAnswer), ("job_fire", .jobFire)] {
            XCTAssertEqual(FlowKind(wire: wire), kind)
            XCTAssertEqual(kind.wire, wire)
        }
    }

    func testUnknownFlowKindDecodesToUnknown() throws {
        let json = #"{"id":"x1","at":5.5,"from":"coordinator","to":"owner","kind":"telepathy","source":"future"}"#
        let e = try JSONDecoder().decode(FlowEvent.self, from: Data(json.utf8))
        XCTAssertEqual(e.kind, .unknown("telepathy"))
        XCTAssertEqual(e.kind.wire, "telepathy")
        XCTAssertEqual(e, FlowEvent(id: "x1", at: 5.5, from: "coordinator", to: "owner", kind: .unknown("telepathy"), source: "future"))
    }

    func testRealFlowPageAndStreamMessage() throws {
        let page = try JSONDecoder().decode(FlowPage.self, from: real("flow"))
        XCTAssertEqual(page.total, 1)
        XCTAssertEqual(page.events.count, 1)
        XCTAssertEqual(page.events[0].kind, .waitingNew)
        XCTAssertEqual(page.events[0].to, "owner")
        let msg = try JSONDecoder().decode(StreamMessage.self, from: real("stream_flow"))
        XCTAssertEqual(msg, .flow(page.events[0]))
    }

    // MARK: Coordinator's node

    func testRealGraphCoordinatorNodeNotFound() throws {
        let g = try JSONDecoder().decode(GraphResponse.self, from: real("graph"))
        let coordinator = try XCTUnwrap(g.nodes.first { $0.id == "coordinator" })
        XCTAssertEqual(coordinator.kind, .coordinator)
        XCTAssertNil(coordinator.state)
        XCTAssertNil(coordinator.sessionId)
        XCTAssertNil(coordinator.paneId)
        XCTAssertNil(coordinator.terminalId)
        XCTAssertNil(coordinator.serverId)
    }

    func testCoordinatorNodeFound() throws {
        let json = #"""
        {"source":"fixed","state":"working","server_id":"linux","terminal_id":"term_h1","pane_id":"w3:p1",
         "session_id":"session:linux:term_h1","id":"coordinator","kind":"coordinator","label":"Coordinator"}
        """#
        let n = try JSONDecoder().decode(GraphNode.self, from: Data(json.utf8))
        XCTAssertEqual(n.state, .working)
        XCTAssertEqual(n.serverId, "linux")
        XCTAssertEqual(n.terminalId, "term_h1")
        XCTAssertEqual(n.paneId, "w3:p1")
        XCTAssertEqual(n.sessionId, "session:linux:term_h1")
    }

    // MARK: BridgeClient.flow(since:)

    func testFlowSinceThroughURLProtocolStubHasNoOrigin() async throws {
        let body = try real("flow")
        StubURLProtocol.reset(handler: { _ in (200, body, [:]) })
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubURLProtocol.self]
        let client = BridgeClient(endpoint: BridgeEndpoint(baseURL: base), session: URLSession(configuration: cfg))
        let page = try await client.flow(since: 1797605000.5)
        _ = try await client.flow()
        XCTAssertEqual(page.events.count, 1)
        let seen = StubURLProtocol.snapshot()
        XCTAssertEqual(seen.count, 2)
        XCTAssertEqual(seen[0].url?.path, "/v1/flow")
        XCTAssertEqual(seen[0].url?.query, "since=1797605000.5")
        XCTAssertNil(seen[1].url?.query)
        for r in seen {
            for name in (r.allHTTPHeaderFields ?? [:]).keys {
                let l = name.lowercased()
                XCTAssertNotEqual(l, "origin")
                XCTAssertFalse(l.hasPrefix("sec-fetch-"))
            }
            XCTAssertEqual(r.httpMethod, "GET")
        }
    }

    // MARK: stream

    func testFlowMessageDelivered() {
        let text = String(decoding: (try? real("stream_flow")) ?? Data(), as: UTF8.self)
        guard case .flow(let e)? = StreamClient.decode(text) else { return XCTFail("not a flow message") }
        XCTAssertEqual(e.id, "waiting:2026-12-18-workshop-001")
    }

    func testUnknownMessageTypeIsIgnoredNotAnError() {
        let decoded = StreamClient.decode(#"{"v":1,"type":"from_the_future","x":1}"#)
        XCTAssertEqual(decoded, .unknown(type: "from_the_future"))
        // A flow-typed frame that is malformed is skipped rather than thrown.
        XCTAssertNil(StreamClient.decode(#"{"v":1,"type":"flow","id":"a"}"#))
    }
}
