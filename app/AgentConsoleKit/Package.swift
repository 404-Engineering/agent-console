// swift-tools-version: 6.1
import PackageDescription

let package = Package(
    name: "AgentConsoleKit",
    platforms: [.macOS(.v15), .iOS(.v18)],
    products: [
        .library(name: "AgentConsoleKit", targets: ["AgentConsoleKit"]),
    ],
    targets: [
        .target(name: "AgentConsoleKit"),
        .testTarget(
            name: "AgentConsoleKitTests",
            dependencies: ["AgentConsoleKit"],
            resources: [.copy("Fixtures")]
        ),
    ],
    swiftLanguageModes: [.v6]
)
