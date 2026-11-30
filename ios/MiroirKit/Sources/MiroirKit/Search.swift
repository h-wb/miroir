import Foundation

public struct SearchQuery: Encodable, Equatable, Sendable {
    public let q: String
    public let kind: String?
    public let app: String?
    public let conversation: String?
    public let from: Day?
    public let to: Day?
    public let limit: Int?
    public let before: String?

    public init(q: String, kind: String? = nil, app: String? = nil, conversation: String? = nil,
                from: Day? = nil, to: Day? = nil, limit: Int? = nil, before: String? = nil) {
        self.q = q
        self.kind = kind
        self.app = app
        self.conversation = conversation
        self.from = from
        self.to = to
        self.limit = limit
        self.before = before
    }
}

public enum SearchResults: Decodable, Equatable, Sendable {
    case screen(ScreenSearchPage)
    case browser(BrowserSearchPage)
    case messages(MessageSearchPage)

    private enum CodingKeys: String, CodingKey { case kind }

    public init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        switch try fields.decode(String.self, forKey: .kind) {
        case "screen": self = .screen(try ScreenSearchPage(from: decoder))
        case "messages": self = .messages(try MessageSearchPage(from: decoder))
        default: self = .browser(try BrowserSearchPage(from: decoder))
        }
    }
}

public struct ScreenSearchPage: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let mediaKind: String
    public let momentSeconds: Int
    public let apps: [App]
    public let moments: [ScreenMoment]
    public let next: String?
}

public struct ScreenMoment: Decodable, Equatable, Sendable {
    public let key: String
    public let connection: String?
    public let at: Date
    public let until: Date
    public let day: Day
    public let app: Int?
    public let matches: Int
    public let snippet: Snippet
    public let media: ScreenMediaState
}

public struct BrowserSearchPage: Decodable, Equatable, Sendable {
    public let kind: String
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let visits: [BrowserVisit]
    public let next: String?
}

public struct BrowserVisit: Decodable, Equatable, Sendable {
    public let eventId: String
    public let at: Date
    public let title: String?
    public let url: String?
    public let site: String?
    public let snippet: Snippet
}

public struct MessageSearchPage: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let messages: [MessageMatch]
    public let next: String?
}

public struct MessageMatch: Decodable, Equatable, Sendable {
    public let guid: String
    public let conversationId: String
    public let displayName: String
    public let sentAt: Date
    public let day: Day
    public let fromMe: Bool
    public let sender: String?
    public let snippet: Snippet
}

public struct Snippet: Decodable, Equatable, Sendable {
    public enum Part: Equatable, Sendable { case plain(String), match(String) }
    public let parts: [Part]

    public init(from decoder: Decoder) throws {
        parts = try decoder.singleValueContainer().decode([String].self).enumerated().map {
            $0.offset.isMultiple(of: 2) ? .plain($0.element) : .match($0.element)
        }
    }
}
