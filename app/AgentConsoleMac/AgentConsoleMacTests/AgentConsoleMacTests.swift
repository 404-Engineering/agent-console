import Foundation
import Testing
import AgentConsoleKit
@testable import AgentConsoleMac

/// A feed that does nothing by itself: the tests push events into the store.
nonisolated final class QuietFeed: ServerFeed {
    let events = AsyncStream<StreamEvent> { _ in }
    func start() async {}
    func stop() async {}
}

private func tempConfigURL() -> URL {
    FileManager.default.temporaryDirectory
        .appending(path: "AgentConsoleMacTests-\(UUID().uuidString)", directoryHint: .isDirectory)
        .appending(path: "servers.json", directoryHint: .notDirectory)
}

private let liveConfig = AppConfig(servers: [
    ServerEntry(name: "Mac", baseURL: "http://127.0.0.1:8765", hostName: nil),
    ServerEntry(name: "Linux", baseURL: "http://100.64.0.2:8765", hostName: nil),
])

/// A snapshot message built from the preview state fixture, with every session renamed to `server`.
private func snapshot(server: String, terminalPrefix: String, state: String? = nil) throws -> StreamMessage {
    let root = try #require(JSONSerialization.jsonObject(with: AppModel.fixtureData("preview_state")) as? [String: Any])
    var sessions = try #require(root["sessions"] as? [[String: Any]])
    for i in sessions.indices {
        sessions[i]["server_id"] = server
        sessions[i]["terminal_id"] = "\(terminalPrefix)\(i)"
        if let state { sessions[i]["state"] = state; sessions[i]["prompt_card"] = NSNull() }
    }
    let message: [String: Any] = [
        "v": 1, "type": "snapshot", "counter": 1, "ts": 1_797_606_000.0,
        "server": root["server"] as Any, "workspaces": root["workspaces"] as Any, "sessions": sessions,
    ]
    return try JSONDecoder().decode(StreamMessage.self, from: JSONSerialization.data(withJSONObject: message))
}

struct ConfigTests {
    @Test func missingFileIsCreatedWithPlaceholders() throws {
        let url = tempConfigURL()
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        let loaded = AppConfig.load(from: url)
        #expect(loaded.error == nil)
        #expect(loaded.config == .default)
        #expect(FileManager.default.fileExists(atPath: url.path(percentEncoded: false)))
        #expect(loaded.config.servers.map(\.name) == ["Mac", "Linux"])
        // MB6: the Mac is its local socket; the Linux server stays a placeholder until it is live.
        #expect(loaded.config.servers[0].socketPath == ServerEntry.macSocketPath)
        #expect(loaded.config.servers[0].isConfigured)
        #expect(!loaded.config.servers[1].isConfigured)
        // Reading it again gives the same thing.
        #expect(AppConfig.load(from: url).config == loaded.config)
    }

    /// A1: a folder name with a space (like "Application Support") must not hide the file.
    @Test func customEntrySurvivesLoadInFolderWithSpace() throws {
        let dir = FileManager.default.temporaryDirectory
            .appending(path: "AgentConsoleMacTests space \(UUID().uuidString)", directoryHint: .isDirectory)
        let url = dir.appending(path: "servers.json", directoryHint: .notDirectory)
        defer { try? FileManager.default.removeItem(at: dir) }
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        let bytes = try enc.encode(liveConfig)
        try bytes.write(to: url)
        let loaded = AppConfig.load(from: url)
        let same = loaded.config == liveConfig
        #expect(same)
        #expect(loaded.error == nil)
        #expect(try Data(contentsOf: url) == bytes)
    }

    @Test func savedURLsAreConfigured() throws {
        let url = tempConfigURL()
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try JSONEncoder().encode(liveConfig).write(to: url)
        let loaded = AppConfig.load(from: url)
        let same = loaded.config == liveConfig
        let allConfigured = loaded.config.servers.allSatisfy { $0.isConfigured }
        #expect(same)
        #expect(allConfigured)
    }

    @Test func brokenFileGivesDefaultAndAnErrorAndIsLeftAlone() throws {
        let url = tempConfigURL()
        defer { try? FileManager.default.removeItem(at: url.deletingLastPathComponent()) }
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data("not json".utf8).write(to: url)
        let loaded = AppConfig.load(from: url)
        #expect(loaded.config == .default)
        #expect(loaded.error != nil)
        let after = try Data(contentsOf: url)
        #expect(after == Data("not json".utf8))
    }

