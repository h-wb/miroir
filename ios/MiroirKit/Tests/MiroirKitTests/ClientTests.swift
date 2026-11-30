import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import XCTest
@testable import MiroirKit

private let baseURL = URL(string: "https://miroir.example")!
private let day = Day("2026-11-20")!
private let authPath = "/api/auth/token"

private func response(_ status: Int, _ data: Data = Data(), location: String? = nil) -> Reply {
    Reply(status: status, data: data, location: location)
}

private func token(_ number: Int) -> Reply {
    response(200, Data("""
        {"access_token":"access-\(number)","token_type":"Bearer","expires_in":600,"permissions":["timeline:read"]}
        """.utf8))
}

private struct Reply: Sendable {
    let status: Int
    let data: Data
    let location: String?
}

private actor FakeTransport: HTTPTransport {
    private(set) var requests: [URLRequest] = []
    private(set) var exchanges = 0
    let reply: @Sendable (URLRequest, Int) async throws -> Reply

    init(_ reply: @escaping @Sendable (URLRequest, Int) async throws -> Reply) {
        self.reply = reply
    }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let url = try XCTUnwrap(request.url)
        if url.path == authPath { exchanges += 1 }
        let result = try await reply(request, exchanges)
        let headers = result.location.map { ["Location": $0] }
        return (result.data, try XCTUnwrap(HTTPURLResponse(url: url, statusCode: result.status,
                    httpVersion: "HTTP/1.1", headerFields: headers)))
    }
}

private final class Clock: @unchecked Sendable {
    private let lock = NSLock()
    private var date = Date(timeIntervalSince1970: 0)
    func now() -> Date { lock.withLock { date } }
    func advance(_ seconds: TimeInterval) { lock.withLock { date += seconds } }
}

@MainActor
final class ClientTests: XCTestCase {
    func testConcurrentCallsShareExchange() async throws {
        let fake = FakeTransport { request, number in
            if request.url?.path == authPath {
                XCTAssertEqual(request.httpMethod, "POST")
                XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer credential")
                try await Task.sleep(for: .milliseconds(20))
                return token(number)
            }
            XCTAssertEqual(request.value(forHTTPHeaderField: "Authorization"), "Bearer access-1")
            return response(200, try fixtureData("health"))
        }
        let client = makeClient(fake)
        try await withThrowingTaskGroup(of: Health.self) { group in
            for _ in 0..<20 { group.addTask { try await client.health() } }
            for try await health in group { XCTAssertTrue(health.ready) }
        }
        let exchanges = await fake.exchanges
        XCTAssertEqual(exchanges, 1)
    }

    func testRenewsAtSixtySecondsBeforeExpiry() async throws {
        let clock = Clock()
        let fake = FakeTransport { request, number in
            request.url?.path == authPath ? token(number) : response(200, try fixtureData("health"))
        }
        let client = MiroirClient(baseURL: baseURL, credential: "credential", transport: fake, now: clock.now)
        _ = try await client.health()
        clock.advance(539)
        _ = try await client.health()
        clock.advance(1)
        _ = try await client.health()
        let requests = await fake.requests
        XCTAssertEqual(requests.map(bearer), ["Bearer credential", "Bearer access-1", "Bearer access-1",
                                                "Bearer credential", "Bearer access-2"])
    }

    func testFailedRenewalUsesCachedTokenOnlyUntilExpiry() async throws {
        let clock = Clock()
        let fake = FakeTransport { request, number in
            if request.url?.path == authPath { return number == 1 ? token(number) : response(503) }
            return response(200, try fixtureData("health"))
        }
        let client = MiroirClient(baseURL: baseURL, credential: "credential", transport: fake, now: clock.now)
        _ = try await client.health()
        clock.advance(540)
        _ = try await client.health()
        clock.advance(60)
        await expect(.unavailable("Unavailable")) { _ = try await client.health() }
        let requests = await fake.requests
        XCTAssertEqual(requests.map(bearer), ["Bearer credential", "Bearer access-1", "Bearer credential",
                                                "Bearer access-1", "Bearer credential"])
    }

    func testCancellationIsNotATransportError() async throws {
        for cancellation in [URLError(.cancelled) as any Error, CancellationError()] {
            let fake = FakeTransport { request, number in
                if request.url?.path == authPath { return token(number) }
                throw cancellation
            }
            do {
                _ = try await makeClient(fake).health()
                XCTFail("Expected cancellation")
            } catch is CancellationError {
                let sent = await fake.requests
                XCTAssertEqual(sent.count, 2)
            }
        }
    }

