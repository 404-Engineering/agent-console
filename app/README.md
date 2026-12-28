# app/

Native Apple clients for Agent Console.

| Folder | What |
|---|---|
| `AgentConsoleKit/` | Swift package: wire models, bridge/stream clients, server store. Shared by every client. |
| `AgentConsoleMac/` | macOS SwiftUI app (`AgentConsoleMac.xcodeproj`, bundle id `local.agentconsole.mac`). |

Notes:
- The Mac app signs with "Sign to Run Locally" only (no Apple ID, no App Store).
- Views avoid AppKit so iPad and iPhone can reuse them later; macOS is the only destination for now.
- Xcode's `xcuserdata/`, `DerivedData/` and `.build/` are ignored.
