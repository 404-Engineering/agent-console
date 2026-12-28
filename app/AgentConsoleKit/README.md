# AgentConsoleKit

The shared Swift package for the Agent Console apps. Foundation only: no AppKit, UIKit or SwiftUI. It builds on Linux and on macOS 15 / iOS 18, in Swift 6 language mode.

**Status: models, state/colour rules, `BridgeClient`, `StreamClient` and the multi-server `ServerStore` done (SK1a–SK1e). Public memberwise inits on `ServerStatus`, `StoredSession`, `Server`, `Session`, `PromptCard` and `PromptOption` so the app can build previews and tests (SK2). Waiting `recommended` / `seen_at` / `seen_by` with `optionList` and `isSeen`, `markWaitingSeen(id:)`, and `usageHistory(hours:)` with `UsageHistory` (SK4). Flow events: `FlowEvent`, `FlowKind`, `FlowPage`, `StreamMessage.flow` and `flow(since:)`; Coordinator's node state decodes found and not found (SK5b; 117 tests). Snapshot `read_only` into `ServerStatus.readOnly`, `WaitingItem.freeText` / `takesTypedAnswer`, and `BridgeClient.cancelPending(id:hash:)` returning `PendingCancelResult` (SK7b; 127 tests).**

The Mac app (`app/AgentConsoleMac/`) uses it through a local package reference.

## Layout
- `Package.swift`: library `AgentConsoleKit`, test target `AgentConsoleKitTests` (fixtures are bundled resources).
- `Sources/AgentConsoleKit/`
  - `WireEnum.swift`: the `WireEnum` protocol (unknown values decode to `.unknown(String)`) and `JSONValue`.
  - `Enums.swift`: every string enum in `bridge/API.md`, including `ErrorCode`.
  - `StateModels.swift`: health, whoami, server, workspace, session, prompt card, department, attention, `/v1/state`, jobs, waiting, usage.
  - `DataModels.swift`: graph, kanban, alerts, journal, devices, search, transcript pages, audit.
  - `ControlModels.swift`: pending actions, sent / lifecycle / waiting-answer results, request bodies, `ErrorBody`.
  - `Indicator.swift`: `ColourRole`, `Indicator`, `IndicatorRules` (pure state-to-LED rules and stale dimming; no SwiftUI).
  - `BridgeClient.swift`: the `BridgeClient` actor (every read and write route, typed outcomes, 429 handling). `BridgeErrors.swift`: `BridgeEndpoint`, `HTTPTransport`, `BridgeError`. Requests never carry `Origin` or `Sec-Fetch-*`.
  - `StreamClient.swift`: the `StreamClient` actor (`/v1/stream`: `events` as an `AsyncStream<StreamEvent>`, `open` / `close` / `ping` / `resnapshot`, reconnect with 1 s doubling to 30 s on an injected `sleep`, close 1013 as `StreamError.tooManySockets`, snapshots and changes always carry `server_id`). `WebSocketTransport.swift`: the `WebSocketTransport` / `WebSocketConnection` protocols and `URLSessionWebSocketTransport` (real; works on Linux through FoundationNetworking).
  - `ServerStore.swift`: `ServerConfig`, `ServerFeed` (`StreamClient` conforms), `SessionKey`, and the `ServerStore` actor: merges each server's snapshots and changes keyed by `(server, terminal_id)`. Staleness is per server and computed from an injected clock: down, never heard, no message of any kind for 45 s (the silence watchdog `StreamClient` lacks), or `reachable: false`. Stale sessions stay listed, dimmed.
  - `StreamModels.swift`: WebSocket server messages (`StreamMessage`) and client ops (`StreamOp`).
- `Tests/AgentConsoleKitTests/`: `DecodeTests.swift`, `IndicatorTests.swift`, `BridgeClientTests.swift` (fake transport and a `URLProtocol` stub), `StreamClientTests.swift` (fake WebSocket transport and clock), `ServerStoreTests.swift` (fake feeds and clock) and `Fixtures/*.json` (copied from the `bridge/API.md` examples; a few are built from its field tables).

Field names follow `bridge/API.md`. snake_case keys are mapped with explicit `CodingKeys` (no `convertFromSnakeCase`, so dictionary keys such as `"has_session/herdr"` are untouched).

## Run the tests
```
swift build --package-path app/AgentConsoleKit
swift test  --package-path app/AgentConsoleKit
```
No network is used.
