import XCTest
import Foundation
// Deliberately no `@testable`: these tests prove the initializers are public, the way the app calls them.
import AgentConsoleKit

final class PublicInitTests: XCTestCase {
    func testServerStatusBuildsFromOutsideTheModule() {
        let config = ServerConfig(name: "linux", baseURL: URL(string: "http://100.100.100.60:8080")!)
        let status = ServerStatus(config: config, connected: true, stale: false,
                                  indicator: Indicator(role: .green))
        XCTAssertEqual(status.config, config)
        XCTAssertTrue(status.connected)
        XCTAssertNil(status.lastMessageAt)
        XCTAssertNil(status.info)
        XCTAssertNil(status.lastError)
        XCTAssertFalse(status.stale)
        XCTAssertEqual(status.indicator, Indicator(role: .green))
    }

    func testServerStatusTakesEveryOptionalWhenGiven() {
        let config = ServerConfig(name: "mac", baseURL: URL(string: "http://localhost:8080")!)
        let when = Date(timeIntervalSince1970: 1_000)
        let info = Server(id: "srv-1", name: "mac", bridgeUrl: nil, bridgeHost: nil, herdrVersion: nil,
                          protocolVersion: nil, capabilities: nil, reachable: false, lastSeen: nil,
                          loadNote: nil)
        let status = ServerStatus(config: config, connected: false, lastMessageAt: when, info: info,
                                  lastError: .tooManySockets, stale: true, indicator: Indicator(role: .red))
        XCTAssertEqual(status.lastMessageAt, when)
        XCTAssertEqual(status.info, info)
        XCTAssertEqual(status.lastError, .tooManySockets)
    }

    func testPeerBuildsFromOutsideTheModule() {
        let up = Peer(serverId: "srv-1", status: .up, alert: false)
        XCTAssertEqual(up.serverId, "srv-1")
        XCTAssertEqual(up.status, .up)
        XCTAssertFalse(up.alert)
        XCTAssertNil(up.downSince)
        XCTAssertNil(up.text)

        let down = Peer(serverId: "mac", status: .down, alert: true, downSince: 1_000, text: "no route")
        XCTAssertEqual(down.status, .down)
        XCTAssertTrue(down.alert)
        XCTAssertEqual(down.downSince, 1_000)
        XCTAssertEqual(down.text, "no route")
    }

    func testStoredSessionBuildsFromOutsideTheModule() {
        let session = Session(
            serverId: "srv-1", terminalId: "t-1", paneId: "p-1", tabId: nil, workspaceId: "w-1",
            agent: "claude", name: "builder", terminalTitle: nil, cwd: "/home/user", foregroundCwd: nil,
            herdrStatus: .working, agentSession: nil, stateChangeSeq: 3, completionSeq: nil,
            revision: 7, lastOutputAt: nil,
            promptCard: PromptCard(kind: .question, title: "Continue?", text: "Proceed?",
                                   options: [PromptOption(key: "y", label: "Yes", selected: true)],
                                   promptHash: "abc", secretSuspected: false),
            suggestionSuspected: nil, lastSent: nil, lastSentAt: nil, departmentId: nil,
            pausedBanner: false, state: .working, mayBeWaiting: false, idleQuestionShaped: false,
            duplicate: false, stale: false, staleAgeS: nil)
        let key = SessionKey(server: "linux", terminalId: "t-1")
        let stored = StoredSession(key: key, session: session, serverStale: false,
                                   indicator: Indicator(role: .green, blinking: false))
        XCTAssertEqual(stored.key, key)
        XCTAssertEqual(stored.session, session)
        XCTAssertFalse(stored.serverStale)
        XCTAssertEqual(stored.indicator.role, .green)
        XCTAssertEqual(stored.session.promptCard?.options.first?.key, "y")
    }

    func testGraphNodeBuildsFromOutsideTheModule() {
        let coordinator = GraphNode(id: "coordinator", kind: .coordinator, label: "Coordinator")
        XCTAssertEqual(coordinator.id, "coordinator")
        XCTAssertEqual(coordinator.kind, .coordinator)
        XCTAssertEqual(coordinator.label, "Coordinator")
        XCTAssertNil(coordinator.source)
        XCTAssertNil(coordinator.departmentId)
        XCTAssertNil(coordinator.serverId)
        XCTAssertNil(coordinator.state)
        XCTAssertNil(coordinator.engineerState)
        XCTAssertNil(coordinator.jobKind)
        XCTAssertNil(coordinator.reachable)

        let session = GraphNode(id: "s-1", kind: .session, label: "builder",
                                source: "herdr", serverId: "linux", terminalId: "t-1", paneId: "p-1",
                                agent: "claude", state: .working)
        XCTAssertEqual(session.kind, .session)
        XCTAssertEqual(session.state, .working)
        XCTAssertNil(session.engineerState)
        XCTAssertEqual(session.terminalId, "t-1")
        XCTAssertNil(session.cwd)

        let engineer = GraphNode(id: "e-1", kind: .engineer, label: "SK5a", brief: "sk5a-graphnode-init",
                                 model: "claude-haiku-5-5", engineerState: .running, started: 1_000)
        XCTAssertEqual(engineer.kind, .engineer)
        XCTAssertEqual(engineer.engineerState, .running)
        XCTAssertNil(engineer.state)
        XCTAssertEqual(engineer.brief, "sk5a-graphnode-init")
        XCTAssertEqual(engineer.started, 1_000)
        XCTAssertNil(engineer.ended)
    }

    func testErrorBodyRateLimitedBuildsFromOutsideTheModule() {
        let body = ErrorBody(error: "rate limited", code: .rateLimited, retryAfter: 30)
        XCTAssertEqual(body.code, .rateLimited)
        XCTAssertEqual(body.retryAfter, 30)
        XCTAssertEqual(body.effectiveCode, .rateLimited)
        XCTAssertNil(body.message)
        XCTAssertNil(body.promptCard)
        XCTAssertNil(body.liveTerminalIds)
    }

    func testPendingActionInfoApproveTier2BuildsFromOutsideTheModule() {
        let pending = PendingActionInfo(
            id: "p-2", hash: "h-2", tier: .two, action: .approve, serverId: "linux",
            terminalId: "t-1", createdAt: 1_000, expiresAt: 1_120, option: "1",
            promptHash: "ph-2")
        XCTAssertEqual(pending.tier, .two)
        XCTAssertEqual(pending.action, .approve)
        XCTAssertEqual(pending.option, "1")
        XCTAssertEqual(pending.promptHash, "ph-2")
        XCTAssertEqual(pending.expiresAt, 1_120)
        XCTAssertNil(pending.confirmNotBefore)
        XCTAssertNil(pending.argv)
    }

    func testPendingActionInfoLifecycle3TBuildsFromOutsideTheModule() {
        let pending = PendingActionInfo(
            id: "p-3t", hash: "h-3t", tier: .threeT, action: .departmentStart,
            createdAt: 2_000, expiresAt: 2_300, confirmNotBefore: 2_030, typedNameRequired: true,
            departmentId: "sk7a", argv: ["herdr", "start", "sk7a"])
        XCTAssertEqual(pending.tier, .threeT)
        XCTAssertEqual(pending.action, .departmentStart)
        XCTAssertEqual(pending.departmentId, "sk7a")
        XCTAssertEqual(pending.confirmNotBefore, 2_030)
        XCTAssertEqual(pending.typedNameRequired, true)
        XCTAssertEqual(pending.argv, ["herdr", "start", "sk7a"])
        XCTAssertNil(pending.terminalId)
    }
}
