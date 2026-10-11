// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "WeekKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "WeekKit", targets: ["WeekKit"])],
    targets: [
        .target(name: "WeekKit"),
        .testTarget(name: "WeekKitTests", dependencies: ["WeekKit"]),
    ]
)
