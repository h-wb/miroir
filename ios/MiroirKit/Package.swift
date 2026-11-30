// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MiroirKit",
    platforms: [.iOS(.v18), .macOS(.v15)],
    products: [
        .library(name: "MiroirKit", targets: ["MiroirKit"]),
        .library(name: "MiroirFeatures", targets: ["MiroirFeatures"]),
    ],
    targets: [
        .target(name: "MiroirKit"),
        .target(name: "MiroirFeatures", dependencies: ["MiroirKit"]),
        .testTarget(name: "MiroirKitTests", dependencies: ["MiroirKit"], resources: [.copy("Fixtures")]),
        .testTarget(name: "MiroirFeaturesTests", dependencies: ["MiroirFeatures", "MiroirKit"]),
    ],
    swiftLanguageModes: [.v6]
)
