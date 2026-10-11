// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "SearchKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "SearchKit", targets: ["SearchKit"])],
    targets: [
        .target(name: "SearchKit"),
        .testTarget(name: "SearchKitTests", dependencies: ["SearchKit"]),
    ]
)
