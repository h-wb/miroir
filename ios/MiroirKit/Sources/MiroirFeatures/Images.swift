import Foundation
import MiroirKit

/// Calls are serialized by the owning pipeline.
public protocol ImageStore: Sendable {
    func get(_ key: String) throws -> Data?
    func put(_ data: Data, for key: String) throws
    func remove(_ key: String) throws
    func removeAll() throws
    func size() throws -> Int
    func evict() throws
}

public struct DirectoryImageStore: ImageStore {
    private let directory: URL
    private let budget: Int
    private let writingOptions: Data.WritingOptions
    private let now: @Sendable () -> Date

    public init(directory: URL, budget: Int = 300_000_000,
                writingOptions: Data.WritingOptions = [.atomic], now: @escaping @Sendable () -> Date = { Date() }) {
        self.directory = directory
        self.budget = max(0, budget)
        self.writingOptions = writingOptions
        self.now = now
    }

    private var files: FileManager { .default }

    // Encode components in bounded, reversible path segments; no media key is a filesystem path.
    private func file(_ key: String) -> URL {
        let hex = Array("0123456789abcdef".utf8)
        let encoded = key.utf8.flatMap { byte -> [UInt8] in
            return [hex[Int(byte >> 4)], hex[Int(byte & 15)]]
        }
        let path = stride(from: 0, to: encoded.count, by: 120).reduce(directory) { url, i in
            url.appendingPathComponent("k" + String(decoding: encoded[i..<min(i + 120, encoded.count)], as: UTF8.self),
                                      isDirectory: true)
        }
        return path.appendingPathComponent("image", isDirectory: false)
    }

    private func touch(_ url: URL) throws {
        try files.setAttributes([.modificationDate: now()], ofItemAtPath: url.path)
    }

    public func get(_ key: String) throws -> Data? {
        let url = file(key)
        guard files.fileExists(atPath: url.path) else { return nil }
        let data = try Data(contentsOf: url)
        try touch(url)
        return data
    }

    public func put(_ data: Data, for key: String) throws {
        guard data.count <= budget else { try remove(key); return }
        let url = file(key)
        try files.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: url, options: writingOptions)
        try touch(url)
        try evict()
    }

    public func remove(_ key: String) throws { try removeFile(file(key)) }

    private func removeFile(_ url: URL) throws {
        guard files.fileExists(atPath: url.path) else { return }
        try files.removeItem(at: url)
        var parent = url.deletingLastPathComponent()
        while parent.path != directory.path, try files.contentsOfDirectory(atPath: parent.path).isEmpty {
            try files.removeItem(at: parent)
            parent.deleteLastPathComponent()
        }
    }

    public func removeAll() throws {
        guard files.fileExists(atPath: directory.path) else { return }
        for item in try files.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil) {
            try files.removeItem(at: item)
        }
    }

    private func entries() throws -> [(url: URL, bytes: Int, accessed: Date)] {
        let keys: Set<URLResourceKey> = [.isRegularFileKey, .fileSizeKey, .contentModificationDateKey]
        guard files.fileExists(atPath: directory.path) else { return [] }
        var enumerationError: Error?
        let items = files.enumerator(at: directory, includingPropertiesForKeys: Array(keys), errorHandler: { _, error in
            enumerationError = error
            return false
        })
        var entries: [(URL, Int, Date)] = []
        while let url = items?.nextObject() as? URL {
            let values = try url.resourceValues(forKeys: keys)
            if values.isRegularFile == true {
                entries.append((url, values.fileSize ?? 0, values.contentModificationDate ?? .distantPast))
            }
        }
        if let enumerationError { throw enumerationError }
        return entries
    }

    public func size() throws -> Int { try entries().reduce(0) { $0 + $1.bytes } }

    public func evict() throws {
        let entries = try entries().sorted { ($0.accessed, $0.url.path) < ($1.accessed, $1.url.path) }
        var bytes = entries.reduce(0) { $0 + $1.bytes }
        for entry in entries where bytes > budget {
            try removeFile(entry.url)
            bytes -= entry.bytes
        }
    }
}

public actor ImagePipeline {
    public enum Result: Equatable, Sendable { case image(Data), noThumbnail, withheld }
    private struct Item { let data: Data; var access: Int }
    private let store: any ImageStore
    private let budget: Int
    private let now: @Sendable () -> Date
    private var access = 0
    private var bytes = 0
    private var memory: [String: Item] = [:]
    private var missing: [String: Date] = [:]
    private var flights: [String: Task<Result, Error>] = [:]
    private var generation = 0
    private var paused = false

    public init(store: any ImageStore, memoryBudget: Int = 32_000_000, now: @escaping @Sendable () -> Date = { Date() }) {
        self.store = store
        budget = max(0, memoryBudget)
        self.now = now
    }

    public func image(_ ref: MediaRef, size: MediaSize, client: MiroirClient) async throws -> Result {
        try Task.checkCancellation()
        guard !paused else { throw CancellationError() }
        if ref.state == .withheld { return .withheld }
        guard let connection = ref.connection else { return .noThumbnail }
        let key = [connection, ref.kind, ref.key, size.rawValue].map { "\($0.utf8.count):\($0)" }.joined()
        let thumbnail = size == .small360 || size == .large1280
        if thumbnail {
            if let item = memory[key] {
                access += 1
                memory[key]?.access = access
                return .image(item.data)
            }
            if let deadline = missing[key], deadline > now() { return .noThumbnail }
            if let data = try? store.get(key) {
                remember(data, key: key)
                return .image(data)
            }
        }
        let task: Task<Result, Error>
        if let existing = flights[key] { task = existing }
        else {
            let epoch = generation
            task = Task {
                defer { if epoch == generation { flights[key] = nil } }
                do {
                    let data = try await client.media(ref, size: size)
                    try Task.checkCancellation()
                    guard epoch == generation else { throw CancellationError() }
                    if thumbnail {
                        try? store.put(data, for: key)
                        remember(data, key: key)
                    }
                    return .image(data)
                } catch MiroirError.notFound where thumbnail {
                    try Task.checkCancellation()
                    guard epoch == generation else { throw CancellationError() }
                    let instant = now()
                    missing = missing.filter { $0.value > instant }
                    missing[key] = instant.addingTimeInterval(30)
                    return .noThumbnail
                }
            }
            flights[key] = task
        }
        let result = try await task.value
        try Task.checkCancellation()
        return result
    }

    private func remember(_ data: Data, key: String) {
        guard data.count <= budget, !data.isEmpty else { return }
        access += 1
        if let old = memory.updateValue(Item(data: data, access: access), forKey: key) { bytes -= old.data.count }
        bytes += data.count
        while bytes > budget, let oldest = memory.min(by: { $0.value.access < $1.value.access }) {
            bytes -= oldest.value.data.count
            memory.removeValue(forKey: oldest.key)
        }
    }

    public func clear() throws {
        generation += 1
        for task in flights.values { task.cancel() }
        flights.removeAll()
        memory.removeAll()
        missing.removeAll()
        bytes = 0
        try store.removeAll()
    }

    func suspendAndClear() throws {
        paused = true
        do { try clear() }
        catch { paused = false; throw error }
    }

    func resume() { paused = false }
}
