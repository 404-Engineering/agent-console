import Foundation
import AgentConsoleKit

/// One server in the small JSON config. No secrets: just a name and where to reach it.
///
/// A server is reached one of two ways:
/// - `baseURL`: HTTP over the vpn (the Linux server, `http://server1.example.ts.net:8765`
///   once it is live);
/// - `socketPath`: the bridge's local Unix socket on this Mac (decision 14.32). `~` means the
///   user's real home folder, not the app's sandbox container. If both are given, `socketPath` wins.
///
/// Older files have only `name`, `baseURL` and `hostName`; they still decode unchanged.
struct ServerEntry: Codable, Equatable, Identifiable {
    var name: String
    var baseURL: String?
    var hostName: String?
    var socketPath: String?
    var id: String { name }

    init(name: String, baseURL: String? = nil, hostName: String? = nil, socketPath: String? = nil) {
        self.name = name
        self.baseURL = baseURL
        self.hostName = hostName
        self.socketPath = socketPath
    }

    /// Placeholder host used by the default file. `.invalid` never resolves (RFC 6761).
    static let placeholderURL = "http://not-configured.invalid:8765"

    /// The Mac bridge's local socket. Its folder is the only one the sandbox lets the app reach
    /// (`com.apple.security.temporary-exception.files.home-relative-path.read-write`: `/.agent-console/bridge/`).
    static let macSocketPath = "~/.agent-console/bridge/bridge.sock"

    /// The Linux server bridge's address once the Linux server is live (the default keeps the placeholder until then).
    static let linuxURLWhenLive = "http://server1.example.ts.net:8765"

    /// A usable server: a valid socket path, or a parseable http(s) URL whose host is not the placeholder.
    var isConfigured: Bool { kitConfig != nil }

    /// True when this entry is reached through the local Unix socket.
    var usesSocket: Bool { socketPath != nil }

    /// The socket path with `~` expanded to the real home folder, if it is acceptable:
    /// absolute, no `..` component, no NUL, at most 103 bytes in UTF-8 (macOS `sun_path` is 104 with the NUL).
    var resolvedSocketPath: String? {
        guard let raw = socketPath?.trimmingCharacters(in: .whitespaces), !raw.isEmpty else { return nil }
        return Self.resolveSocketPath(raw, home: Self.realHomeDirectory())
    }

    var kitConfig: ServerConfig? {
        if socketPath != nil {
            guard resolvedSocketPath != nil else { return nil }
            // The URL only carries the path and query; the Unix transport sends `Host: localhost`.
            return ServerConfig(name: name, baseURL: URL(string: "http://localhost")!, hostName: "localhost")
        }
        guard let baseURL, let url = URL(string: baseURL.trimmingCharacters(in: .whitespaces)),
              let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = url.host(), !host.isEmpty, !host.hasSuffix(".invalid")
        else { return nil }
        return ServerConfig(name: name, baseURL: url, hostName: hostName)
    }

    nonisolated static func resolveSocketPath(_ raw: String, home: String) -> String? {
        var path = raw
        if path == "~" || path.hasPrefix("~/") {
            path = home + path.dropFirst()
        }
        guard path.hasPrefix("/"), !path.contains("\0"), path.utf8.count <= 103,
              !path.split(separator: "/").contains("..")
        else { return nil }
        return path
    }

    /// The user's real home folder (`getpwuid`), not the sandbox container `NSHomeDirectory()` gives.
    nonisolated static func realHomeDirectory() -> String {
        if let pw = getpwuid(getuid()), let dir = pw.pointee.pw_dir {
            return String(cString: dir)
        }
        return NSHomeDirectory()
    }
}

/// `servers.json` in Application Support.
struct AppConfig: Codable, Equatable {
    var servers: [ServerEntry]

    /// The Mac through its local socket; the Linux server a placeholder until it is live
    /// (then `ServerEntry.linuxURLWhenLive`).
    static let `default` = AppConfig(servers: [
        ServerEntry(name: "Mac", socketPath: ServerEntry.macSocketPath),
        ServerEntry(name: "Linux", baseURL: ServerEntry.placeholderURL, hostName: nil),
    ])

    /// Socket paths of the configured socket entries, by server name.
    var socketPaths: [String: String] {
        var out: [String: String] = [:]
        for entry in servers where entry.usesSocket {
            if let p = entry.resolvedSocketPath { out[entry.name] = p }
        }
        return out
    }

    /// `~/Library/Application Support/AgentConsole/servers.json` (inside the sandbox container).
    static func defaultFileURL() -> URL {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        return base.appending(path: "AgentConsole", directoryHint: .isDirectory)
            .appending(path: "servers.json", directoryHint: .notDirectory)
    }

    /// Reads the file. A missing file is created with the default content.
    /// An unreadable one gives the default and an error message; the file is left alone.
    static func load(from url: URL) -> (config: AppConfig, error: String?) {
        let fm = FileManager.default
        guard fm.fileExists(atPath: url.path(percentEncoded: false)) else {
            do {
                try fm.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                let enc = JSONEncoder()
                enc.outputFormatting = [.prettyPrinted, .sortedKeys]
                try enc.encode(AppConfig.default).write(to: url, options: .atomic)
                return (.default, nil)
            } catch {
                return (.default, "Could not create the server config: \(error.localizedDescription)")
            }
        }
        do {
            let config = try JSONDecoder().decode(AppConfig.self, from: Data(contentsOf: url))
            return (config, nil)
        } catch {
            return (.default, "Could not read the server config: \(error.localizedDescription)")
        }
    }
}
