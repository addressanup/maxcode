// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ThumbnailKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "ThumbnailKit", targets: ["ThumbnailKit"])],
    targets: [
        .target(name: "ThumbnailKit"),
        .testTarget(name: "ThumbnailKitTests", dependencies: ["ThumbnailKit"]),
    ]
)
