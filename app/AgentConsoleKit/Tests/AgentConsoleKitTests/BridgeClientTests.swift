import XCTest
@testable import AgentConsoleKit
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// Records every request and answers from a queue. No network.
final class FakeTransport: HTTPTransport, @unchecked Sendable {
    struct Reply { var status: Int; var body: Data; var headers: [String: String] }
    private let lock = NSLock()
    private var replies: [Reply] = []
    private var seen: [URLRequest] = []

    func enqueue(_ status: Int, _ body: Data = Data(), headers: [String: String] = [:]) {
        lock.lock(); replies.append(Reply(status: status, body: body, headers: headers)); lock.unlock()
    }
    var requests: [URLRequest] { lock.lock(); defer { lock.unlock() }; return seen }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let reply: Reply = lock.withLock {
            seen.append(request)
            return replies.isEmpty ? Reply(status: 500, body: Data(), headers: [:]) : replies.removeFirst()
        }
        let resp = HTTPURLResponse(url: request.url!, statusCode: reply.status, httpVersion: "HTTP/1.1", headerFields: reply.headers)!
        return (reply.body, resp)
    }
}

/// A `URLProtocol` stub for the real-URLSession path.
final class StubURLProtocol: URLProtocol, @unchecked Sendable {
    nonisolated(unsafe) static var handler: (@Sendable (URLRequest) -> (Int, Data, [String: String]))?
    nonisolated(unsafe) static var seen: [URLRequest] = []
    static let lock = NSLock()

    static func reset(handler: @escaping @Sendable (URLRequest) -> (Int, Data, [String: String])) {
        lock.withLock { seen = []; Self.handler = handler }
    }
    static func snapshot() -> [URLRequest] { lock.withLock { seen } }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let h = Self.lock.withLock { Self.seen.append(request); return Self.handler }
        let (status, body, headers) = h?(request) ?? (500, Data(), [:])
        let resp = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

final class BridgeClientTests: XCTestCase {
    let base = URL(string: "http://100.100.100.60:8765")!

    func fixtureData(_ name: String) throws -> Data {
        let url = try XCTUnwrap(
            Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures"),
            "missing fixture \(name)")
        return try Data(contentsOf: url)
    }

    func make(_ t: FakeTransport, host: String? = nil, now: @escaping @Sendable () -> Date = { Date() }) -> BridgeClient {
        BridgeClient(endpoint: BridgeEndpoint(baseURL: base, hostName: host), transport: t, now: now)
    }

    func assertBrowserFree(_ r: URLRequest, file: StaticString = #filePath, line: UInt = #line) {
        for name in (r.allHTTPHeaderFields ?? [:]).keys {
            let l = name.lowercased()
            XCTAssertNotEqual(l, "origin", file: file, line: line)
            XCTAssertFalse(l.hasPrefix("sec-fetch-"), "\(name)", file: file, line: line)
            XCTAssertNotEqual(l, "referer", file: file, line: line)
        }
    }

    // MARK: reads, paths and decoding

