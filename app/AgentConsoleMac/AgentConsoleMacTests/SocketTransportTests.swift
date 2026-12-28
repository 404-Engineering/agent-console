import Foundation
import Testing
import CryptoKit
import AgentConsoleKit
@testable import AgentConsoleMac

// MB6: the server kind (socketPath), and the Unix-socket transport against a tiny socket server
// started inside each test (POSIX, on a background thread).

/// A one-shot-per-connection Unix socket server. `handler` gets the accepted fd and runs on a thread.
nonisolated final class TestSocketServer: @unchecked Sendable {
    let path: String
    private let fd: Int32
    private let lock = NSLock()
    private var _requests: [String] = []
    var requests: [String] { lock.lock(); defer { lock.unlock() }; return _requests }

    init(handler: @escaping @Sendable (Int32, TestSocketServer) -> Void) throws {
        // Short path: the container's tmp folder keeps it far under 104 bytes.
        let dir = NSTemporaryDirectory()
        path = (dir as NSString).appendingPathComponent("ac-\(UUID().uuidString.prefix(8)).sock")
        unlink(path)
        fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw UnixSocketError.connect("socket()") }
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            for (i, b) in bytes.enumerated() { raw[i] = b }
            raw[bytes.count] = 0
        }
        let size = socklen_t(MemoryLayout<sockaddr_un>.size)
        let rc = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, size) }
        }
        guard rc == 0, listen(fd, 8) == 0 else { close(fd); throw UnixSocketError.connect("bind/listen errno \(errno)") }
        let listenFD = fd
        Thread.detachNewThread { [self] in
            while true {
                let c = accept(listenFD, nil, nil)
                if c < 0 { return }
                Thread.detachNewThread { handler(c, self); close(c) }
            }
        }
    }

    func record(_ request: String) { lock.lock(); _requests.append(request); lock.unlock() }

    func stop() { shutdown(fd, SHUT_RDWR); close(fd); unlink(path) }

    // MARK: helpers for handlers
    static func readHead(_ c: Int32) -> String {
        var buf = [UInt8]()
        var one = [UInt8](repeating: 0, count: 1)
        while !(buf.count >= 4 && buf.suffix(4) == [13, 10, 13, 10]) {
            if read(c, &one, 1) != 1 { break }
            buf.append(one[0])
        }
        return String(decoding: buf, as: UTF8.self)
    }

    static func readExactly(_ c: Int32, _ n: Int) -> [UInt8] {
        var out = [UInt8](); var tmp = [UInt8](repeating: 0, count: n)
        while out.count < n {
            let r = read(c, &tmp, n - out.count)
            if r <= 0 { break }
            out += tmp[0..<r]
        }
        return out
    }

    static func write(_ c: Int32, _ data: [UInt8]) {
        var off = 0
        while off < data.count {
            let r = data[off...].withUnsafeBytes { Darwin.write(c, $0.baseAddress, $0.count) }
            if r <= 0 { return }
            off += r
        }
    }

    static func write(_ c: Int32, _ s: String) { write(c, Array(s.utf8)) }

    /// An unmasked server frame.
    static func serverFrame(_ opcode: UInt8, _ payload: [UInt8], fin: Bool = true) -> [UInt8] {
        var out: [UInt8] = [(fin ? 0x80 : 0) | opcode]
        if payload.count < 126 { out.append(UInt8(payload.count)) }
        else { out.append(126); out += [UInt8(payload.count >> 8), UInt8(payload.count & 0xFF)] }
        return out + payload
    }

    /// Reads one masked client frame; returns (opcode, unmasked payload).
    static func readClientFrame(_ c: Int32) -> (UInt8, [UInt8])? {
        let h = readExactly(c, 2)
        guard h.count == 2 else { return nil }
        var len = Int(h[1] & 0x7F)
        if len == 126 { let e = readExactly(c, 2); len = Int(e[0]) << 8 | Int(e[1]) }
        else if len == 127 { len = readExactly(c, 8).reduce(0) { $0 << 8 | Int($1) } }
        let mask = h[1] & 0x80 != 0 ? readExactly(c, 4) : [0, 0, 0, 0]
        var p = readExactly(c, len)
        for i in p.indices { p[i] ^= mask[i % 4] }
        return (h[0] & 0x0F, p)
    }
}

