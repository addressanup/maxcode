// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ShapeKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "ShapeKit", targets: ["ShapeKit"])],
    targets: [
        .target(name: "ShapeKit"),
        .testTarget(name: "ShapeKitTests", dependencies: ["ShapeKit"]),
    ]
)
