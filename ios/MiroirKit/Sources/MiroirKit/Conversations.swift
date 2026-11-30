import Foundation

public struct ConversationsPage: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let conversations: [ConversationSummary]
    public let next: String?
}

public struct ConversationSummary: Decodable, Equatable, Sendable {
    public let conversationId: String
    public let displayName: String
    public let isGroup: Bool
    public let participantCount: Int
    public let lastMessageAt: Date?
    public let messageCount: Int
    public let preview: String?
    public let previewFromMe: Bool?
}

public struct Conversation: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let summary: ConversationSummary
    public let title: String?
    public let firstMessageAt: Date?
    public let participants: [Person]
    public let undated: Int

    private enum CodingKeys: String, CodingKey {
        case analysis, timezone, warning, title, firstMessageAt, participants, undated
    }

    public init(from decoder: Decoder) throws {
        summary = try ConversationSummary(from: decoder)
        let fields = try decoder.container(keyedBy: CodingKeys.self)
        analysis = try fields.decode(String.self, forKey: .analysis)
        timezone = try fields.decode(String.self, forKey: .timezone)
        warning = try fields.decodeIfPresent(String.self, forKey: .warning)
        title = try fields.decodeIfPresent(String.self, forKey: .title)
        firstMessageAt = try fields.decodeIfPresent(Date.self, forKey: .firstMessageAt)
        participants = try fields.decode([Person].self, forKey: .participants)
        undated = try fields.decode(Int.self, forKey: .undated)
    }
}

public struct Person: Decodable, Equatable, Sendable {
    public let handle: String
    public let displayName: String?
}

public struct MessagesPage: Decodable, Equatable, Sendable {
    public let analysis: String
    public let timezone: String
    public let warning: String?
    public let conversationId: String
    public let messages: [Message]
    public let before: String?
    public let after: String?
}

public struct Message: Decodable, Equatable, Sendable {
    public let guid: String
    public let sentAt: Date
    public let day: Day?
    public let fromMe: Bool
    public let sender: Person?
    public let service: String?
    public let text: String?
    public let textTruncated: Bool
    public let textUnreadable: Bool
    public let edited: Bool
    public let editedAt: Date?
    public let unsent: Bool
    public let audio: Bool
    public let replyTo: String?
    public let attachments: [Attachment]
    public let reactions: [Reaction]
}

public struct Attachment: Decodable, Equatable, Sendable {
    public let guid: String?
    public let kind: String?
    public let mimeType: String?
    public let bytes: Int?
    public let transferName: String?
    public let media: MediaRef?
}

public struct Reaction: Decodable, Equatable, Sendable {
    public let kind: String?
    public let fromMe: Bool
    public let sender: String?
    public let part: Int?
    public let at: Date?
}
