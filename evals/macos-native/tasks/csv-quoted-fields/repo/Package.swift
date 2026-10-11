// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "CSVKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "CSVKit", targets: ["CSVKit"])],
    targets: [
        .target(name: "CSVKit"),
        .testTarget(name: "CSVKitTests", dependencies: ["CSVKit"]),
    ]
)
