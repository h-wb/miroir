// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MiroirKit",
    platforms: [.iOS(.v18), .macOS(.v15)],
    products: [.library(name: "MiroirKit", targets: ["MiroirKit"])],
    targets: [
        .target(name: "MiroirKit"),
        .testTarget(name: "MiroirKitTests", dependencies: ["MiroirKit"], resources: [.copy("Fixtures")]),
    ],
    swiftLanguageModes: [.v6]
)
