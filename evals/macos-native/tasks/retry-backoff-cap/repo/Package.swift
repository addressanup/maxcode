// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "RetryKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "RetryKit", targets: ["RetryKit"])],
    targets: [
        .target(name: "RetryKit"),
        .testTarget(name: "RetryKitTests", dependencies: ["RetryKit"]),
    ]
)
