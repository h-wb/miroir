import Foundation
import MiroirKit
import Observation

public enum TimelineLane: String, CaseIterable, Hashable, Sendable {
    case screen, browser, messages
    public var title: String {
        switch self {
        case .screen: "Screen"
        case .browser: "Browser visits"
        case .messages: "Messages"
        }
    }
}

public struct TimelineCalendar: Sendable {
    public let calendar: Calendar
    public init(timezone: String = "UTC") {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: timezone) ?? .gmt
        self.calendar = calendar
    }

    public func day(at date: Date) -> Day? {
        let parts = calendar.dateComponents([.year, .month, .day], from: date)
        guard let year = parts.year, let month = parts.month, let day = parts.day else { return nil }
        return Day(String(format: "%04d-%02d-%02d", year, month, day))
    }

    public func date(for day: Day) -> Date? {
        let parts = day.description.split(separator: "-").compactMap { Int($0) }
        return calendar.date(from: DateComponents(year: parts[0], month: parts[1], day: parts[2]))
    }

    public func offset(_ value: Int, component: Calendar.Component = .day, from day: Day) -> Day? {
        guard let date = date(for: day), let shifted = calendar.date(byAdding: component, value: value, to: date) else { return nil }
        return self.day(at: shifted)
    }
}

public extension MediaRef.State {
    var displayMessage: String? {
        switch self {
        case .unknown, .unrecognized: "Image state not known yet"
        case .stored: "No thumbnail yet (original stored)"
        case .withheld: "Withheld"
        case .thumbnails: nil
        }
    }
}

@MainActor @Observable public final class DayModel {
    public struct CalendarDay: Identifiable, Sendable {
        public let id: Day
        public let number: String
        public let shade: Int
    }
    public struct LaneMark: Sendable {
        public let x: Double
        public let width: Double
        public let colour: String?
    }
    public private(set) var day: Day?
    public private(set) var index: ScreenIndex?
    public private(set) var events: [Event] = []
    public private(set) var lanes: [TimelineLane] = []
    public private(set) var availableLanes: [TimelineLane] = []
    public private(set) var position = 0
    public private(set) var isScrubbing = false
    public var detailKey: String?
    public private(set) var image: ImagePipeline.Result?
    public private(set) var error: String?
    public private(set) var imageError: String?
    public private(set) var calendarError: String?
    public private(set) var loading = false
    public private(set) var calendar = TimelineCalendar()
    public private(set) var month: Date?
    public private(set) var calendarDays: [CalendarDay] = []
    public private(set) var calendarLeadingSpaces = 0
    private let client: MiroirClient
    private let images: ImagePipeline
    private let clock: any FeatureClock
    private var request = 0
    private var monthRequest = 0
    @ObservationIgnored private var settled: Task<Void, Never>?
    @ObservationIgnored private var preview: Task<Void, Never>?
    private var imageRequest = 0
    private var lastPreview: TimeInterval?

    public init(client: MiroirClient, images: ImagePipeline, clock: any FeatureClock = SystemFeatureClock()) {
        self.client = client
        self.images = images
        self.clock = clock
    }

    public var frameCount: Int {
        guard let index else { return 0 }
        return max(0, min(index.count, index.frames.t.count, index.frames.app.count,
                          index.frames.key.count, index.frames.media.count))
    }
    public var frame: ScreenIndex.IndexedFrame? { index?.frame(at: position) }
    public var appID: String? { frame?.app?.bundleId }
    public var media: MediaRef? { media(at: position) }
    public var nearby: [Event] {
        guard let frame else { return [] }
        return events.filter { abs($0.startedAt.timeIntervalSince(frame.at)) <= 900 }
    }

    public func open(_ destination: Router.DayDestination? = nil, now: Date = Date()) async {
        request += 1
        let id = request
        loading = true
        error = nil
        defer { if id == request { loading = false } }
        do {
            let target: Day?
            switch destination {
            case .frame(let key, let day):
                if let day { target = day }
                else { target = try await client.frame(key).day }
            case .time(let date):
                if day == nil {
                    let health = try await client.health()
                    guard id == request, !Task.isCancelled else { return }
                    calendar = TimelineCalendar(timezone: health.timezone ?? "UTC")
                }
                target = calendar.day(at: date)
            case nil:
                let health = try await client.health()
                guard id == request, !Task.isCancelled else { return }
                calendar = TimelineCalendar(timezone: health.timezone ?? "UTC")
                guard let today = calendar.day(at: now), let from = calendar.offset(-399, from: today) else { return }
                let days = try await client.days(from: from, to: today)
                guard id == request, !Task.isCancelled else { return }
                updateAvailableLanes(days)
                target = days.days.last?.day ?? today
            }
            guard let target, id == request, !Task.isCancelled else { return }
            await load(target, destination: destination)
        } catch { if id == request { self.error = viewMessage(error) } }
    }

