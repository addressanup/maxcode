// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "CacheKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "CacheKit", targets: ["CacheKit"])],
    targets: [
        .target(name: "CacheKit"),
        .testTarget(name: "CacheKitTests", dependencies: ["CacheKit"]),
    ]
)
