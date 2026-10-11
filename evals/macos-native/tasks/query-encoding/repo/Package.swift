// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "APIKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "APIKit", targets: ["APIKit"])],
    targets: [
        .target(name: "APIKit"),
        .testTarget(name: "APIKitTests", dependencies: ["APIKit"]),
    ]
)