private nonisolated func httpReply(_ status: Int, _ body: String, extra: String = "") -> String {
    "HTTP/1.0 \(status) X\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\n\(extra)\r\n\(body)"
}

struct SocketConfigTests {
    @Test func oldFileWithOnlyBaseURLStillDecodes() throws {
        let old = #"{"servers":[{"name":"Mac","baseURL":"http://not-configured.invalid:8765","hostName":null},{"name":"Linux","baseURL":"http://100.64.0.2:8765"}]}"#
        let cfg = try JSONDecoder().decode(AppConfig.self, from: Data(old.utf8))
        #expect(cfg.servers.map(\.name) == ["Mac", "Linux"])
        #expect(cfg.servers.allSatisfy { $0.socketPath == nil })
        #expect(!cfg.servers[0].isConfigured)
        #expect(cfg.servers[1].isConfigured)
        #expect(cfg.socketPaths.isEmpty)
    }

    @Test func socketEntryDecodesAndMapsToLocalhost() throws {
        let json = #"{"servers":[{"name":"Mac","socketPath":"~/.agent-console/bridge/bridge.sock"}]}"#
        let cfg = try JSONDecoder().decode(AppConfig.self, from: Data(json.utf8))
        let mac = cfg.servers[0]
        #expect(mac.baseURL == nil)
        #expect(mac.isConfigured)
        let kit = try #require(mac.kitConfig)
        #expect(kit.baseURL.absoluteString == "http://localhost")
        #expect(kit.hostName == "localhost")
        let home = ServerEntry.realHomeDirectory()
        #expect(cfg.socketPaths["Mac"] == home + "/.agent-console/bridge/bridge.sock")
        // The real home, not the sandbox container.
        #expect(!(cfg.socketPaths["Mac"] ?? "").contains("/Library/Containers/"))
    }

    @Test func encodingLeavesOutAbsentKeys() throws {
        let enc = JSONEncoder(); enc.outputFormatting = [.sortedKeys]
        let s = String(decoding: try enc.encode(ServerEntry(name: "Mac", socketPath: "/tmp/x.sock")), as: UTF8.self)
        #expect(s == #"{"name":"Mac","socketPath":"\/tmp\/x.sock"}"#)
    }

    @Test func badSocketPathsAreNotConfigured() {
        #expect(!ServerEntry(name: "A", socketPath: "").isConfigured)
        #expect(!ServerEntry(name: "A", socketPath: "relative/b.sock").isConfigured)
        #expect(!ServerEntry(name: "A", socketPath: "/tmp/../etc/b.sock").isConfigured)
        #expect(!ServerEntry(name: "A", socketPath: "/" + String(repeating: "a", count: 103)).isConfigured)
        #expect(ServerEntry(name: "A", socketPath: "/" + String(repeating: "a", count: 102)).isConfigured)
        // socketPath wins over baseURL.
        let both = ServerEntry(name: "A", baseURL: "http://100.64.0.2:8765", socketPath: "/tmp/b.sock")
        #expect(both.kitConfig?.baseURL.absoluteString == "http://localhost")
        #expect(ServerEntry.resolveSocketPath("~/x.sock", home: "/Users/u") == "/Users/u/x.sock")
    }

    @Test func defaultIsMacSocketAndLinuxPlaceholder() {
        let d = AppConfig.default
        #expect(d.servers[0].name == "Mac" && d.servers[0].socketPath == "~/.agent-console/bridge/bridge.sock")
        #expect(d.servers[1].name == "Linux" && d.servers[1].baseURL == ServerEntry.placeholderURL)
        #expect(!d.servers[1].isConfigured)
        #expect(ServerEntry.linuxURLWhenLive == "http://server1.example.ts.net:8765")
    }
}

struct MB6SmallFixTests {
    @Test func searchHidesEmptyNoteOnlyWhileRateLimitedWithNoHits() {
        #expect(SearchLogic.hideEmptyNote(rateLimited: true, hits: 0))
        #expect(!SearchLogic.hideEmptyNote(rateLimited: true, hits: 3))
        #expect(!SearchLogic.hideEmptyNote(rateLimited: false, hits: 0))
    }
}

