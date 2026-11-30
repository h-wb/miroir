import Foundation
import MiroirKit
import Observation

public struct Credential: Codable, Equatable, Sendable {
    public let server: URL
    public let secret: String

    public init(server: URL, secret: String) {
        self.server = server
        self.secret = secret
    }
}

@MainActor public protocol CredentialStorage {
    func load() throws -> Credential?
    func save(_ credential: Credential) throws
    func delete() throws
}

@MainActor public protocol DeviceAuthenticator {
    func authenticate(reason: String) async -> Bool
}

@MainActor public protocol FeatureClock {
    var now: TimeInterval { get }
    func sleep(for duration: Duration) async throws
}

@MainActor public struct SystemFeatureClock: FeatureClock {
    private let start = ContinuousClock.now
    public init() {}
    public var now: TimeInterval {
        let elapsed = start.duration(to: .now).components
        return Double(elapsed.seconds) + Double(elapsed.attoseconds) / 1e18
    }
    public func sleep(for duration: Duration) async throws { try await Task.sleep(for: duration) }
}

public func viewMessage(_ error: Error) -> String? {
    if Task.isCancelled || error is CancellationError { return nil }
    switch error as? MiroirError {
    case .badRequest(let reason), .unavailable(let reason): return reason
    case .unauthorized: return "The credential was not accepted."
    case .forbidden: return "The credential cannot read the timeline."
    case .notFound: return "Not found."
    case .timeout: return "The server took too long to answer."
    case .server: return "The server could not complete the request."
    case .transport: return "Could not reach the server."
    case .decoding: return "The server sent an unexpected answer."
    case nil: return "Could not complete the request."
    }
}

@MainActor @Observable public final class Session {
    public private(set) var server: URL?
    public private(set) var client: MiroirClient?
    public private(set) var busy = false
    public private(set) var error: String?
    private let storage: any CredentialStorage
    private let images: ImagePipeline
    private let transport: any HTTPTransport

    public init(storage: any CredentialStorage, images: ImagePipeline,
                transport: any HTTPTransport = URLSessionTransport()) {
        self.storage = storage
        self.images = images
        self.transport = transport
    }

    public func restore() {
        guard !busy, client == nil else { return }
        do {
            if let stored = try storage.load() {
                let url = try Self.serverURL(stored.server.absoluteString)
                server = url
                client = MiroirClient(baseURL: url, credential: stored.secret, transport: transport)
            }
            error = nil
        } catch { self.error = viewMessage(error) }
    }

    public func connect(server input: String, secret: String) async {
        guard !busy, client == nil else { return }
        busy = true
        error = nil
        defer { busy = false }
        do {
            let url = try Self.serverURL(input)
            let secret = secret.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !secret.isEmpty else { throw MiroirError.badRequest("Enter a timeline credential.") }
            let candidate = MiroirClient(baseURL: url, credential: secret, transport: transport)
            try await candidate.validateCredential()
            do { _ = try await candidate.health() }
            catch MiroirError.unavailable { /* The timeline need not be ready to connect. */ }
            try Task.checkCancellation()
            try await images.clear()
            try Task.checkCancellation()
            try storage.save(Credential(server: url, secret: secret))
            await images.resume()
            server = url
            client = candidate
        } catch { self.error = viewMessage(error) }
    }

    public func clearCache() async {
        guard !busy else { return }
        busy = true
        error = nil
        defer { busy = false }
        do { try await images.clear() }
        catch { self.error = viewMessage(error) }
    }

    public func forget() async {
        guard !busy else { return }
        busy = true
        error = nil
        defer { busy = false }
        do {
            try await images.suspendAndClear()
            do { try storage.delete() }
            catch { await images.resume(); throw error }
            client = nil
            server = nil
        } catch { self.error = viewMessage(error) }
    }

    private static func serverURL(_ text: String) throws -> URL {
        if let parts = URLComponents(string: text.trimmingCharacters(in: .whitespacesAndNewlines)),
           let host = parts.host?.lowercased(), !host.isEmpty,
           parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
           let url = parts.url,
           parts.scheme?.lowercased() == "https" ||
            (parts.scheme?.lowercased() == "http" && ["localhost", "127.0.0.1"].contains(host)) {
            return url
        }
        throw MiroirError.badRequest("Enter an HTTPS server URL.")
    }
}

@MainActor @Observable public final class LockModel {
    public enum Phase { case active, inactive, background }
    public private(set) var enabled: Bool
    public private(set) var isLocked: Bool
    public var isCovered: Bool { phase != .active }
    public private(set) var isAuthenticating = false
    public private(set) var error: String?
    private var phase: Phase = .inactive
    private var generation = 0
    private let authenticator: any DeviceAuthenticator

    public init(authenticator: any DeviceAuthenticator, enabled: Bool = true) {
        self.authenticator = authenticator
        self.enabled = enabled
        isLocked = enabled
    }

    public func changePhase(_ phase: Phase) {
        self.phase = phase
        if phase == .background && enabled {
            generation += 1
            isLocked = true
            error = nil
        }
    }

    public func setEnabled(_ enabled: Bool) {
        generation += 1
        self.enabled = enabled
        isLocked = enabled && phase == .background
        error = nil
    }

    public func unlock() async {
        guard phase == .active, isLocked, !isAuthenticating else { return }
        let attempt = generation
        isAuthenticating = true
        error = nil
        let success = await authenticator.authenticate(reason: "Unlock Miroir")
        isAuthenticating = false
        guard attempt == generation, !Task.isCancelled else { return }
        if success { isLocked = false }
        else { error = "Miroir is still locked." }
    }
}

@MainActor @Observable public final class Router {
    public enum Tab: Hashable { case day, conversations, search }
    public enum DayDestination: Equatable, Sendable {
        case frame(String, Day?)
        case time(Date)
    }
    public struct ThreadDestination: Hashable, Sendable {
        public let id: String
        public let guid: String?
        public init(id: String, guid: String? = nil) { self.id = id; self.guid = guid }
    }

    public var tab: Tab = .day
    public private(set) var day: DayDestination?
    public private(set) var thread: ThreadDestination?
    public private(set) var dayRequest = 0
    public private(set) var threadRequest = 0
    public init() {}

    public func openDay(frame key: String, day: Day? = nil) {
        self.day = .frame(key, day)
        dayRequest += 1
        tab = .day
    }

    public func openDay(at date: Date) {
        day = .time(date)
        dayRequest += 1
        tab = .day
    }

    public func openThread(_ id: String, around guid: String? = nil) {
        thread = ThreadDestination(id: id, guid: guid)
        threadRequest += 1
        tab = .conversations
    }

    public func dayHandled() { day = nil }
    public func threadHandled() { thread = nil }
}
