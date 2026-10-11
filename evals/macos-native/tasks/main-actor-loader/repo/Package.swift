// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ProfileKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "ProfileKit", targets: ["ProfileKit"])],
    targets: [
        .target(name: "ProfileKit"),
        .testTarget(name: "ProfileKitTests", dependencies: ["ProfileKit"]),
    ]
)
