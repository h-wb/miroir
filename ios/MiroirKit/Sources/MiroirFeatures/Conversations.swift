import Foundation
import MiroirKit
import Observation

@MainActor @Observable public final class ConversationListModel {
    public private(set) var rows: [ConversationSummary] = []
    public private(set) var loading = false
    public private(set) var error: String?
    public private(set) var hasMore = true
    public private(set) var pageRevision = 0
    public private(set) var thread: ThreadModel?
    public private(set) var selection: Router.ThreadDestination?
    private var cursor: String?
    private var seen: Set<String> = []
    private var request = 0
    private let client: MiroirClient

    public init(client: MiroirClient) { self.client = client }

    public func select(_ target: Router.ThreadDestination?) {
        guard selection != target else { return }
        selection = target
        thread = target.map { ThreadModel(id: $0.id, client: client) }
    }

    public func refresh() async {
        cursor = nil
        hasMore = true
        await load(reset: true)
    }

    public func loadMore() async {
        guard !loading, hasMore else { return }
        await load(reset: cursor == nil)
    }

    private func load(reset: Bool) async {
        request += 1
        let id = request
        loading = true
        error = nil
        defer { if id == request { loading = false } }
        do {
            let page = try await client.conversations(limit: 50, after: cursor)
            guard id == request, !Task.isCancelled else { return }
            if reset { rows.removeAll(); seen.removeAll() }
            rows.append(contentsOf: page.conversations.filter { seen.insert($0.conversationId).inserted })
            let previous = cursor
            cursor = page.next
            hasMore = cursor != nil && cursor != previous
            pageRevision += 1
        } catch { if id == request { self.error = viewMessage(error) } }
    }
}

@MainActor @Observable public final class ThreadModel {
    public private(set) var header: Conversation?
    public private(set) var messages: [Message] = []
    public private(set) var error: String?
    public private(set) var notice: String?
    public private(set) var loading = false
    public private(set) var loadingOlder = false
    public private(set) var loadingNewer = false
    public private(set) var targetGUID: String?
    public var scrollGUID: String?
    public private(set) var opened = false
    public var hasOlder: Bool { before != nil }
    public var hasNewer: Bool { after != nil }
    public var calendar: TimelineCalendar { TimelineCalendar(timezone: header?.timezone ?? "UTC") }
    public let id: String
    private var before: String?
    private var after: String?
    private var generation = 0
    private var positions: [String: Int] = [:]
    private let client: MiroirClient

    public init(id: String, client: MiroirClient) { self.id = id; self.client = client }

    public func open(_ target: MessagePage = .latest) async {
        generation += 1
        let epoch = generation
        loading = true
        loadingOlder = false
        loadingNewer = false
        targetGUID = nil
        error = nil
        notice = nil
        defer { if epoch == generation { loading = false } }
        do {
            let header = try await client.conversation(id)
            guard epoch == generation, !Task.isCancelled else { return }
            self.header = header
            let page: MessagesPage
            var missed = false
            do { page = try await client.messages(id, page: target, limit: 80) }
            catch MiroirError.notFound {
                guard case .around = target else { throw MiroirError.notFound("Not found") }
                page = try await client.messages(id, limit: 80)
                missed = true
            }
            guard epoch == generation, !Task.isCancelled else { return }
            messages = []
            merge(page.messages)
            before = page.before
            after = page.after
            switch target {
            case .around(let guid) where !missed: targetGUID = guid
            case .at: targetGUID = messages.first?.guid
            default: targetGUID = messages.last?.guid
            }
            if missed { notice = "That message was not found. Showing the latest messages." }
            scrollGUID = targetGUID
            opened = true
        } catch { if epoch == generation { self.error = viewMessage(error) } }
    }

    public func loadOlder() async { await load(older: true) }
    public func loadNewer() async { await load(older: false) }

    public func startsDay(_ message: Message) -> Bool { previous(message)?.day != message.day || previous(message) == nil }

    public func startsSenderRun(_ message: Message) -> Bool {
        startsDay(message) || previous(message)?.sender?.handle != message.sender?.handle
    }

    public func replyPreview(_ guid: String) -> String? {
        guard let index = positions[guid], !messages[index].unsent else { return nil }
        return messages[index].text?.split(whereSeparator: \.isNewline).first.map(String.init)
    }

    private func previous(_ message: Message) -> Message? {
        guard let index = positions[message.guid], index > 0 else { return nil }
        return messages[index - 1]
    }

    private func load(older: Bool) async {
        guard !loading, let cursor = older ? before : after, !(older ? loadingOlder : loadingNewer) else { return }
        let epoch = generation
        if older { loadingOlder = true } else { loadingNewer = true }
        error = nil
        defer {
            if epoch == generation {
                if older { loadingOlder = false } else { loadingNewer = false }
            }
        }
        do {
            let page = try await client.messages(id, page: older ? .before(cursor) : .after(cursor), limit: 80)
            guard epoch == generation, !Task.isCancelled else { return }
            merge(page.messages)
            if older { before = page.before == cursor ? nil : page.before }
            else { after = page.after == cursor ? nil : page.after }
        } catch { if epoch == generation { self.error = viewMessage(error) } }
    }

    private func merge(_ page: [Message]) {
        var seen: Set<String> = []
        messages = (messages + page).filter { seen.insert($0.guid).inserted }
            .sorted { ($0.sentAt, $0.guid) < ($1.sentAt, $1.guid) }
        positions = Dictionary(uniqueKeysWithValues: messages.enumerated().map { ($0.element.guid, $0.offset) })
    }
}
