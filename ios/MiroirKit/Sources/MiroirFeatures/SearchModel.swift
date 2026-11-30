import Foundation
import MiroirKit
import Observation

@MainActor @Observable public final class SearchModel {
    public enum Hit: Identifiable, Sendable {
        case screen(ScreenMoment, app: App?)
        case browser(BrowserVisit)
        case message(MessageMatch)

        public var id: String {
            switch self {
            case .screen(let moment, _): moment.key
            case .browser(let visit): visit.eventId
            case .message(let match): match.guid
            }
        }

        public var snippet: Snippet {
            switch self {
            case .screen(let moment, _): moment.snippet
            case .browser(let visit): visit.snippet
            case .message(let match): match.snippet
            }
        }
    }

    public private(set) var kinds: [TimelineLane] = []
    public private(set) var kind: TimelineLane?
    public private(set) var query = ""
    public private(set) var hits: [Hit] = []
    public private(set) var selected: Hit?
    public private(set) var screenMediaKind: String?
    public private(set) var error: String?
    public private(set) var loading = false
    public private(set) var submitted = false
    public var hasMore: Bool { next != nil }
    private var next: String?
    private var generation = 0
    private let client: MiroirClient
    private let clock: any FeatureClock
    @ObservationIgnored private var task: Task<Void, Never>?

    public init(client: MiroirClient, clock: any FeatureClock = SystemFeatureClock()) {
        self.client = client
        self.clock = clock
    }

    public func setKinds(_ available: [TimelineLane]) {
        guard kinds != available else { return }
        kinds = available
        if let kind, available.contains(kind) { return }
        kind = available.first
        restart(debounce: false)
    }

    public func setKind(_ kind: TimelineLane) {
        guard kinds.contains(kind), self.kind != kind else { return }
        self.kind = kind
        restart(debounce: false)
    }

    public func setQuery(_ query: String) {
        guard self.query != query else { return }
        self.query = query
        restart(debounce: true)
    }

    public func submit() { restart(debounce: false) }

    public func loadMore() {
        guard !loading, let next, let kind else { return }
        start(query: cleanQuery, kind: kind, cursor: next, debounce: false)
    }

    public func select(_ hit: Hit) { selected = hit }

    public func thumbnail(for hit: Hit) -> MediaRef? {
        guard case .screen(let moment, _) = hit, let screenMediaKind else { return nil }
        let state: MediaRef.State = switch moment.media {
        case .thumbnails: .thumbnails
        case .stored: .stored
        case .withheld: .withheld
        case .unknown, .unrecognized: .unknown
        }
        return MediaRef(connection: moment.connection, kind: screenMediaKind, key: moment.key, state: state)
    }

    public func open(_ hit: Hit, in router: Router) {
        switch hit {
        case .screen(let moment, _): router.openDay(frame: moment.key, day: moment.day)
        case .message(let match): router.openThread(match.conversationId, around: match.guid)
        case .browser(let visit): router.openDay(at: visit.at)
        }
    }

    private var cleanQuery: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }

    private func restart(debounce: Bool) {
        task?.cancel()
        generation += 1
        hits = []
        selected = nil
        screenMediaKind = nil
        next = nil
        error = nil
        loading = false
        submitted = false
        guard !cleanQuery.isEmpty, let kind else { return }
        start(query: cleanQuery, kind: kind, cursor: nil, debounce: debounce)
    }

    private func start(query: String, kind: TimelineLane, cursor: String?, debounce: Bool) {
        let id = generation
        loading = true
        error = nil
        task = Task { [weak self, client, clock] in
            defer { if let self, id == self.generation { self.loading = false } }
            do {
                if debounce { try await clock.sleep(for: .milliseconds(400)) }
                try Task.checkCancellation()
                let result = try await client.search(SearchQuery(q: query, kind: kind.rawValue, before: cursor))
                guard let self, id == self.generation, !Task.isCancelled else { return }
                self.append(result, previous: cursor)
                self.submitted = true
            } catch {
                if let self, id == self.generation { self.error = viewMessage(error) }
            }
        }
    }

    private func append(_ result: SearchResults, previous: String?) {
        let newHits: [Hit]
        let cursor: String?
        switch result {
        case .screen(let page):
            screenMediaKind = page.mediaKind
            newHits = page.moments.map { moment in
                .screen(moment, app: moment.app.flatMap { page.apps.indices.contains($0) ? page.apps[$0] : nil })
            }
            cursor = page.next
        case .browser(let page):
            newHits = page.visits.map(Hit.browser)
            cursor = page.next
        case .messages(let page):
            newHits = page.messages.map(Hit.message)
            cursor = page.next
        }
        var seen = Set(hits.map(\.id))
        hits.append(contentsOf: newHits.filter { seen.insert($0.id).inserted })
        next = cursor == previous ? nil : cursor
    }
}
