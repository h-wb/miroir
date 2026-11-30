import Foundation

public struct Health: Decodable, Equatable, Sendable {
    public let analysis: String?
    public let timezone: String?
    public let warning: String?
    public let configured: Bool
    public let ready: Bool
    public let message: String
    public let readOnly: Bool?
    public let statementTimeout: String?
}

public struct Days: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let from: Day
    public let to: Day
    public let days: [Entry]

    public struct Counts: Decodable, Equatable, Sendable {
        public let events: Int
        public let frames: Int?
    }

    public struct Entry: Decodable, Equatable, Sendable {
        public let day: Day
        public let lanes: [String: Counts]

        public init(from decoder: Decoder) throws {
            let value = try decoder.singleValueContainer()
            // A single-value dictionary preserves lane names, including underscores.
            var fields = try value.decode([String: Field].self)
            guard case .day(let date) = fields.removeValue(forKey: "day") else {
                throw DecodingError.dataCorruptedError(in: value, debugDescription: "Expected a day")
            }
            day = date
            lanes = try fields.mapValues { field in
                guard case .counts(let counts) = field else {
                    throw DecodingError.dataCorruptedError(in: value, debugDescription: "Expected lane counts")
                }
                return counts
            }
        }

        private enum Field: Decodable {
            case day(Day), counts(Counts)

            init(from decoder: Decoder) throws {
                let value = try decoder.singleValueContainer()
                if let day = try? value.decode(Day.self) { self = .day(day) }
                else { self = .counts(try value.decode(Counts.self)) }
            }
        }
    }
}

public struct App: Decodable, Equatable, Sendable {
    public let bundleId: String
    public let name: String
    public let colour: String?
}

public enum ScreenMediaState: Decodable, Equatable, Sendable {
    case unknown, thumbnails, stored, withheld, unrecognized(Int)

    public init(from decoder: Decoder) throws {
        switch try decoder.singleValueContainer().decode(Int.self) {
        case 0: self = .unknown
        case 1: self = .thumbnails
        case 2: self = .stored
        case 3: self = .withheld
        case let code: self = .unrecognized(code)
        }
    }
}

public struct ScreenIndex: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let day: Day
    public let start: Date
    public let end: Date
    public let connection: String?
    public let mediaKind: String
    public let count: Int
    public let truncated: Bool
    public let apps: [App]
    public let frames: Columns

    public struct Columns: Decodable, Equatable, Sendable {
        public let t: [Int]
        public let app: [Int?]
        public let key: [String]
        public let media: [ScreenMediaState]
    }

    public struct IndexedFrame: Equatable, Sendable {
        public let at: Date
        public let app: App?
        public let key: String
        public let media: ScreenMediaState
    }

    public func frame(at index: Int) -> IndexedFrame? {
        guard (0..<max(count, 0)).contains(index), frames.t.indices.contains(index),
              frames.app.indices.contains(index), frames.key.indices.contains(index),
              frames.media.indices.contains(index) else { return nil }
        let app = frames.app[index].flatMap { apps.indices.contains($0) ? apps[$0] : nil }
        return IndexedFrame(at: start.addingTimeInterval(Double(frames.t[index])), app: app,
                            key: frames.key[index], media: frames.media[index])
    }
}

public struct MediaRef: Decodable, Equatable, Sendable {
    public let connection: String?
    public let kind: String
    public let key: String
    public let state: State
    public let status: String?

    public init(connection: String?, kind: String, key: String, state: State, status: String? = nil) {
        self.connection = connection
        self.kind = kind
        self.key = key
        self.state = state
        self.status = status
    }

    public enum State: Decodable, Equatable, Sendable {
        case unknown, thumbnails, stored, withheld, unrecognized(String)

        public init(from decoder: Decoder) throws {
            switch try decoder.singleValueContainer().decode(String.self) {
            case "unknown": self = .unknown
            case "thumbnails": self = .thumbnails
            case "stored": self = .stored
            case "withheld": self = .withheld
            case let state: self = .unrecognized(state)
            }
        }
    }
}

public struct Frame: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let key: String
    public let capturedAt: Date
    public let day: Day
    public let t: Int
    public let app: App?
    public let text: String?
    public let textTruncated: Bool
    public let withheld: String?
    public let masked: Int?
    public let media: MediaRef
}

public struct EventsPage: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let events: [Event]
    public let next: String?
}

public struct Event: Decodable, Equatable, Sendable {
    public let source: String
    public let eventId: String
    public let startedAt: Date
    public let endedAt: Date?
    public let kind: String
    public let title: String?
    public let body: String?
    public let group: String?
    public let payload: JSONValue
    public let media: MediaRef?

    public struct AppSession: Decodable, Equatable, Sendable {
        public let bundleId: String?
        public let frames: Int
        public let lastFrame: String
    }

    public struct Visit: Decodable, Equatable, Sendable {
        public let fromVisitId: Int?
        public let placeId: Int?
        public let visitId: Int?
        public let visitType: Int?
    }

    public struct MessagePayload: Decodable, Equatable, Sendable {
        public let guid: String
        public let conversation: String
        public let displayName: String?
        public let sender: String?
        public let fromMe: Bool
        public let service: String?
        public let attachments: Int
        public let reactions: Int
        public let edited: Bool
        public let unsent: Bool
        public let audio: Bool
        public let replyTo: String?
    }

    public var appSession: AppSession? { typedPayload("app_session") }
    public var visit: Visit? { typedPayload("visit") }
    public var message: MessagePayload? { typedPayload("message") }

    private func typedPayload<T: Decodable>(_ expectedKind: String) -> T? {
        guard kind == expectedKind, let data = try? JSONEncoder().encode(payload) else { return nil }
        return try? MiroirJSON.decoder().decode(T.self, from: data)
    }
}
