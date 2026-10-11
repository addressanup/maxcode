// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "LogKit",
    platforms: [.macOS(.v12)],
    products: [.library(name: "LogKit", targets: ["LogKit"])],
    targets: [
        .target(name: "LogKit"),
        .testTarget(name: "LogKitTests", dependencies: ["LogKit"]),
    ]
)
