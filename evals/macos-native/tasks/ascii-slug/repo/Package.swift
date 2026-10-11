// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "SlugKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "SlugKit", targets: ["SlugKit"])],
    targets: [
        .target(name: "SlugKit"),
        .testTarget(name: "SlugKitTests", dependencies: ["SlugKit"]),
    ]
)
