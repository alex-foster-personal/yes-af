// swift-tools-version:5.9
// The yes-af popup: a floating card for the questions held by the yes-af hub (yes_af.py).
import PackageDescription

let package = Package(
    name: "YesAf",
    platforms: [.macOS(.v14)],
    targets: [.executableTarget(name: "YesAf", path: "Sources/YesAf",
                                linkerSettings: [.linkedFramework("Carbon")])]
)