    @Test func badURLsAreNotConfigured() {
        #expect(!ServerEntry(name: "A", baseURL: "", hostName: nil).isConfigured)
        #expect(!ServerEntry(name: "A", baseURL: "ftp://host", hostName: nil).isConfigured)
        #expect(!ServerEntry(name: "A", baseURL: ServerEntry.placeholderURL, hostName: nil).isConfigured)
        #expect(ServerEntry(name: "A", baseURL: "https://linux.example.ts.net", hostName: "linux").isConfigured)
    }
}

struct AppModelTests {
    @Test func notConfiguredStaysOff() async {
        let model = AppModel(config: AppConfig(servers: [
            ServerEntry(name: "Mac", baseURL: ServerEntry.placeholderURL),
            ServerEntry(name: "Linux", baseURL: ServerEntry.placeholderURL),
        ]))
        await model.start()
        #expect(model.store == nil)
        #expect(!model.isLiveEnabled)
        #expect(model.links.map(\.state) == [.notConfigured, .notConfigured])
        #expect(model.rows.isEmpty)
    }

    @Test func mergesBothServersEvenWithTheSameTerminalId() async throws {
        let model = AppModel(config: liveConfig, makeFeed: { _ in QuietFeed() },
                             now: { AppModel.previewNow })
        await model.start()
        let store = try #require(model.store)
        for name in ["Mac", "Linux"] {
            await store.apply(.connected, from: name)
            // Same terminal ids on both servers: they must not collapse into one.
            await store.apply(.message(try snapshot(server: name.lowercased(), terminalPrefix: "term_")), from: name)
        }
        await model.refresh()
        #expect(model.rows.count == 4)
        #expect(Set(model.rows.map(\.id)).count == 4)
        #expect(Set(model.rows.map(\.key.server)) == ["Mac", "Linux"])
        #expect(model.links.map(\.state) == [.up, .up])
        #expect(model.needYouCount == 2)   // one blocked_approval session per server
        #expect(model.pendingPrompt != nil)
        await model.stop()
    }

    @Test func downServerKeepsItsSessionsDimmed() async throws {
        let model = AppModel(config: liveConfig, makeFeed: { _ in QuietFeed() },
                             now: { AppModel.previewNow })
        await model.start()
        let store = try #require(model.store)
        for name in ["Mac", "Linux"] {
            await store.apply(.connected, from: name)
            await store.apply(.message(try snapshot(server: name.lowercased(), terminalPrefix: "t_")), from: name)
        }
        await store.apply(.disconnected(.transport("gone"), retryIn: 1), from: "Mac")
        await model.refresh()
        #expect(model.rows.count == 4)
        let mac = model.rows.filter { $0.key.server == "Mac" }
        let linux = model.rows.filter { $0.key.server == "Linux" }
        #expect(mac.allSatisfy { $0.isStale && $0.indicator.dimmed && !$0.indicator.blinking })
        #expect(linux.allSatisfy { !$0.serverStale })
        #expect(model.link(named: "Mac").state == .down)
        #expect(model.link(named: "Linux").state == .up)
        await model.stop()
    }

    @Test func unconfiguredServerIsReportedWhileTheOtherRuns() async throws {
        var config = liveConfig
        config.servers[1].baseURL = ServerEntry.placeholderURL
        let model = AppModel(config: config, makeFeed: { _ in QuietFeed() }, now: { AppModel.previewNow })
        await model.start()
        #expect(model.configuredServers.map(\.name) == ["Mac"])
        await model.refresh()
        #expect(model.link(named: "Linux").state == .notConfigured)
        #expect(model.link(named: "Mac").state == .down)   // configured, no connection yet
        await model.stop()
    }

    @Test func previewDataFillsEveryPart() {
        let model = AppModel.preview()
        #expect(model.sessionCount > 0)
        #expect(model.usage != nil)
        #expect(!model.attention.isEmpty)
        #expect(model.pendingPrompt != nil)
        #expect(model.failedCount == 1)
        #expect(model.rows.contains { $0.isStale })
        #expect(!model.paused)
        #expect(AppModel.preview(paused: true).paused)
    }
}