    public func stepDay(_ delta: Int) async {
        guard let day, let target = calendar.offset(delta, from: day) else { return }
        await load(target)
    }

    public func load(_ target: Day, destination: Router.DayDestination? = nil) async {
        request += 1
        let id = request
        loading = true
        error = nil
        imageError = nil
        settled?.cancel()
        preview?.cancel()
        imageRequest += 1
        day = target
        index = nil
        events = []
        lanes = []
        position = 0
        isScrubbing = false
        image = nil
        lastPreview = nil
        defer { if id == request { loading = false } }
        do {
            async let counts = client.days(from: target, to: target)
            async let screen = client.screen(target)
            let (days, index) = try await (counts, screen)
            guard id == request, !Task.isCancelled else { return }
            calendar = TimelineCalendar(timezone: days.timezone)
            updateAvailableLanes(days)
            lanes = TimelineLane.allCases.filter { days.days.first(where: { $0.day == target })?.lanes[$0.rawValue] != nil }
            self.index = index
            switch destination {
            case .frame(let key, _): position = index.frames.key.prefix(frameCount).firstIndex(of: key) ?? 0
            case .time(let date): position = nearestFrame(at: date) ?? 0
            case nil: break
            }
            scheduleImages(scrubbing: false)
            let sources = lanes.filter { $0 != .screen }.map(\.rawValue)
            guard !sources.isEmpty else { return }
            var cursor: String?
            var seen: Set<String> = []
            repeat {
                let page = try await client.events(from: .day(target), to: .day(target), sources: sources,
                                                   limit: 500, after: cursor)
                guard id == request, !Task.isCancelled else { return }
                events.append(contentsOf: page.events)
                cursor = page.next.flatMap { seen.insert($0).inserted ? $0 : nil }
            } while cursor != nil
            events.sort { $0.startedAt < $1.startedAt }
        } catch { if id == request { self.error = viewMessage(error) } }
    }

    private func updateAvailableLanes(_ days: Days) {
        let reported = Set(days.days.flatMap { $0.lanes.keys })
        availableLanes = TimelineLane.allCases.filter { reported.contains($0.rawValue) || availableLanes.contains($0) }
    }

    public func showMonth(offset: Int = 0) async {
        let cal = calendar.calendar
        let base = (offset != 0 ? month : nil) ?? day.flatMap(calendar.date(for:)) ?? Date()
        guard let shifted = cal.date(byAdding: .month, value: offset, to: base),
              let interval = cal.dateInterval(of: .month, for: shifted),
              let last = cal.date(byAdding: .day, value: -1, to: interval.end),
              let from = calendar.day(at: interval.start), let to = calendar.day(at: last) else { return }
        monthRequest += 1
        let id = monthRequest
        month = interval.start
        calendarError = nil
        calendarLeadingSpaces = (cal.component(.weekday, from: interval.start) - cal.firstWeekday + 7) % 7
        var dates: [Day] = []
        var next: Day? = from
        while let date = next, date <= to {
            dates.append(date)
            next = calendar.offset(1, from: date)
        }
        calendarDays = dates.map { CalendarDay(id: $0, number: String($0.description.suffix(2)), shade: 0) }
        do {
            let response = try await client.days(from: from, to: to)
            guard id == monthRequest, !Task.isCancelled else { return }
            updateAvailableLanes(response)
            let totals = response.days.reduce(into: [Day: Int]()) { result, entry in
                result[entry.day] = entry.lanes.reduce(0) { total, lane in
                    total + max(0, lane.key == "screen" ? (lane.value.frames ?? 0) : lane.value.events)
                }
            }
            let peak = max(totals.values.max() ?? 0, 1)
            calendarDays = dates.enumerated().map { offset, date in
                let count = totals[date, default: 0]
                let shade = count == 0 ? 0 : min(4, Int(ceil(4 * Double(count) / Double(peak))))
                return CalendarDay(id: date, number: String(offset + 1), shade: shade)
            }
        } catch { if id == monthRequest { calendarError = viewMessage(error) } }
    }

    public func x(at time: Date, width: Double) -> Double {
        guard let index, width > 0, index.end > index.start else { return 0 }
        return min(1, max(0, time.timeIntervalSince(index.start) / index.end.timeIntervalSince(index.start))) * width
    }

