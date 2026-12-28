import Foundation
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

// MB3b: the gate, the confirm flow (mock auth, mocked network), errors, and the CSV export.
// Nothing here reaches a real bridge: every request goes to `MockBridgeProtocol`.

// MARK: URLProtocol mock

/// Answers every request from a per-host script and records what was asked. Each test uses its own
/// host name, so tests running in parallel don't see each other's requests.
nonisolated final class MockBridgeProtocol: URLProtocol, @unchecked Sendable {
    struct Reply: Sendable { var status: Int; var headers: [String: String] = [:]; var body: String }
    struct Seen: Sendable { var method: String; var path: String; var headers: [String: String]; var body: String }

    private static let lock = NSLock()
    nonisolated(unsafe) private static var scripts: [String: @Sendable (String, String) -> Reply] = [:]
    nonisolated(unsafe) private static var seen: [String: [Seen]] = [:]

    static func script(_ host: String, _ f: @escaping @Sendable (_ method: String, _ path: String) -> Reply) {
        lock.lock(); scripts[host] = f; seen[host] = []; lock.unlock()
    }
    static func requests(_ host: String) -> [Seen] { lock.lock(); defer { lock.unlock() }; return seen[host] ?? [] }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let req = request
        let host = req.url?.host ?? ""
        var body = req.httpBody ?? Data()
        if body.isEmpty, let stream = req.httpBodyStream {
            stream.open()
            var buf = [UInt8](repeating: 0, count: 4096)
            while stream.hasBytesAvailable { let n = stream.read(&buf, maxLength: buf.count); if n <= 0 { break }; body.append(buf, count: n) }
            stream.close()
        }
        let method = req.httpMethod ?? "GET"
        let path = req.url?.path ?? ""
        Self.lock.lock()
        Self.seen[host, default: []].append(Seen(method: method, path: path, headers: req.allHTTPHeaderFields ?? [:],
                                                 body: String(decoding: body, as: UTF8.self)))
        let f = Self.scripts[host]
        Self.lock.unlock()
        let reply = f?(method, path) ?? Reply(status: 404, body: #"{"error":"not found"}"#)
        var headers = reply.headers
        headers["Content-Type"] = "application/json"
        let resp = HTTPURLResponse(url: req.url!, statusCode: reply.status, httpVersion: "HTTP/1.1", headerFields: headers)!
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(reply.body.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

/// A real `BridgeClient` (the one the app uses) over the mock.
private func mockClient(host: String) -> BridgeClient {
    let cfg = URLSessionConfiguration.ephemeral
    cfg.protocolClasses = [MockBridgeProtocol.self]
    return BridgeClient(endpoint: BridgeEndpoint(baseURL: URL(string: "http://\(host):8765")!), session: URLSession(configuration: cfg))
}

private func uniqueHost() -> String { "mock-\(UUID().uuidString.lowercased().prefix(12)).invalid" }

@MainActor
private final class MockAuth: Authenticator {
    var answer: AuthResult
    var calls = 0
    init(_ answer: AuthResult) { self.answer = answer }
    func authenticate(reason: String) async -> AuthResult { calls += 1; return answer }
}

// MARK: Fixtures

nonisolated private let t0 = Date(timeIntervalSince1970: 1_797_606_000)
nonisolated private let cardHash = String(repeating: "c", count: 64)

private func card(hash: String = cardHash, secret: Bool = false) -> PromptCard {
    PromptCard(kind: .permission, title: "Bash command", text: secret ? "token [hidden]" : "git status",
               options: [PromptOption(key: "1", label: "Yes", selected: true),
                         PromptOption(key: "2", label: "Yes, and don't ask again for git commands", selected: false),
                         PromptOption(key: "3", label: "No, and tell Claude what to do differently (esc)", selected: false)],
               promptHash: hash, secretSuspected: secret)
}

@MainActor
private func baseRow() -> SessionRow {
    AppModel.preview().rows.first { $0.session.agent != nil } ?? AppModel.preview().rows[0]
}

@MainActor
private func row(status: HerdrStatus?, state: AgentState? = nil, agent: String? = "claude", card c: PromptCard? = nil) -> SessionRow {
    var r = baseRow()
    r.key = SessionKey(server: "Linux", terminalId: "term_bbb1")
    r.session.agent = agent
    r.session.herdrStatus = status
    if let state { r.session.state = state }
    r.session.promptCard = c
    return r
}

nonisolated private func pendingJSON(tier: String = "2", action: String = "approve", created: Double = 1_797_606_000,
                         notBefore: Double? = nil, typed: Bool = false) -> String {
    #"{"pending":{"id":"pnd1","hash":"\#(String(repeating: "h", count: 64))","tier":"\#(tier)","action":"\#(action)","# +
    #""server_id":"linux","terminal_id":"term_bbb1","created_at":\#(created),"expires_at":\#(created + 60),"# +
    #""confirm_not_before":\#(notBefore ?? created),"typed_name_required":\#(typed),"department_id":"research","# +
    #""workspace_label":"research","option":"1","prompt_text":"Bash command\ngit status","prompt_hash":"\#(cardHash)","# +
    #""keys":["esc"],"text":"hello"}}"#
}

nonisolated private let sentJSON = #"{"sent":true,"tier":"2","action":"approve","terminal_id":"term_bbb1","pending_id":"pnd1","note":"admitted to herdr's queue; watch the pane's revision"}"#

@MainActor
private func flow(host: String, auth: MockAuth, now: @escaping () -> Date = { t0 }) -> ControlFlow {
    let client = mockClient(host: host)
    return ControlFlow(writes: BridgeWrites.live(["Linux": client]), authenticator: auth, now: now)
}

// MARK: Gate

@Suite("Control gate")
struct ControlGateTests {
    @Test func liveOnlyWhenWritableUpAndFresh() {
        #expect(ControlGate.decide(readOnly: false, link: .up, stale: false) == .live)
        #expect(ControlGate.decide(readOnly: true, link: .up, stale: false) == .readOnly)
        #expect(ControlGate.decide(readOnly: nil, link: .up, stale: false) == .unknown)
        #expect(ControlGate.decide(readOnly: false, link: .down, stale: false) == .disconnected)
        #expect(ControlGate.decide(readOnly: false, link: .notConfigured, stale: false) == .notConfigured)
        #expect(ControlGate.decide(readOnly: false, link: .up, stale: true) == .stale)
        #expect(ControlGate.decide(readOnly: false, link: .up, stale: false, preview: true) == .preview)
        #expect(ControlGate.decide(readOnly: true, link: .up, stale: false, preview: true, previewWritable: true) == .live)
        #expect(!ControlGate.readOnly.note.isEmpty)
    }

    @MainActor @Test func modelGateFollowsServerDetail() {
        let m = AppModel(config: AppConfig(servers: [ServerEntry(name: "Linux", baseURL: "http://100.64.0.2:8765", hostName: nil)]))
        var r = baseRow(); r.key = SessionKey(server: "Linux", terminalId: "x"); r.serverStale = false; r.session.stale = false
        m.links = [ServerLink(name: "Linux", state: .up)]
        #expect(m.gate(for: r) == .unknown)
        m.serverDetails = [ServerDetail(name: "Linux", link: .up, healthOK: true, version: nil, readOnly: true, lastContact: nil, peers: [])]
        #expect(m.gate(for: r) == .readOnly)
        m.serverDetails[0].readOnly = false
        #expect(m.gate(for: r) == .live)
        m.markReadOnly("Linux")
        #expect(m.gate(for: r) == .readOnly)
        #expect(AppModel.preview().gate(for: r) == .preview)
    }
}

extension ControlGateTests {
    @MainActor @Test func streamSnapshotReadOnlyOpensTheGateWithoutThePoll() {
        let cfg = ServerConfig(name: "Linux", baseURL: URL(string: "http://100.64.0.2:8765")!)
        func status(_ ro: Bool?) -> ServerStatus {
            ServerStatus(config: cfg, connected: true, stale: false, indicator: Indicator(role: .green), readOnly: ro)
        }
        let m = AppModel(config: AppConfig(servers: [ServerEntry(name: "Linux", baseURL: "http://100.64.0.2:8765", hostName: nil)]))
        var r = baseRow(); r.key = SessionKey(server: "Linux", terminalId: "x"); r.serverStale = false; r.session.stale = false
        m.links = [ServerLink(name: "Linux", state: .up)]
        #expect(m.gate(for: r) == .unknown)
        m.applyStreamReadOnly([status(nil)])             // older bridge: no flag, nothing changes
        #expect(m.gate(for: r) == .unknown)
        m.applyStreamReadOnly([status(true)])
        #expect(m.gate(for: r) == .readOnly)
        m.applyStreamReadOnly([status(false)])           // bridge restarted writable
        #expect(m.gate(for: r) == .live)
        // The same value on the next 5 s refresh must not undo a 404-driven read-only.
        m.markReadOnly("Linux")
        m.applyStreamReadOnly([status(false)])
        #expect(m.gate(for: r) == .readOnly)
    }
}

@Suite("Control rules")
struct ControlRulesTests {
    @MainActor @Test func textOnlyToIdleAgentOrShell() {
        #expect(ControlRules.textRefusal(row(status: .idle).session) == nil)
        #expect(ControlRules.textRefusal(row(status: .done).session) == nil)
        #expect(ControlRules.textRefusal(row(status: .working).session) == ControlText.agentWorking)
        #expect(ControlRules.textRefusal(row(status: .unknown("x")).session) == ControlText.agentWorking)
        #expect(ControlRules.textRefusal(row(status: .blocked).session) == ControlText.blockedOnlyEscCtrlC)
        #expect(ControlRules.textRefusal(row(status: .working, agent: nil).session) == nil)   // shell pane: Tier 3
    }

    @MainActor @Test func blockedAgentTakesOnlyEscAndCtrlC() {
        let s = row(status: .blocked, card: card()).session
        for k in ControlKey.allCases {
            #expect((ControlRules.keyRefusal(k, s) == nil) == (k == .esc || k == .ctrlC))
        }
        #expect(ControlKey.allCases.map(\.wire) == ["esc", "ctrl+c", "up", "down", "tab", "enter"])
        #expect(ControlRules.keyRefusal(.enter, row(status: .idle).session) == nil)
    }

    @Test func textAndAnswerValidation() {
        #expect(ControlRules.validateText("hi\n\tthere") == nil)
        #expect(ControlRules.validateText("  ") != nil)
        #expect(ControlRules.validateText("a\u{7}b") != nil)
        #expect(ControlRules.validateText(String(repeating: "x", count: 4001)) != nil)
        #expect(ControlRules.validateAnswer("A") == nil)
        #expect(ControlRules.validateAnswer("#A") != nil)
        #expect(ControlRules.validateAnswer("go #now") != nil)
        #expect(ControlRules.validateAnswer("a\nb") != nil)
    }

    @Test func approveEditRejectMapToOptions() {
        let c = PromptChoices(card())
        #expect(c.approve?.key == "1")
        #expect(c.reject?.key == "3")
        #expect(c.edit?.key == "3")
    }
}

// MARK: Flow: auth, stale hash, tiers

@Suite("Control flow")
@MainActor
struct ControlFlowTests {
    @Test func failedAuthSendsNothing() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON()) : .init(status: 200, body: sentJSON)
        }
        let auth = MockAuth(.failed("Cancelled."))
        let f = flow(host: host, auth: auth)
        let r = row(status: .blocked, state: .blockedApproval, card: card())
        await f.answerPrompt(card().options[0], card: card(), row: r)
        #expect(f.sheet?.pending.id == "pnd1")
        await f.confirm(typedName: nil, currentCard: card())
        #expect(auth.calls == 1)
        #expect(f.sheet != nil)                      // still open: nothing was used up
        #expect(f.failure?.text.contains("Nothing was sent") == true)
        #expect(!MockBridgeProtocol.requests(host).contains { $0.path == "/v1/confirm" })
    }

    @Test func cancelOnTheSheetCancelsThePendingAtOnce() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON())
                : .init(status: 200, body: #"{"cancelled":true,"pending_id":"pnd1"}"#)
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, state: .blockedApproval, card: card()))
        #expect(f.sheet != nil)
        let task = f.cancelSheet()
        #expect(f.sheet == nil)                     // closes at once, before the call answers
        await task?.value
        let reqs = MockBridgeProtocol.requests(host)
        #expect(reqs.map(\.path) == ["/v1/approve", "/v1/pending/pnd1/cancel"])
        #expect(reqs[1].method == "POST")
        #expect(reqs[1].body.contains(String(repeating: "h", count: 64)))
        #expect(f.status == "Not sent.")
        #expect(f.cancelSheet() == nil)             // nothing open: no second call
    }

    @Test func escDismissalCancelsOnceAndNotAgain() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON())
                : .init(status: 200, body: #"{"cancelled":true,"pending_id":"pnd1"}"#)
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, state: .blockedApproval, card: card()))
        f.sheetWasSet(to: nil)                      // what Esc does through the binding
        f.sheetWasSet(to: nil)                      // a second dismissal signal
        try? await Task.sleep(for: .milliseconds(200))
        #expect(f.sheet == nil)
        #expect(MockBridgeProtocol.requests(host).map(\.path) == ["/v1/approve", "/v1/pending/pnd1/cancel"])
    }

    @Test func dismissalAfterConfirmMakesNoCancelCall() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON()) : .init(status: 200, body: sentJSON)
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, state: .blockedApproval, card: card()))
        await f.confirm(typedName: nil, currentCard: card())
        f.sheetWasSet(to: nil)                      // SwiftUI reports the close after the confirm
        try? await Task.sleep(for: .milliseconds(200))
        #expect(!MockBridgeProtocol.requests(host).contains { $0.path.hasSuffix("/cancel") })
    }

    @Test func dismissalOfAnExpiredSheetMakesNoCancelCall() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON()) : .init(status: 200, body: sentJSON)
        }
        var clock = t0
        let f = flow(host: host, auth: MockAuth(.success), now: { clock })
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, state: .blockedApproval, card: card()))
        clock = t0.addingTimeInterval(61)
        f.sheetWasSet(to: nil)
        try? await Task.sleep(for: .milliseconds(200))
        #expect(f.sheet == nil)
        #expect(!MockBridgeProtocol.requests(host).contains { $0.path.hasSuffix("/cancel") })
    }

    @Test func failedCancelStillClosesTheSheetAndShowsInTheStatusLine() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON())
                : .init(status: 500, body: #"{"error":"boom"}"#)
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, state: .blockedApproval, card: card()))
        await f.cancelSheet()?.value
        #expect(f.sheet == nil)
        #expect(f.status?.hasPrefix("Not sent. The bridge could not cancel it") == true)
    }

    @Test func cancelOfAnExpiredPendingIsQuiet() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON())
                : .init(status: 410, body: #"{"error":"expired","code":"expired"}"#)
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, state: .blockedApproval, card: card()))
        await f.cancelSheet()?.value
        #expect(f.sheet == nil)
        #expect(f.status == "Not sent.")
    }

    @Test func approveUsesApproveRouteThenConfirmAfterAuth() async throws {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON()) : .init(status: 200, body: sentJSON)
        }
        let auth = MockAuth(.success)
        let f = flow(host: host, auth: auth)
        let r = row(status: .blocked, state: .blockedApproval, card: card())
        await f.answerPrompt(card().options[0], card: card(), row: r)
        await f.confirm(typedName: nil, currentCard: card())
        let reqs = MockBridgeProtocol.requests(host)
        #expect(reqs.map(\.path) == ["/v1/approve", "/v1/confirm"])
        #expect(reqs[0].body.contains(#""prompt_hash":"\#(cardHash)""#))
        #expect(reqs[0].body.contains(#""option":"1""#))
        #expect(!reqs.contains { $0.path == "/v1/input/keys" })   // never typed keys for an approval
        #expect(reqs[1].body.contains(#""id":"pnd1""#))
        #expect(f.sheet == nil)
        #expect(f.status?.hasPrefix("Sent.") == true)

        // A second approval asks again: nothing is cached.
        await f.answerPrompt(card().options[0], card: card(), row: r)
        await f.confirm(typedName: nil, currentCard: card())
        #expect(auth.calls == 2)
    }

    @Test func stalePromptHashIsRefusedBeforeAuth() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON()) : .init(status: 200, body: sentJSON)
        }
        let auth = MockAuth(.success)
        let f = flow(host: host, auth: auth)
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, card: card()))
        await f.confirm(typedName: nil, currentCard: card(hash: String(repeating: "d", count: 64)))
        #expect(auth.calls == 0)
        #expect(f.failure?.code == .promptChanged)
        #expect(f.sheet == nil)
        #expect(!MockBridgeProtocol.requests(host).contains { $0.path == "/v1/confirm" })
        // The prompt gone altogether counts as changed too.
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, card: card()))
        await f.confirm(typedName: nil, currentCard: nil)
        #expect(auth.calls == 0)
    }

    @Test func bridgePromptChangedCarriesTheNewCard() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, _ in
            .init(status: 409, body: #"{"error":"refused","code":"prompt_changed","message":"x","prompt_card":{"kind":"permission","title":"New","text":"rm -rf build","options":[],"prompt_hash":"ee","secret_suspected":false}}"#)
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, card: card()))
        #expect(f.failure?.code == .promptChanged)
        #expect(f.failure?.newCard?.title == "New")
        #expect(f.sheet == nil)
    }

    @Test func secretPromptIsMaskedOnTheSheet() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, _ in .init(status: 202, body: pendingJSON()) }
        let f = flow(host: host, auth: MockAuth(.success))
        let c = card(secret: true)
        await f.answerPrompt(c.options[0], card: c, row: row(status: .blocked, card: c))
        #expect(f.sheet?.content.masked == true)
        #expect(f.sheet?.content.body == ConfirmContent.hiddenText)
        #expect(f.sheet?.content.body.contains("git status") == false)
    }

    @Test func tierOneTextGoesAtOnce() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, _ in
            .init(status: 200, body: #"{"sent":true,"tier":"1","action":"text","terminal_id":"term_bbb1","pending_id":null,"note":"ok"}"#)
        }
        let auth = MockAuth(.success)
        let f = flow(host: host, auth: auth)
        let ok = await f.sendText("run the tests", to: row(status: .idle))
        #expect(ok)
        #expect(f.sheet == nil)
        #expect(auth.calls == 0)
        #expect(MockBridgeProtocol.requests(host).map(\.path) == ["/v1/input/text"])
    }

    @Test func textToWorkingAgentIsNotEvenSent() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, _ in .init(status: 200, body: sentJSON) }
        let f = flow(host: host, auth: MockAuth(.success))
        #expect(await f.sendText("hi", to: row(status: .working)) == false)
        #expect(f.failure?.text == ControlText.agentWorking)
        #expect(MockBridgeProtocol.requests(host).isEmpty)
        #expect(await f.sendKey(.enter, to: row(status: .blocked, card: card())) == false)
        #expect(f.failure?.text == ControlText.blockedOnlyEscCtrlC)
        #expect(MockBridgeProtocol.requests(host).isEmpty)
    }

    @Test func keysNeedConfirmAndTierThreeNeedsTheTypedName() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/input/keys" ? .init(status: 202, body: pendingJSON(tier: "3", action: "keys", typed: true))
                                     : .init(status: 200, body: sentJSON)
        }
        let auth = MockAuth(.success)
        let f = flow(host: host, auth: auth)
        await f.sendKey(.ctrlC, to: row(status: .idle, agent: nil))
        #expect(f.sheet?.content.body == "esc")
        #expect(f.sheet?.content.typedNameHint == "Type the workspace label")
        await f.confirm(typedName: "  ", currentCard: nil)
        #expect(auth.calls == 0)
        await f.confirm(typedName: " research ", currentCard: nil)
        #expect(auth.calls == 1)
        let confirm = MockBridgeProtocol.requests(host).last
        #expect(confirm?.path == "/v1/confirm")
        #expect(confirm?.body.contains(#""typed_name":"research""#) == true)
    }

    @Test func sensitiveWaitsFiveSecondsAndExpiryIsLocal() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            path == "/v1/approve" ? .init(status: 202, body: pendingJSON(tier: "3T", notBefore: 1_797_606_005, typed: true))
                                  : .init(status: 200, body: sentJSON)
        }
        var clock = t0
        let auth = MockAuth(.success)
        let f = flow(host: host, auth: auth, now: { clock })
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, card: card()))
        #expect(f.sheet?.content.typedNameHint == "Type the department's name")
        clock = t0.addingTimeInterval(2)
        await f.confirm(typedName: "Research", currentCard: card())
        #expect(f.failure?.code == .tooEarly)
        #expect(auth.calls == 0)
        clock = t0.addingTimeInterval(61)
        await f.confirm(typedName: "Research", currentCard: card())
        #expect(f.failure?.code == .expired)
        #expect(f.sheet == nil)
        #expect(auth.calls == 0)
        #expect(!MockBridgeProtocol.requests(host).contains { $0.path == "/v1/confirm" })
    }

    @Test func readOnlyBridge404TurnsControlOff() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, _ in .init(status: 404, body: #"{"error":"not found"}"#) }
        let f = flow(host: host, auth: MockAuth(.success))
        var flagged: String?
        f.onReadOnly = { flagged = $0 }
        await f.sendKey(.esc, to: row(status: .idle))
        #expect(flagged == "Linux")
        #expect(f.failure?.text.contains("read-only") == true)
    }

    @Test func waitingAnswerIsTierOneAndReportsTell() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, _ in
            .init(status: 200, body: #"{"answered":true,"item":{"id":"w1","status":"answered","kind":"decision","from":"workshop","session":"linux/term_x","created":1,"options":["A","B"],"free_text":false,"answer":"A","answered_at":"2026-12-19T10:00:00-05:00","answered_by":"Mac"},"tell":{"requested":true,"sent":false,"code":"other_department","message":"m","terminal_id":"term_x","session":"linux/term_x"}}"#)
        }
        let auth = MockAuth(.success)
        let f = flow(host: host, auth: auth)
        let item = try! JSONDecoder().decode(WaitingItem.self, from: Data(#"{"id":"w1","status":"open","kind":"decision","from":"workshop","session":"linux/term_x","created":1,"options":["A","B"],"recommended":"A","seen_at":null,"seen_by":null,"body":"Pick","body_truncated":false}"#.utf8))
        let ok = await f.answerWaiting(WaitingRow(server: "Linux", item: item), answer: "A", tellSession: true)
        #expect(ok)
        #expect(auth.calls == 0)
        #expect(f.status?.contains("not told") == true)
        #expect(f.status?.contains("not in that department") == true)
        let req = MockBridgeProtocol.requests(host).first
        #expect(req?.path == "/v1/waiting/w1/answer")
        #expect(req?.body.contains(#""tell_session":true"#) == true)
        #expect(req?.body.contains(#""expected_status":"open""#) == true)
    }

    @Test func noRequestCarriesOriginOrSecFetch() async {
        let host = uniqueHost()
        MockBridgeProtocol.script(host) { _, path in
            switch path {
            case "/v1/approve": .init(status: 202, body: pendingJSON())
            case "/v1/input/keys": .init(status: 202, body: pendingJSON(action: "keys"))
            case "/v1/audit/export": .init(status: 200, body: #"{"format":"json","row_count":0,"truncated":false,"max_rows":10000,"malformed_skipped":0,"server_id":"linux","rows":[]}"#)
            default: .init(status: 200, body: sentJSON)
            }
        }
        let f = flow(host: host, auth: MockAuth(.success))
        await f.answerPrompt(card().options[0], card: card(), row: row(status: .blocked, card: card()))
        await f.confirm(typedName: nil, currentCard: card())
        await f.sendKey(.esc, to: row(status: .idle))
        await f.confirm(typedName: nil, currentCard: nil)
        _ = try? await f.writes.auditExport("Linux", AuditFilter())
        _ = try? await f.writes.markSeen("Linux", "w1")
        let reqs = MockBridgeProtocol.requests(host)
        #expect(reqs.count >= 6)
        for r in reqs {
            for name in r.headers.keys {
                #expect(name.lowercased() != "origin", "\(r.path) sent Origin")
                #expect(!name.lowercased().hasPrefix("sec-fetch-"), "\(r.path) sent \(name)")
            }
            if r.method == "POST" { #expect(r.headers.first { $0.key.lowercased() == "content-type" }?.value == "application/json") }
        }
    }
}

// MARK: Error wording

@Suite("Control errors")
struct ControlErrorTests {
    private func failure(_ status: Int, _ body: String, headers: [String: String] = [:]) -> ControlFailure {
        let b = try? JSONDecoder().decode(ErrorBody.self, from: Data(body.utf8))
        if status == 429 {
            return ControlFailure.from(BridgeError.rateLimited(retryAfter: Double(headers["Retry-After"] ?? "1") ?? 1, body: b))
        }
        return ControlFailure.from(BridgeError.http(status: status, body: b))
    }
    private func refused(_ status: Int, _ code: String) -> ControlFailure {
        failure(status, #"{"error":"refused","code":"\#(code)","message":"bridge words"}"#)
    }

    @Test func briefErrorsReadPlainly() {
        #expect(refused(409, "other_department").text.contains("not in that department"))
        #expect(refused(409, "device_busy").text.contains("6 terminals"))
        #expect(refused(409, "agent_busy").text == ControlText.agentWorking)
        #expect(refused(409, "use_approve").text == ControlText.blockedOnlyEscCtrlC)
        #expect(refused(409, "agent_blocked").text == ControlText.blockedOnlyEscCtrlC)
        let r = failure(429, #"{"error":"refused","code":"rate_limited","message":"at most 3 approvals a minute","retry_after":35}"#,
                        headers: ["Retry-After": "35"])
        #expect(r.retryAfter == 35)
        #expect(r.text.contains("35 s"))
    }

    @Test func everyConfirmCodeHasItsOwnWords() {
        let codes = ["prompt_changed", "unparseable_prompt", "unknown_option", "not_blocked", "not_agent", "secret_text",
                     "unknown_pane", "unknown_department", "no_such_pending", "expired", "hash_mismatch",
                     "typed_name_wrong", "too_early", "state_changed", "pane_gone", "herdr_refused",
                     "herdr_unavailable", "too_many_pending", "too_many_sockets"]
        var seen = Set<String>()
        for c in codes {
            let t = refused(409, c).text
            #expect(!t.contains("bridge words"), "\(c) fell through")
            seen.insert(t)
        }
        #expect(seen.count == codes.count)
    }

    @Test func readOnly404AndStreamDeviceBusy() throws {
        #expect(failure(404, #"{"error":"not found"}"#).text.contains("read-only"))
        let e = try JSONDecoder().decode(StreamErrorMessage.self, from: Data(#"{"code":"device_busy","message":"x","op":"open","terminal_id":"t"}"#.utf8))
        #expect(SessionStream.errorText(e).contains("6 terminals"))
    }

    @Test func transportIsNotCalledSent() {
        #expect(ControlFailure.from(BridgeError.transport("x")).text.contains("could not be reached"))
    }
}

// MARK: CSV

@Suite("Audit CSV export")
struct AuditCSVTests {
    private func row(_ json: String) -> AuditRow { try! JSONDecoder().decode(AuditRow.self, from: Data(json.utf8)) }

    @Test func headerAndCRLF() {
        let csv = AuditExportLogic.csv([])
        #expect(csv == AuditExportLogic.columns.joined(separator: ",") + "\r\n")
        #expect(AuditExportLogic.columns.count == 19)
    }

    @Test func quotingDoublesQuotesAndWrapsCommasAndNewlines() {
        #expect(AuditExportLogic.quote("plain") == "plain")
        #expect(AuditExportLogic.quote("a,b") == "\"a,b\"")
        #expect(AuditExportLogic.quote("say \"hi\"") == "\"say \"\"hi\"\"\"")
        #expect(AuditExportLogic.quote("line1\nline2") == "\"line1\nline2\"")
        #expect(AuditExportLogic.quote("a\r\nb") == "\"a\r\nb\"")
        #expect(AuditExportLogic.quote("") == "")
    }

    @Test func formulaGuardMatchesTheBridge() {
        for s in ["=SUM(A1)", "+1", "-1", "@x", "\tx", "\rx", "\nx", "\r\nx", "  =x", "\u{00A0}+x", "\u{FF1D}x", "\u{FF20}x"] {
            #expect(AuditExportLogic.neutralise(s) == "'" + s, "\(s.debugDescription)")
        }
        for s in ["ok", "a=b", " plain", ""] { #expect(AuditExportLogic.neutralise(s) == s) }
    }

    @Test func cellsFollowTheBridgeRules() {
        let r = row(#"{"ts":1797606000.5,"event":"control","device":"Mac","server_id":"linux","department_id":"research","terminal_id":"term_b","action":"keys","tier":"2","result":"sent","keys":["esc","ctrl+c"],"text":"=cmd|' /C calc'!A0","status":200,"prompt_text":null,"reason":"a, \"b\""}"#)
        let cells = AuditExportLogic.row(r)
        let byName = Dictionary(uniqueKeysWithValues: zip(AuditExportLogic.columns, cells))
        #expect(byName["ts"] == "1797606000.5")
        #expect(byName["server"] == "linux")            // server, else server_id
        #expect(byName["department"] == "research")    // department_id, else department
        #expect(byName["keys"] == "esc ctrl+c")        // lists joined by spaces
        #expect(byName["text"] == "'=cmd|' /C calc'!A0")
        #expect(byName["status"] == "200")
        #expect(byName["prompt_text"] == "")
        #expect(byName["option"] == "")
        let line = AuditExportLogic.csv([r]).components(separatedBy: "\r\n")[1]
        #expect(line.contains("\"a, \"\"b\"\"\""))
    }

    @Test func maskedTextStaysAsTheBridgeSentIt() {
        let r = row(#"{"ts":1,"text":"token [hidden]","prompt_text":"[line hidden]"}"#)
        let csv = AuditExportLogic.csv([r])
        #expect(csv.contains("token [hidden]"))
        #expect(csv.contains("[line hidden]"))
    }

    @Test func rowsFromServersMergeNewestFirst() {
        let csv = AuditExportLogic.csv([row(#"{"ts":10,"device":"old"}"#), row(#"{"ts":30,"device":"new"}"#), row(#"{"ts":20,"device":"mid"}"#)])
        let devices = csv.components(separatedBy: "\r\n").dropFirst().filter { !$0.isEmpty }.map { $0.components(separatedBy: ",")[2] }
        #expect(devices == ["new", "mid", "old"])
    }

    @Test func exportFilterHasNoPaging() {
        var f = AuditFilters(); f.device = "Mac"; f.server = "Linux"; f.range = .any
        let q = AuditExportLogic.exportFilter(f, now: t0)
        #expect(q.limit == nil && q.cursor == nil && q.server.isEmpty)
        #expect(q.device == ["Mac"])
        #expect(AuditExportLogic.filename(now: t0).hasSuffix(".csv"))
    }
}
