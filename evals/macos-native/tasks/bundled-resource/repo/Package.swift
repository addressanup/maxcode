// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "GreetingKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "GreetingKit", targets: ["GreetingKit"])],
    targets: [
        .target(name: "GreetingKit"),
        .testTarget(name: "GreetingKitTests", dependencies: ["GreetingKit"]),
    ]
)