    func testExpiredMediaRetriesWithFreshToken() async throws {
        let fake = FakeTransport { request, number in
            if request.url?.path == authPath { return token(number) }
            if number == 1 { return response(401, Data(#"{"error":"expired"}"#.utf8)) }
            return response(200, Data([1, 2]))
        }
        let ref = MediaRef(connection: "screen", kind: "screenshots", key: "a/b.jpg", state: .thumbnails)
        let data = try await makeClient(fake).media(ref, size: .small360)
        XCTAssertEqual(data, Data([1, 2]))
        let sent = await fake.requests
        XCTAssertEqual(sent.map(bearer), ["Bearer credential", "Bearer access-1", "Bearer credential", "Bearer access-2"])
        XCTAssertEqual(sent[1].url, sent[3].url)
        XCTAssertEqual(sent[3].url?.absoluteString, "https://miroir.example/media/screen/screenshots/a/b.jpg?size=360")
    }

    func testExpiredRetriesOnce() async throws {
        for twice in [false, true] {
            let fake = FakeTransport { request, number in
                if request.url?.path == authPath { return token(number) }
                if number == 1 || twice { return response(401, Data(#"{"error":"expired"}"#.utf8)) }
                return response(200, try fixtureData("health"))
            }
            let client = makeClient(fake)
            if twice {
                await expect(.unauthorized) { _ = try await client.health() }
            } else {
                _ = try await client.health()
            }
            let requests = await fake.requests
            XCTAssertEqual(requests.map(bearer), ["Bearer credential", "Bearer access-1",
                                                    "Bearer credential", "Bearer access-2"])
        }
    }

    func testRevokedCredentialDoesNotRetry() async {
        let fake = FakeTransport { _, _ in response(401, Data(#"{"error":"expired"}"#.utf8)) }
        await expect(.unauthorized) { _ = try await makeClient(fake).health() }
        let requests = await fake.requests
        XCTAssertEqual(requests.map { $0.url?.path }, [authPath])
    }

    func testHTTPErrorMappingWithoutRetry() async {
        let cases: [(Int, String?, MiroirError)] = [
            (400, "detail", .badRequest("detail")), (401, "detail", .unauthorized),
            (403, "detail", .forbidden), (404, "detail", .notFound("detail")),
            (503, "detail", .unavailable("detail")), (504, "detail", .timeout("detail")),
            (415, "detail", .server(415, "detail")), (500, nil, .server(500, nil)),
        ]
        for (status, message, error) in cases {
            let fake = FakeTransport { request, number in
                if request.url?.path == authPath { return token(number) }
                let body = message.map { Data("{\"error\":\"\($0)\"}".utf8) } ?? Data()
                return response(status, body)
            }
            await expect(error) { _ = try await makeClient(fake).health() }
            let requests = await fake.requests
            XCTAssertEqual(requests.count, 2)
        }
    }

    func testQueriesAndPaths() async throws {
        let fake = FakeTransport { request, number in
            let path = request.url?.path ?? ""
            if path == authPath { return token(number) }
            let name: String
            if path.hasSuffix("/days") { name = "days" }
            else if path.hasSuffix("/events") { name = "events" }
            else if path.hasSuffix("/messages") { name = "messages_latest" }
            else { name = "frame" }
            return response(200, try fixtureData(name))
        }
        let client = makeClient(fake)
        let time = Date(timeIntervalSince1970: 0.125)
        _ = try await client.days(from: day, to: day)
        _ = try await client.events(from: .date(time), to: .day(day), sources: ["screen", "browser"], limit: 2, after: "a+b&?")
        _ = try await client.frame("one/two words#?%.jpeg")
        for page: MessagePage in [.latest, .before("b+&"), .after("a"), .around("g"), .at(day), .at(time)] {
            _ = try await client.messages("thread", page: page, limit: 5)
        }
        let sent = await fake.requests
        XCTAssertEqual(query(sent[1]), ["from": day.description, "to": day.description])
        XCTAssertEqual(query(sent[2]), ["from": "1970-01-01T00:00:00.125Z", "to": day.description,
                                       "source": "screen,browser", "limit": "2", "after": "a+b&?"])
        XCTAssertTrue(sent[2].url!.absoluteString.contains("a%2Bb%26"))
        XCTAssertEqual(sent[3].url?.absoluteString, "https://miroir.example/api/timeline/frames/one/two%20words%23%3F%25.jpeg")
        let expected = [["limit": "5"], ["limit": "5", "before": "b+&"], ["limit": "5", "after": "a"],
                        ["limit": "5", "around": "g"], ["limit": "5", "at": day.description],
                        ["limit": "5", "at": "1970-01-01T00:00:00.125Z"]]
        XCTAssertEqual(sent.dropFirst(4).map(query), expected)
        XCTAssertTrue(sent.dropFirst(4).allSatisfy { $0.url?.path == "/api/timeline/conversations/thread/messages" })
    }

    func testSearchOnlySendsWordsInJSONBody() async throws {
        let fake = FakeTransport { request, number in
            request.url?.path == authPath ? token(number) : response(200, try fixtureData("search_screen"))
        }
        let client = makeClient(fake)
        for q in ["", "  ", String(repeating: "a", count: 201), " " + String(repeating: "a", count: 200)] {
            await expect(.badRequest("Search needs 1-200 characters")) { _ = try await client.search(.init(q: q)) }
        }
        let beforeSearch = await fake.requests
        XCTAssertTrue(beforeSearch.isEmpty)
        _ = try await client.search(.init(q: "invoice & draft", kind: "screen", app: "bundle", from: day,
                                         to: day, limit: 2, before: "abc"))
        let sent = await fake.requests
        let request = try XCTUnwrap(sent.last)
        XCTAssertEqual(request.httpMethod, "POST")
        XCTAssertEqual(request.url?.absoluteString, "https://miroir.example/api/timeline/search")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Content-Type"), "application/json")
        let body = try JSONSerialization.jsonObject(with: XCTUnwrap(request.httpBody)) as? NSDictionary
        XCTAssertEqual(body, ["q": "invoice & draft", "kind": "screen", "app": "bundle", "from": day.description,
                              "to": day.description, "limit": 2, "before": "abc"] as NSDictionary)
    }

    func testMediaRedirectsUseOriginAndStopAtThree() async throws {
        let ref = MediaRef(connection: "screen", kind: "screenshots", key: "a/b.jpg", state: .stored)
        for extraHop in [false, true] {
            let fake = FakeTransport { request, number in
                switch request.url?.path {
                case authPath: token(number)
                case "/media/screen/screenshots/a/b.jpg": response(302, location: "/same")
                case "/same": response(303, location: "https://media.example/other")
                case "/other": response(307, location: "https://miroir.example:8443/final")
                default: extraHop ? response(308, location: "/excess") : response(200, Data([1, 2]))
                }
            }
            let client = makeClient(fake)
            for (size, value): (MediaSize, String?) in [(.small360, "360"), (.large1280, "1280"), (.original, "original"), (.link, nil)] {
                let url = try client.mediaURL(ref, size: size)
                XCTAssertEqual(URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems?.first?.value, value)
            }
            if extraHop {
                await expect(.transport("Too many redirects")) { _ = try await client.media(ref, size: .link) }
            } else {
                let data = try await client.media(ref, size: .link)
                XCTAssertEqual(data, Data([1, 2]))
            }
            let sent = await fake.requests
            XCTAssertEqual(sent.map(bearer), ["Bearer credential", "Bearer access-1", "Bearer access-1", nil, nil])
        }
    }

    private func makeClient(_ fake: FakeTransport) -> MiroirClient {
        MiroirClient(baseURL: baseURL, credential: "credential", transport: fake)
    }

    private func bearer(_ request: URLRequest) -> String? { request.value(forHTTPHeaderField: "Authorization") }

    private func query(_ request: URLRequest) -> [String: String] {
        let items = request.url.flatMap { URLComponents(url: $0, resolvingAgainstBaseURL: false)?.queryItems } ?? []
        XCTAssertEqual(Set(items.map(\.name)).count, items.count)
        return Dictionary(items.map { ($0.name, $0.value ?? "") }, uniquingKeysWith: { first, _ in first })
    }

    private func expect(_ expected: MiroirError, _ action: () async throws -> Void) async {
        do {
            try await action()
            XCTFail("Expected \(expected)")
        } catch {
            XCTAssertEqual(error as? MiroirError, expected)
        }
    }
}