    func testReadRoutesHitTheRightPathAndDecode() async throws {
        let cases: [(String, String, @Sendable (BridgeClient) async throws -> Void)] = [
            ("/health", "health", { _ = try await $0.health() }),
            ("/v1/whoami", "whoami", { _ = try await $0.whoami() }),
            ("/v1/state", "state", { _ = try await $0.state() }),
            ("/v1/jobs", "jobs", { _ = try await $0.jobs() }),
            ("/v1/waiting", "waiting", { _ = try await $0.waiting() }),
            ("/v1/usage", "usage", { _ = try await $0.usage() }),
            ("/v1/devices", "devices", { _ = try await $0.devices() }),
            ("/v1/pending", "pending_list", { _ = try await $0.pending() }),
            ("/v1/graph", "graph", { _ = try await $0.graph() }),
            ("/v1/kanban", "kanban", { _ = try await $0.kanban() }),
            ("/v1/alerts", "alerts", { _ = try await $0.alerts() }),
            ("/v1/journal", "journal_list", { _ = try await $0.journal() }),
            ("/v1/journal/2026-12-18", "journal_day", { _ = try await $0.journalDay("2026-12-18") }),
            ("/v1/search", "search", { _ = try await $0.search(SearchQuery()) }),
            ("/v1/transcripts/abc", "transcript", { _ = try await $0.transcript(sessionId: "abc") }),
            ("/v1/audit", "audit", { _ = try await $0.audit() }),
            ("/v1/audit/export", "audit_export_json", { _ = try await $0.auditExport(format: .json) }),
        ]
        for (path, fixture, call) in cases {
            let t = FakeTransport()
            t.enqueue(200, try fixtureData(fixture))
            try await call(make(t))
            let r = try XCTUnwrap(t.requests.first, path)
            XCTAssertEqual(r.httpMethod, "GET", path)
            XCTAssertEqual(r.url?.path, path)
        }
    }

