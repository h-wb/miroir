import Foundation
import MiroirKit
import MiroirFeatures
import Testing
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

actor FakeTransport: HTTPTransport {
    typealias Handler = @Sendable (URLRequest) async throws -> (Int, Data)
    let handler: Handler
    private(set) var requests: [URLRequest] = []

    init(_ handler: @escaping Handler) { self.handler = handler }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let (status, data) = try await handler(request)
        return (data, HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }

    static func json(_ text: String, status: Int = 200) -> (Int, Data) { (status, Data(text.utf8)) }
    static let token = json(#"{"access_token":"test-access","token_type":"bearer","expires_in":600,"permissions":["timeline:read"]}"#)
    static let meta = #""analysis":"timeline","timezone":"America/Toronto""#
    static let health = json(#"{"configured":true,"ready":true,"message":"Ready","timezone":"America/Toronto"}"#)
    nonisolated var client: MiroirClient {
        MiroirClient(baseURL: URL(string: "https://miroir.example")!, credential: "test-credential", transport: self)
    }
}

struct EmptyStore: ImageStore {
    func get(_ key: String) throws -> Data? { nil }
    func put(_ data: Data, for key: String) throws {}
    func remove(_ key: String) throws {}
    func removeAll() throws {}
    func size() throws -> Int { 0 }
    func evict() throws {}
}

@MainActor final class ManualClock: FeatureClock {
    var now: TimeInterval = 0
    private var waiting: [(TimeInterval, CheckedContinuation<Void, Never>)] = []
    var sleepers: Int { waiting.count }

    func sleep(for duration: Duration) async throws {
        let parts = duration.components
        let end = now + Double(parts.seconds) + Double(parts.attoseconds) / 1e18
        await withCheckedContinuation { waiting.append((end, $0)) }
        try Task.checkCancellation()
    }

    func advance(_ interval: TimeInterval) {
        now += interval
        let ready = waiting.filter { $0.0 <= now }
        waiting.removeAll { $0.0 <= now }
        for (_, continuation) in ready { continuation.resume() }
    }
}

@MainActor func eventually(_ predicate: @MainActor () async -> Bool) async -> Bool {
    for _ in 0..<1000 {
        if await predicate() { return true }
        try? await Task.sleep(for: .milliseconds(1))
    }
    return false
}

func query(_ request: URLRequest, _ name: String) -> String? {
    URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == name }?.value
}
