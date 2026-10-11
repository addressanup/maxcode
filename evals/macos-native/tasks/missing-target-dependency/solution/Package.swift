// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ReportKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "Reports", targets: ["Reports"])],
    targets: [
        .target(name: "Formatting"),
        .target(name: "Reports", dependencies: ["Formatting"]),
        .testTarget(name: "ReportsTests", dependencies: ["Reports"]),
    ]
)
