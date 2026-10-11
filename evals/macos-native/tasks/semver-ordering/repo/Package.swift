// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "VersionKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "VersionKit", targets: ["VersionKit"])],
    targets: [
        .target(name: "VersionKit"),
        .testTarget(name: "VersionKitTests", dependencies: ["VersionKit"]),
    ]
)