    public func nearestFrame(x: Double, width: Double) -> Int? {
        guard let index, width > 0, x.isFinite else { return nil }
        return nearestFrame(at: index.start.addingTimeInterval(min(1, max(0, x / width)) * index.end.timeIntervalSince(index.start)))
    }

    public func marks(for lane: TimelineLane, width: Double) -> [LaneMark] {
        guard let index else { return [] }
        if lane == .screen {
            return (0..<frameCount).compactMap { i in
                guard let frame = index.frame(at: i) else { return nil }
                let start = x(at: frame.at, width: width)
                let end = index.frame(at: i + 1).map { x(at: $0.at, width: width) } ?? start + 2
                return LaneMark(x: start, width: max(1, end - start), colour: frame.app?.colour)
            }
        }
        return events.filter { $0.source == lane.rawValue }.map {
            LaneMark(x: x(at: $0.startedAt, width: width), width: 2, colour: nil)
        }
    }

    public func messageNear(x: Double, width: Double) -> Event.MessagePayload? {
        guard width > 0 else { return nil }
        return events.filter { $0.source == TimelineLane.messages.rawValue && $0.message != nil }
            .map { (distance: abs(self.x(at: $0.startedAt, width: width) - x), event: $0) }
            .filter { $0.distance <= 8 }.min { $0.distance < $1.distance }?.event.message
    }

    public func nearestFrame(at date: Date) -> Int? {
        guard let index, frameCount > 0 else { return nil }
        let seconds = date.timeIntervalSince(index.start)
        var low = 0, high = frameCount - 1
        while low < high {
            let middle = (low + high) / 2
            if Double(index.frames.t[middle]) < seconds { low = middle + 1 } else { high = middle }
        }
        if low > 0, abs(Double(index.frames.t[low - 1]) - seconds) <= abs(Double(index.frames.t[low]) - seconds) { return low - 1 }
        return low
    }

    public func scrub(to value: Int) {
        guard frameCount > 0 else { return }
        let target = min(frameCount - 1, max(0, value))
        guard target != position else { return }
        position = target
        scheduleImages(scrubbing: true)
    }

    public func stepFrame(_ offset: Int) { scrub(to: position + offset) }

    private func media(at position: Int) -> MediaRef? {
        guard let index, let frame = index.frame(at: position) else { return nil }
        let state: MediaRef.State = switch frame.media {
        case .unknown, .unrecognized: .unknown
        case .thumbnails: .thumbnails
        case .stored: .stored
        case .withheld: .withheld
        }
        return MediaRef(connection: index.connection, kind: index.mediaKind, key: frame.key, state: state)
    }

    private func scheduleImages(scrubbing: Bool) {
        isScrubbing = scrubbing
        preview?.cancel()
        settled?.cancel()
        imageRequest += 1
        let id = imageRequest
        image = nil
        imageError = nil
        if scrubbing, clock.now - (lastPreview ?? -.infinity) >= 0.1, media?.state == .thumbnails {
            lastPreview = clock.now
            preview = Task { [weak self] in await self?.loadImage(.small360, request: id) }
        }
        settled = Task { [weak self, clock] in
            do { try await clock.sleep(for: .milliseconds(250)) } catch { return }
            await self?.settle(request: id)
        }
    }

    private func loadImage(_ size: MediaSize, request id: Int) async {
        guard id == imageRequest, let media, media.state == .thumbnails else { return }
        do {
            let result = try await images.image(media, size: size, client: client)
            guard id == imageRequest, !Task.isCancelled else { return }
            image = result
        } catch { if id == imageRequest { imageError = viewMessage(error) } }
    }

    private func settle(request id: Int) async {
        guard id == imageRequest, !Task.isCancelled else { return }
        isScrubbing = false
        preview?.cancel()
        imageError = nil
        await loadImage(.large1280, request: id)
        guard id == imageRequest, !Task.isCancelled else { return }
        let neighbours = [-2, -1, 1, 2].compactMap { media(at: position + $0) }.filter { $0.state == .thumbnails }
        await withTaskGroup(of: Void.self) { group in
            for ref in neighbours {
                group.addTask { [images, client] in _ = try? await images.image(ref, size: .large1280, client: client) }
            }
        }
    }
}

@MainActor @Observable public final class FrameDetailModel {
    public private(set) var frame: Frame?
    public private(set) var error: String?
    public private(set) var loading = false
    private let client: MiroirClient

    public init(client: MiroirClient) { self.client = client }

    public func load(_ key: String) async {
        guard !loading else { return }
        loading = true
        error = nil
        frame = nil
        defer { loading = false }
        do {
            let result = try await client.frame(key)
            try Task.checkCancellation()
            frame = result
        } catch { self.error = viewMessage(error) }
    }
}
