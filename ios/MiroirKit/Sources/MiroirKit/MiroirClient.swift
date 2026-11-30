import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

public enum TimelineInstant: Equatable, Sendable {
    case day(Day), date(Date)

    fileprivate var queryValue: String {
        switch self {
        case .day(let day): day.description
        case .date(let date): date.formatted(Date.ISO8601FormatStyle(includingFractionalSeconds: true))
        }
    }
}

public enum MessagePage: Equatable, Sendable {
    case latest, before(String), after(String), around(String), at(TimelineInstant)

    public static func at(_ day: Day) -> Self { .at(.day(day)) }
    public static func at(_ date: Date) -> Self { .at(.date(date)) }

    fileprivate var parameter: URLQueryItem? {
        switch self {
        case .latest: nil
        case .before(let cursor): URLQueryItem(name: "before", value: cursor)
        case .after(let cursor): URLQueryItem(name: "after", value: cursor)
        case .around(let guid): URLQueryItem(name: "around", value: guid)
        case .at(let time): URLQueryItem(name: "at", value: time.queryValue)
        }
    }
}

public enum MediaSize: String, Sendable {
    case small360 = "360", large1280 = "1280", original, link
}

public struct MiroirClient: Sendable {
    private let http: HTTP
    private let tokens: AccessTokens

    public init(baseURL: URL, credential: String, transport: any HTTPTransport = URLSessionTransport(),
                now: @escaping @Sendable () -> Date = { Date() }) {
        let http = HTTP(baseURL: baseURL, transport: transport)
        self.http = http
        tokens = AccessTokens(now: now) {
            var request = URLRequest(url: try http.url(["api", "auth", "token"]))
            request.httpMethod = "POST"
            let started = now()
            let (data, response) = try await http.send(request, bearer: credential)
            let answer = try HTTP.decode(TokenAnswer.self, HTTP.checked(data, response))
            return (answer.accessToken, started.addingTimeInterval(Double(answer.expiresIn)))
        }
    }

    /// Verify the credential independently of timeline readiness.
    public func validateCredential() async throws { _ = try await tokens.current() }

    public func health() async throws -> Health { try await get(["health"]) }

    public func days(from: Day, to: Day) async throws -> Days {
        try await get(["days"], query: items(("from", from.description), ("to", to.description)))
    }

    public func screen(_ day: Day) async throws -> ScreenIndex { try await get(["screen", day.description]) }

    public func frame(_ key: String) async throws -> Frame {
        try await get(["frames"] + key.components(separatedBy: "/"))
    }

    public func events(from: TimelineInstant, to: TimelineInstant, sources: [String]? = nil,
                       limit: Int? = nil, after: String? = nil) async throws -> EventsPage {
        try await get(["events"], query: items(("from", from.queryValue), ("to", to.queryValue),
                      ("source", sources?.joined(separator: ",")), ("limit", limit.map(String.init)), ("after", after)))
    }

    public func conversations(limit: Int? = nil, after: String? = nil) async throws -> ConversationsPage {
        try await get(["conversations"], query: items(("limit", limit.map(String.init)), ("after", after)))
    }

    public func conversation(_ id: String) async throws -> Conversation { try await get(["conversations", id]) }

    public func messages(_ id: String, page: MessagePage = .latest, limit: Int? = nil) async throws -> MessagesPage {
        var query = items(("limit", limit.map(String.init)))
        if let parameter = page.parameter { query.append(parameter) }
        return try await get(["conversations", id, "messages"], query: query)
    }

    public func search(_ query: SearchQuery) async throws -> SearchResults {
        let words = query.q.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !words.isEmpty, query.q.unicodeScalars.count <= 200 else {
            throw MiroirError.badRequest("Search needs 1-200 characters")
        }
        var request = URLRequest(url: try timelineURL(["search"]))
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(query)
        return try HTTP.decode(SearchResults.self, await authorized(request))
    }

    public func mediaURL(_ ref: MediaRef, size: MediaSize) throws -> URL {
        guard let connection = ref.connection else { throw MiroirError.badRequest("Media has no connection") }
        return try http.url(["media", connection, ref.kind] + ref.key.components(separatedBy: "/"),
                            query: size == .link ? [] : items(("size", size.rawValue)))
    }

    public func media(_ ref: MediaRef, size: MediaSize) async throws -> Data {
        try await authorized(URLRequest(url: mediaURL(ref, size: size)))
    }

    private func items(_ pairs: (String, String?)...) -> [URLQueryItem] {
        pairs.compactMap { name, value in value.map { URLQueryItem(name: name, value: $0) } }
    }

    private func timelineURL(_ path: [String], query: [URLQueryItem] = []) throws -> URL {
        try http.url(["api", "timeline"] + path, query: query)
    }

    private func get<T: Decodable>(_ path: [String], query: [URLQueryItem] = []) async throws -> T {
        let request = URLRequest(url: try timelineURL(path, query: query))
        return try HTTP.decode(T.self, await authorized(request))
    }

    private func authorized(_ request: URLRequest) async throws -> Data {
        let token = try await tokens.current()
        let (data, response) = try await http.send(request, bearer: token.secret)
        if response.statusCode == 401,
           (try? MiroirJSON.decoder().decode(ErrorAnswer.self, from: data))?.error == "expired" {
            await tokens.invalidate(token)
            let fresh = try await tokens.current()
            let (retried, retryResponse) = try await http.send(request, bearer: fresh.secret)
            if retryResponse.statusCode == 401,
               (try? MiroirJSON.decoder().decode(ErrorAnswer.self, from: retried))?.error == "expired" {
                await tokens.invalidate(fresh)
            }
            return try HTTP.checked(retried, retryResponse)
        }
        return try HTTP.checked(data, response)
    }
}

private actor AccessTokens {
    struct Token: Sendable {
        let secret: String
        let expiry: Date
        let generation: Int
    }

    let now: @Sendable () -> Date
    let exchange: @Sendable () async throws -> (String, Date)
    var cached: Token?
    var inFlight: Task<Token, Error>?
    var generation = 0

    init(now: @escaping @Sendable () -> Date, exchange: @escaping @Sendable () async throws -> (String, Date)) {
        self.now = now
        self.exchange = exchange
    }

    func current() async throws -> Token {
        try Task.checkCancellation()
        if let cached, cached.expiry.timeIntervalSince(now()) > 60 { return cached }
        if let inFlight { return try await inFlight.value }
        generation += 1
        let id = generation
        let task = Task {
            defer { inFlight = nil }
            do {
                let (secret, expiry) = try await exchange()
                let token = Token(secret: secret, expiry: expiry, generation: id)
                cached = token
                return token
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                if let cached, cached.expiry > now() { return cached }
                throw error
            }
        }
        inFlight = task
        return try await task.value
    }

    func invalidate(_ token: Token) {
        if cached?.generation == token.generation { cached = nil }
    }
}
