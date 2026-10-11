// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "NumberKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "NumberKit", targets: ["NumberKit"])],
    targets: [
        .target(name: "NumberKit"),
        .testTarget(name: "NumberKitTests", dependencies: ["NumberKit"]),
    ]
)