struct UnixHTTPTransportTests {
    @Test func requestBytesHaveLocalhostAndNoBrowserHeaders() throws {
        var req = URLRequest(url: URL(string: "http://localhost/v1/search?q=a%20b&limit=5")!)
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        req.setValue("http://evil.example", forHTTPHeaderField: "Origin")
        req.setValue("cross-site", forHTTPHeaderField: "Sec-Fetch-Site")
        req.setValue("100.100.100.116", forHTTPHeaderField: "Host")
        let text = String(decoding: try UnixSocketHTTPTransport.serialize(req), as: UTF8.self)
        #expect(text.hasPrefix("GET /v1/search?q=a%20b&limit=5 HTTP/1.1\r\nHost: localhost\r\n"))
        #expect(text.contains("Accept: application/json\r\n"))
        #expect(text.contains("Connection: close\r\n"))
        #expect(!text.lowercased().contains("origin"))
        #expect(!text.lowercased().contains("sec-fetch"))
        #expect(!text.contains("100.100.100.116"))
        #expect(!text.contains("Content-Length"))   // a GET with no body
        #expect(text.hasSuffix("\r\n\r\n"))
    }

    @Test func postCarriesBodyAndLength() throws {
        var req = URLRequest(url: URL(string: "http://localhost/v1/input/text")!)
        req.httpMethod = "POST"
        req.httpBody = Data(#"{"a":1}"#.utf8)
        let text = String(decoding: try UnixSocketHTTPTransport.serialize(req), as: UTF8.self)
        #expect(text.contains("Content-Length: 7\r\n"))
        #expect(text.hasSuffix("\r\n\r\n{\"a\":1}"))
    }

    @Test func headerInjectionIsRefused() {
        var req = URLRequest(url: URL(string: "http://localhost/v1/state")!)
        req.setValue("x\r\nOrigin: y", forHTTPHeaderField: "X-Test")
        // URLRequest may already clean the value; either way no injected header line may go out.
        if let data = try? UnixSocketHTTPTransport.serialize(req) {
            let text = String(decoding: data, as: UTF8.self)
            #expect(!text.contains("\r\nOrigin"))
            #expect(text.components(separatedBy: "\r\n").filter { $0.hasPrefix("X-Test") }.count <= 1)
        }
        // A bad header name is refused by the transport itself.
        var bad = URLRequest(url: URL(string: "http://localhost/v1/state")!)
        bad.setValue("1", forHTTPHeaderField: "X Bad")
        #expect(throws: UnixSocketError.self) { try UnixSocketHTTPTransport.serialize(bad) }
    }

    @Test func bridgeClientReadsOverTheSocket() async throws {
        let server = try TestSocketServer { c, s in
            let head = TestSocketServer.readHead(c)
            s.record(head)
            if head.hasPrefix("GET /v1/whoami ") {
                TestSocketServer.write(c, httpReply(200, #"{"device":"local","node":"local:uid:501","role":"device","server_id":"mac"}"#))
            } else if head.hasPrefix("GET /health ") {
                // No Content-Length: the body runs to the close.
                TestSocketServer.write(c, "HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + #"{"ok":true,"server_id":"mac","version":"0.1.0"}"#)
            } else {
                TestSocketServer.write(c, httpReply(404, #"{"error":"not found"}"#))
            }
        }
        defer { server.stop() }
        let cfg = try #require(ServerEntry(name: "Mac", socketPath: server.path).kitConfig)
        let client = BridgeTransports.client(for: cfg, socketPath: server.path)
        let who = try await client.whoami()
        #expect(who.device == "local")
        let health = try await client.health()
        #expect(health.ok)
        await #expect(throws: BridgeError.self) { _ = try await client.jobs() }
        let heads = server.requests
        #expect(heads.count == 3)
        #expect(heads.allSatisfy { $0.contains("\r\nHost: localhost\r\n") })
        #expect(heads.allSatisfy { !$0.lowercased().contains("origin:") && !$0.lowercased().contains("sec-fetch") })
    }

    @Test func rateLimitHeaderReachesTheClient() async throws {
        let server = try TestSocketServer { c, _ in
            _ = TestSocketServer.readHead(c)
            TestSocketServer.write(c, httpReply(429, #"{"error":"rate_limited","retry_after":7}"#, extra: "Retry-After: 7\r\n"))
        }
        defer { server.stop() }
        let client = BridgeTransports.client(for: ServerEntry(name: "Mac", socketPath: server.path).kitConfig!,
                                             socketPath: server.path)
        do {
            _ = try await client.search(SearchQuery(q: "x"))
            Issue.record("expected 429")
        } catch BridgeError.rateLimited(let after, _) {
            #expect(after == 7)
        }
    }

    @Test func missingSocketFailsFast() async throws {
        let t = UnixSocketHTTPTransport(path: NSTemporaryDirectory() + "no-such-\(UUID().uuidString.prefix(6)).sock")
        let start = Date()
        await #expect(throws: (any Error).self) {
            _ = try await t.send(URLRequest(url: URL(string: "http://localhost/health")!, timeoutInterval: 5))
        }
        #expect(Date().timeIntervalSince(start) < 4)
    }

    @Test func silentServerTimesOut() async throws {
        let server = try TestSocketServer { c, _ in
            _ = TestSocketServer.readHead(c)
            Thread.sleep(forTimeInterval: 3)
        }
        defer { server.stop() }
        let t = UnixSocketHTTPTransport(path: server.path)
        await #expect(throws: UnixSocketError.timedOut) {
            _ = try await t.send(URLRequest(url: URL(string: "http://localhost/health")!, timeoutInterval: 0.5))
        }
    }
}

struct UnixWebSocketTests {
    @Test func frameIsMaskedAndSized() {
        let f = UnixWebSocketConnection.frame(opcode: 1, payload: Data("hi".utf8), mask: [1, 2, 3, 4])
        #expect([UInt8](f) == [0x81, 0x82, 1, 2, 3, 4, UInt8(ascii: "h") ^ 1, UInt8(ascii: "i") ^ 2])
        let big = UnixWebSocketConnection.frame(opcode: 1, payload: Data(count: 300), mask: [0, 0, 0, 0])
        #expect([UInt8](big.prefix(4)) == [0x81, 0x80 | 126, 0x01, 0x2C])
        #expect(UnixWebSocketConnection.parseClose(Data([0x03, 0xF5, 0x78])) == (1013, "x"))
        #expect(UnixWebSocketConnection.parseClose(Data()).0 == 1005)
    }

    @Test func handshakeHasOnlyTheNeededHeaders() {
        let text = String(decoding: UnixSocketWebSocketTransport.handshake(target: "/v1/stream", key: "abc"), as: UTF8.self)
        #expect(text == "GET /v1/stream HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: abc\r\nSec-WebSocket-Version: 13\r\n\r\n")
        // RFC 6455 section 1.3 example.
        #expect(UnixSocketWebSocketTransport.acceptValue(for: "dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
    }

    @Test func streamOverSocket() async throws {
        let server = try TestSocketServer { c, s in
            let head = TestSocketServer.readHead(c)
            s.record(head)
            let key = head.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }?
                .dropFirst("Sec-WebSocket-Key: ".count) ?? ""
            let accept = Data(Insecure.SHA1.hash(data: Data((key + UnixSocketWebSocketTransport.magic).utf8))).base64EncodedString()
            TestSocketServer.write(c, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: \(accept)\r\n\r\n")
            // A ping first (the client must answer pong), then a message in two fragments.
            TestSocketServer.write(c, TestSocketServer.serverFrame(0x9, [7]))
            TestSocketServer.write(c, TestSocketServer.serverFrame(0x1, Array(#"{"v":1,"#.utf8), fin: false))
            TestSocketServer.write(c, TestSocketServer.serverFrame(0x0, Array(#""type":"pong","id":"a"}"#.utf8)))
            guard let pong = TestSocketServer.readClientFrame(c), pong.0 == 0xA, pong.1 == [7] else {
                s.record("NO PONG"); return
            }
            // Echo the client's text frame back, then close with 1013.
            if let msg = TestSocketServer.readClientFrame(c), msg.0 == 0x1 {
                s.record("CLIENT:" + String(decoding: msg.1, as: UTF8.self))
                TestSocketServer.write(c, TestSocketServer.serverFrame(0x1, msg.1))
            }
            TestSocketServer.write(c, TestSocketServer.serverFrame(0x8, [0x03, 0xF5] + Array("busy".utf8)))
            _ = TestSocketServer.readClientFrame(c)   // the close echo
        }
        defer { server.stop() }
        let transport = UnixSocketWebSocketTransport(path: server.path)
        var req = URLRequest(url: URL(string: "ws://localhost/v1/stream")!)
        req.setValue("http://evil.example", forHTTPHeaderField: "Origin")   // must not be sent
        let conn = try await transport.connect(req)
        let first = try await conn.receive()
        #expect(first == #"{"v":1,"type":"pong","id":"a"}"#)
        try await conn.send(text: #"{"op":"ping","id":"b"}"#)
        let echo = try await conn.receive()
        #expect(echo == #"{"op":"ping","id":"b"}"#)
        do {
            _ = try await conn.receive()
            Issue.record("expected a closure")
        } catch let closure as WebSocketClosure {
            #expect(closure.code == 1013)
            #expect(closure.reason == "busy")
        }
        let heads = server.requests
        #expect(heads.first?.hasPrefix("GET /v1/stream HTTP/1.1\r\nHost: localhost\r\n") == true)
        #expect(heads.first.map { !$0.lowercased().contains("origin") } == true)
        #expect(heads.contains("CLIENT:" + #"{"op":"ping","id":"b"}"#))
    }

    @Test func refusedUpgradeThrows() async throws {
        let server = try TestSocketServer { c, _ in
            _ = TestSocketServer.readHead(c)
            TestSocketServer.write(c, httpReply(403, #"{"error":"forbidden"}"#))
        }
        defer { server.stop() }
        await #expect(throws: UnixSocketError.handshake("HTTP 403")) {
            _ = try await UnixSocketWebSocketTransport(path: server.path)
                .connect(URLRequest(url: URL(string: "ws://localhost/v1/stream")!))
        }
    }

    @Test func streamClientDecodesSnapshotThroughTheSocket() async throws {
        let snapshot = String(decoding: AppModel.fixtureData("preview_state"), as: UTF8.self)
        let server = try TestSocketServer { c, _ in
            let head = TestSocketServer.readHead(c)
            let key = head.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }?
                .dropFirst("Sec-WebSocket-Key: ".count) ?? ""
            let accept = Data(Insecure.SHA1.hash(data: Data((key + UnixSocketWebSocketTransport.magic).utf8))).base64EncodedString()
            TestSocketServer.write(c, "HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: \(accept)\r\n\r\n")
            // A snapshot message built from the preview state fixture.
            guard var obj = try? JSONSerialization.jsonObject(with: Data(snapshot.utf8)) as? [String: Any] else { return }
            obj["v"] = 1; obj["type"] = "snapshot"; obj["counter"] = 1; obj["ts"] = 1_797_606_000.0
            let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
            var frame: [UInt8] = [0x81]
            let n = data.count
            if n < 126 { frame.append(UInt8(n)) }
            else if n <= 0xFFFF { frame += [126, UInt8(n >> 8), UInt8(n & 0xFF)] }
            else { frame.append(127); for sh in stride(from: 56, through: 0, by: -8) { frame.append(UInt8(n >> sh & 0xFF)) } }
            TestSocketServer.write(c, frame + [UInt8](data))
            Thread.sleep(forTimeInterval: 1)
        }
        defer { server.stop() }
        let stream = BridgeTransports.stream(for: BridgeEndpoint(baseURL: URL(string: "http://localhost")!, hostName: "localhost"),
                                             socketPath: server.path)
        await stream.start()
        var gotSnapshot = false
        for await event in stream.events {
            if case .message(.snapshot(let s)) = event { gotSnapshot = !s.sessions.isEmpty; break }
        }
        await stream.stop()
        #expect(gotSnapshot)
    }
}
