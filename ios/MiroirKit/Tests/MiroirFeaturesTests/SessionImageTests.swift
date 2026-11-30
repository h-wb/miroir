import Foundation
import MiroirFeatures
import MiroirKit
import Testing
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

@MainActor private final class Storage: CredentialStorage {
    var saved: Credential?
    func load() -> Credential? { saved }
    func save(_ credential: Credential) { saved = credential }
    func delete() { saved = nil }
}

@MainActor private final class Authenticator: DeviceAuthenticator {
    var succeeds = false
    var pending: CheckedContinuation<Bool, Never>?
    var hold = false
    func authenticate(reason: String) async -> Bool {
        #expect(reason == "Unlock Miroir")
        if hold { return await withCheckedContinuation { pending = $0 } }
        return succeeds
    }
}

private final class WallClock: @unchecked Sendable {
    private let lock = NSLock()
    private var instant = Date(timeIntervalSince1970: 1000)
    func now() -> Date { lock.withLock { instant } }
    func advance(_ seconds: Double) { lock.withLock { instant += seconds } }
}

@Test @MainActor func sessionValidatesBeforeSavingAndForgets() async throws {
    let storage = Storage()
    let transport = FakeTransport { request in
        if request.url!.path == "/api/auth/token" { return FakeTransport.token }
        if request.url!.path == "/api/timeline/health" {
            return FakeTransport.json(#"{"error":"The timeline has not been built yet"}"#, status: 503)
        }
        return (200, Data([1, 2]))
    }
    let pipeline = ImagePipeline(store: EmptyStore())
    let session = Session(storage: storage, images: pipeline, transport: transport)
    await session.connect(server: "http://miroir.example", secret: "synthetic")
    #expect(session.error != nil)
    #expect(await transport.requests.isEmpty)
    await session.connect(server: "https://miroir.example", secret: "synthetic")
    #expect(storage.saved?.secret == "synthetic")
    #expect(await transport.requests.map { $0.url!.path } == ["/api/auth/token", "/api/timeline/health"])
    let restored = Session(storage: storage, images: pipeline, transport: transport)
    restored.restore()
    #expect(restored.client != nil)
    let client = try #require(session.client)
    let ref = MediaRef(connection: "screen", kind: "screenshots", key: "frame.jpg", state: .thumbnails)
    _ = try await pipeline.image(ref, size: .small360, client: client)
    await session.forget()
    #expect(storage.saved == nil)
    #expect(session.client == nil)
    await #expect(throws: CancellationError.self) { try await pipeline.image(ref, size: .small360, client: client) }
    await session.connect(server: "http://127.0.0.1:8000", secret: "synthetic")
    #expect(session.client != nil)
}

@Test(arguments: [401, 403, 503]) @MainActor func sessionRejectsFailedExchange(status: Int) async {
    let transport = FakeTransport { _ in FakeTransport.json("{}", status: status) }
    let storage = Storage()
    let session = Session(storage: storage, images: ImagePipeline(store: EmptyStore()), transport: transport)
    await session.connect(server: "https://miroir.example", secret: "synthetic")
    #expect(storage.saved == nil)
    #expect(session.error != nil)
    #expect(await transport.requests.count == 1)
}

@Test(arguments: [401, 403]) @MainActor func sessionRejectsUnauthorizedHealth(status: Int) async {
    let transport = FakeTransport { request in
        if request.url!.path == "/api/auth/token" { return FakeTransport.token }
        return FakeTransport.json("{}", status: status)
    }
    let storage = Storage()
    let session = Session(storage: storage, images: ImagePipeline(store: EmptyStore()), transport: transport)
    await session.connect(server: "https://miroir.example", secret: "synthetic")
    #expect(session.client == nil && storage.saved == nil && session.error != nil)
    #expect(await transport.requests.count == 2)
}

@Test @MainActor func lockCoversInactiveAndInvalidatesAuthenticationOnBackground() async {
    let auth = Authenticator()
    let lock = LockModel(authenticator: auth)
    #expect(lock.isLocked && lock.isCovered)
    lock.changePhase(.active)
    await lock.unlock()
    #expect(lock.isLocked && lock.error != nil)
    auth.hold = true
    let attempt = Task { await lock.unlock() }
    #expect(await eventually { auth.pending != nil })
    lock.changePhase(.inactive)
    #expect(lock.isCovered)
    lock.changePhase(.background)
    lock.changePhase(.active)
    auth.pending?.resume(returning: true)
    await attempt.value
    #expect(lock.isLocked && !lock.isCovered)
    auth.hold = false
    auth.succeeds = true
    await lock.unlock()
    #expect(!lock.isLocked)
    lock.changePhase(.inactive)
    #expect(lock.isCovered && !lock.isLocked)
    lock.changePhase(.background)
    #expect(lock.isLocked)
    lock.setEnabled(false)
    #expect(!lock.isLocked && lock.isCovered)
}

@Test func directoryStoreEvictsByBytesAndReadRecency() throws {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: dir) }
    let clock = WallClock()
    let store = DirectoryImageStore(directory: dir, budget: 6, now: clock.now)
    let data = Data([1, 2, 3])
    try store.put(data, for: "A/../" + String(repeating: "a", count: 300))
    clock.advance(1)
    try store.put(data, for: "b")
    clock.advance(1)
    #expect(try store.get("A/../" + String(repeating: "a", count: 300)) == data)
    clock.advance(1)
    try store.put(data, for: "c")
    #expect(try store.size() == 6)
    #expect(try store.get("b") == nil)
    #expect(try store.get("c") == data)
    try store.put(Data(repeating: 0, count: 7), for: "oversize")
    #expect(try store.get("oversize") == nil)
    try store.removeAll()
    #expect(try store.size() == 0)
}

@Test func pipelineDeduplicatesUsesByteLRUAndExpiresMissingThumbnails() async throws {
    let clock = WallClock()
    let transport = FakeTransport { request in
        if request.url!.path.hasPrefix("/api/auth") { return FakeTransport.token }
        if request.url!.lastPathComponent == "missing" { return (404, Data()) }
        try await Task.sleep(for: .milliseconds(15))
        return (200, Data([7, 8]))
    }
    let pipeline = ImagePipeline(store: EmptyStore(), memoryBudget: 4, now: clock.now)
    let ref: @Sendable (String) -> MediaRef = { MediaRef(connection: "source", kind: "screenshots", key: $0, state: .thumbnails) }
    async let one = pipeline.image(ref("a"), size: .small360, client: transport.client)
    async let two = pipeline.image(ref("a"), size: .small360, client: transport.client)
    let (a, b) = try await (one, two)
    #expect(a == .image(Data([7, 8])) && a == b)
    #expect(await transport.requests.filter { $0.url!.lastPathComponent == "a" }.count == 1)
    for name in ["b", "a", "c", "b"] { _ = try await pipeline.image(ref(name), size: .small360, client: transport.client) }
    #expect(await transport.requests.filter { $0.url!.lastPathComponent == "b" }.count == 2)
    for _ in 0..<2 {
        #expect(try await pipeline.image(ref("missing"), size: .large1280, client: transport.client) == .noThumbnail)
    }
    #expect(await transport.requests.filter { $0.url!.lastPathComponent == "missing" }.count == 1)
    clock.advance(31)
    _ = try await pipeline.image(ref("missing"), size: .large1280, client: transport.client)
    #expect(await transport.requests.filter { $0.url!.lastPathComponent == "missing" }.count == 2)
    let withheld = MediaRef(connection: "source", kind: "screenshots", key: "a", state: .withheld)
    #expect(try await pipeline.image(withheld, size: .small360, client: transport.client) == .withheld)
}