    func testQueryParametersAreEncoded() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("search"))
        _ = try await make(t).search(SearchQuery(q: "a+b &c", department: "eng", limit: 5))
        let q = try XCTUnwrap(t.requests[0].url?.query)
        XCTAssertTrue(q.contains("q=a%2Bb%20%26c"), q)
        XCTAssertTrue(q.contains("department=eng"))
        XCTAssertTrue(q.contains("limit=5"))
    }

    func testAuditFilterRepeatsNames() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("audit"))
        _ = try await make(t).audit(AuditFilter(device: ["a", "b"], since: "2026-12-01", limit: 50))
        let q = try XCTUnwrap(t.requests[0].url?.query)
        XCTAssertEqual(q, "device=a&device=b&since=2026-12-01&limit=50")
    }

    func testGraphAndAlertsFlags() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("graph"))
        t.enqueue(200, try fixtureData("alerts"))
        let c = make(t)
        _ = try await c.graph(finished24h: true)
        _ = try await c.alerts(includeResolved: false, limit: 10, offset: 20)
        XCTAssertEqual(t.requests[0].url?.query, "finished_24h=1")
        XCTAssertEqual(t.requests[1].url?.query, "include_resolved=0&limit=10&offset=20")
    }

    // MARK: transcript cursors

    func testTranscriptPassesCursorsThroughAndReturnsThem() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("transcript"))
        t.enqueue(200, try fixtureData("transcript"))
        let c = make(t)
        let page = try await c.transcript(sessionId: "s1", subagents: true, before: "c1.AAA", limit: 50)
        XCTAssertEqual(page.beforeCursor, "c1.eyJtIjoxMjM0NX0")
        XCTAssertEqual(page.afterCursor, "c1.eyJtIjo5ODc2NX0")
        XCTAssertEqual(t.requests[0].url?.query, "subagents=1&before=c1.AAA&limit=50")
        _ = try await c.transcript(sessionId: "s1", after: page.afterCursor)
        XCTAssertEqual(t.requests[1].url?.query, "after=c1.eyJtIjo5ODc2NX0")
    }

    func testTranscriptRefusesBeforeAndAfterTogether() async {
        let t = FakeTransport()
        do {
            _ = try await make(t).transcript(sessionId: "s1", before: "x", after: "y")
            XCTFail("should throw")
        } catch let e as BridgeError {
            guard case .invalidRequest = e else { return XCTFail("\(e)") }
        } catch { XCTFail("\(error)") }
        XCTAssertTrue(t.requests.isEmpty)
    }

    func testPathSegmentsAreEscaped() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("transcript"))
        _ = try? await make(t).transcript(sessionId: "a/b c")
        XCTAssertEqual(t.requests[0].url?.absoluteString, "http://100.100.100.60:8765/v1/transcripts/a%2Fb%20c")
    }

    // MARK: headers: no Origin, no Sec-Fetch-*

    func testNoBrowserHeadersOnReadsOrWrites() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("state"))
        t.enqueue(200, try fixtureData("sent"))
        let c = make(t, host: "server1.example.ts.net")
        _ = try await c.state()
        _ = try await c.inputText(terminalId: "term_1", text: "hi")
        XCTAssertEqual(t.requests.count, 2)
        for r in t.requests {
            assertBrowserFree(r)
            XCTAssertEqual(r.value(forHTTPHeaderField: "Host"), "server1.example.ts.net")
            XCTAssertEqual(r.value(forHTTPHeaderField: "Accept"), "application/json")
            XCTAssertFalse(r.httpShouldHandleCookies)
        }
        XCTAssertNil(t.requests[0].value(forHTTPHeaderField: "Content-Type"))
        XCTAssertEqual(t.requests[1].value(forHTTPHeaderField: "Content-Type"), "application/json")
    }

    func testNoHostHeaderUnlessConfigured() async throws {
        let t = FakeTransport()
        t.enqueue(200, try fixtureData("health"))
        _ = try await make(t).health()
        XCTAssertNil(t.requests[0].value(forHTTPHeaderField: "Host"))
    }

    func testNoBrowserHeadersThroughRealURLSessionWithStub() async throws {
        let body = try fixtureData("whoami")
        StubURLProtocol.reset(handler: { _ in (200, body, [:]) })
        let cfg = URLSessionConfiguration.ephemeral
        cfg.protocolClasses = [StubURLProtocol.self]
        let client = BridgeClient(endpoint: BridgeEndpoint(baseURL: base), session: URLSession(configuration: cfg))
        _ = try await client.whoami()
        let seen = StubURLProtocol.snapshot()
        XCTAssertEqual(seen.count, 1)
        assertBrowserFree(seen[0])
        XCTAssertEqual(seen[0].url?.path, "/v1/whoami")
    }

    // MARK: writes

    func testWriteBodiesAndPaths() async throws {
        let t = FakeTransport()
        for _ in 0..<4 { t.enqueue(200, try fixtureData("sent")) }
        t.enqueue(200, try fixtureData("waiting_answer"))
        t.enqueue(200, try fixtureData("alert_ack"))
        let c = make(t)
        _ = try await c.inputText(terminalId: "term_1", text: "hi")
        _ = try await c.inputKeys(terminalId: "term_1", keys: ["esc"])
        _ = try await c.approve(terminalId: "term_1", option: "1", promptHash: "h")
        _ = try await c.stopSession(terminalId: "term_1")
        _ = try await c.answerWaiting(id: "w1", answer: "A")
        _ = try await c.ackAlert("k1")
        let r = t.requests
        XCTAssertEqual(r.map { $0.url?.path }, ["/v1/input/text", "/v1/input/keys", "/v1/approve",
                                                "/v1/sessions/term_1/stop", "/v1/waiting/w1/answer", "/v1/alerts/k1/ack"])
        XCTAssertTrue(r.allSatisfy { $0.httpMethod == "POST" })
        XCTAssertEqual(String(decoding: r[0].httpBody ?? Data(), as: UTF8.self), #"{"terminal_id":"term_1","text":"hi"}"#)
        XCTAssertEqual(String(decoding: r[2].httpBody ?? Data(), as: UTF8.self), #"{"option":"1","prompt_hash":"h","terminal_id":"term_1"}"#)
        XCTAssertEqual(String(decoding: r[4].httpBody ?? Data(), as: UTF8.self), #"{"answer":"A","expected_status":"open","tell_session":false}"#)
        r.forEach { assertBrowserFree($0) }
    }

    func testControl202IsPendingAndConfirmGivesSent() async throws {
        let t = FakeTransport()
        t.enqueue(202, try fixtureData("pending"))
        t.enqueue(200, try fixtureData("sent"))
        t.enqueue(200, try fixtureData("lifecycle_done"))
        let c = make(t)
        guard case .pending(let p) = try await c.approve(terminalId: "term_bbb1", option: "1", promptHash: "x") else {
            return XCTFail("expected pending")
        }
        XCTAssertEqual(p.id, "r4nd0m")
        guard case .sent = try await c.confirm(id: p.id, hash: p.hash) else { return XCTFail("expected sent") }
        guard case .done = try await c.confirm(id: "x", hash: "y", typedName: "sensitive") else { return XCTFail("expected done") }
        XCTAssertEqual(String(decoding: t.requests[2].httpBody ?? Data(), as: UTF8.self), #"{"hash":"y","id":"x","typed_name":"sensitive"}"#)
    }

    func testDepartmentLifecycle() async throws {
        let t = FakeTransport()
        t.enqueue(202, try fixtureData("pending_lifecycle"))
        t.enqueue(200, try fixtureData("lifecycle_done"))
        let c = make(t)
        guard case .pending = try await c.startDepartment("sensitive") else { return XCTFail("pending") }
        guard case .done = try await c.stopDepartment("research") else { return XCTFail("done") }
        XCTAssertEqual(t.requests.map { $0.url?.path }, ["/v1/departments/sensitive/start", "/v1/departments/research/stop"])
        XCTAssertEqual(String(decoding: t.requests[0].httpBody ?? Data(), as: UTF8.self), "{}")
    }

    // MARK: errors

    func testErrorBodyCodesAreMapped() async throws {
        let cases: [(Int, String, ErrorCode)] = [
            (409, "error_use_approve", .useApprove),
            (409, "error_prompt_changed", .promptChanged),
            (403, "error_forbidden", .forbidden),
            (400, "error_bad_request", .badRequest),
            (410, "error_retention", .olderThanRetention),
            (409, "error_control_code_only", .unknown("")),
        ]
        for (status, fixture, expected) in cases {
            let t = FakeTransport()
            t.enqueue(status, try fixtureData(fixture))
            do {
                _ = try await make(t).state()
                XCTFail("should throw \(fixture)")
            } catch let e as BridgeError {
                guard case .http(let s, let body) = e else { return XCTFail("\(e)") }
                XCTAssertEqual(s, status)
                XCTAssertNotNil(body, fixture)
                if case .unknown = expected { continue }
                XCTAssertEqual(e.code, expected, fixture)
            }
        }
    }

    func testStatusWithoutBodyIsMapped() async throws {
        let cases: [(Int, ErrorCode?)] = [
            (400, .badRequest), (403, .forbidden), (404, .notFound), (405, .methodNotAllowed),
            (408, .badRequest), (410, .olderThanRetention), (413, .bodyTooLarge), (414, .uriTooLong),
            (500, .internalError), (503, .unavailable), (418, nil),
        ]
        for (status, code) in cases {
            let t = FakeTransport()
            t.enqueue(status)
            do { _ = try await make(t).health(); XCTFail("\(status)") }
            catch let e as BridgeError {
                XCTAssertEqual(e.status, status)
                XCTAssertNil(e.body)
                XCTAssertEqual(e.code, code, "\(status)")
            }
        }
    }

    func testNonJSONErrorBodyStillThrowsHTTPError() async {
        let t = FakeTransport()
        t.enqueue(502, Data("<html>bad gateway</html>".utf8))
        do { _ = try await make(t).state(); XCTFail() }
        catch let e as BridgeError { XCTAssertEqual(e, .http(status: 502, body: nil)) }
        catch { XCTFail("\(error)") }
    }

    func testDecodeFailureIsTyped() async {
        let t = FakeTransport()
        t.enqueue(200, Data(#"{"nope":1}"#.utf8))
        do { _ = try await make(t).state(); XCTFail() }
        catch let e as BridgeError { guard case .decoding = e else { return XCTFail("\(e)") } }
        catch { XCTFail("\(error)") }
    }

    func testTransportFailureIsTyped() async {
        struct Boom: HTTPTransport {
            func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) { throw URLError(.cannotConnectToHost) }
        }
        let c = BridgeClient(endpoint: BridgeEndpoint(baseURL: base), transport: Boom())
        do { _ = try await c.health(); XCTFail() }
        catch let e as BridgeError { guard case .transport = e else { return XCTFail("\(e)") } }
        catch { XCTFail("\(error)") }
    }

    // MARK: 429 and Retry-After

    func testRetryAfterHeaderWinsOverBody() async throws {
        let t = FakeTransport()
        t.enqueue(429, try fixtureData("error_rate_limited"), headers: ["Retry-After": "30"])
        do { _ = try await make(t).search(SearchQuery(q: "x")); XCTFail() }
        catch let e as BridgeError {
            guard case .rateLimited(let after, let body) = e else { return XCTFail("\(e)") }
            XCTAssertEqual(after, 30)
            XCTAssertEqual(body?.retryAfter, 12)
            XCTAssertEqual(e.code, .rateLimited)
            XCTAssertEqual(e.status, 429)
        }
    }

    func testRetryAfterFallsBackToBodyThenOne() async throws {
        let t = FakeTransport()
        t.enqueue(429, try fixtureData("error_rate_limited"))
        t.enqueue(429)
        let c1 = make(t)
        do { _ = try await c1.search(SearchQuery()); XCTFail() }
        catch let e as BridgeError { guard case .rateLimited(let a, _) = e else { return XCTFail() }; XCTAssertEqual(a, 12) }
        let c2 = make(t)
        do { _ = try await c2.search(SearchQuery()); XCTFail() }
        catch let e as BridgeError { guard case .rateLimited(let a, _) = e else { return XCTFail() }; XCTAssertEqual(a, 1) }
    }

    /// While the delay runs, the same route group fails at once with no request; other groups work;
    /// after the delay (injected clock), requests go out again. Nothing sleeps.
    func testRateLimitBlocksOnlyItsGroupUntilTheDelayPasses() async throws {
        let clock = Clock()
        let t = FakeTransport()
        t.enqueue(429, try fixtureData("error_rate_limited"), headers: ["Retry-After": "10"])
        t.enqueue(200, try fixtureData("state"))
        t.enqueue(200, try fixtureData("search"))
        let c = make(t, now: { clock.now })
        do { _ = try await c.search(SearchQuery(q: "x")); XCTFail() } catch {}
        XCTAssertEqual(t.requests.count, 1)

        clock.advance(4)
        do { _ = try await c.search(SearchQuery(q: "x")); XCTFail() }
        catch let e as BridgeError {
            guard case .rateLimited(let a, _) = e else { return XCTFail("\(e)") }
            XCTAssertEqual(a, 6, accuracy: 0.001)
        }
        XCTAssertEqual(t.requests.count, 1, "no network while blocked")

        _ = try await c.state()   // different group, unaffected
        XCTAssertEqual(t.requests.count, 2)

        clock.advance(7)
        _ = try await c.search(SearchQuery(q: "x"))
        XCTAssertEqual(t.requests.count, 3)
    }

    func testControl429CarriesCodeOnlyBody() async throws {
        let t = FakeTransport()
        t.enqueue(429, Data(#"{"error":"refused","code":"rate_limited","message":"slow down"}"#.utf8), headers: ["Retry-After": "5"])
        do { _ = try await make(t).inputText(terminalId: "t", text: "x"); XCTFail() }
        catch let e as BridgeError {
            guard case .rateLimited(let a, let b) = e else { return XCTFail("\(e)") }
            XCTAssertEqual(a, 5)
            XCTAssertEqual(b?.code, .rateLimited)
        }
    }
}

final class Clock: @unchecked Sendable {
    private let lock = NSLock()
    private var t = Date(timeIntervalSince1970: 1_800_000_000)
    var now: Date { lock.lock(); defer { lock.unlock() }; return t }
    func advance(_ s: TimeInterval) { lock.lock(); t = t.addingTimeInterval(s); lock.unlock() }
}
