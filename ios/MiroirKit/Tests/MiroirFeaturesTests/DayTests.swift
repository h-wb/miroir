import Foundation
import MiroirFeatures
import MiroirKit
import Testing
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

private let day = Day("2026-03-08")!
private let start = Date(timeIntervalSince1970: 1772946000) // Midnight in Toronto before the DST transition.

private func indexJSON(_ day: String) -> String {
    """
    {\(FakeTransport.meta),"day":"\(day)","start":"2026-03-08T00:00:00-05:00","end":"2026-03-09T00:00:00-04:00",
     "connection":"screen","media_kind":"screenshots","count":6,"truncated":false,
     "apps":[{"bundle_id":"example.app","name":"Example"}],
     "frames":{"t":[0,60,120,300,600,1200],"app":[0,0,0,0,0,0],"key":["a","b","c","d","e","f"],"media":[1,1,1,1,1,1]}}
    """
}

private func eventsJSON(next: Bool) -> String {
    let event = next
        ? #"{"source":"browser","event_id":"early","started_at":"2026-03-08T00:10:00-05:00","kind":"visit","payload":{}}"#
        : #"{"source":"browser","event_id":"late","started_at":"2026-03-08T00:50:00-05:00","kind":"visit","payload":{}}"#
    return "{\(FakeTransport.meta),\"events\":[\(event)],\"next\":\(next ? "\"more\"" : "null")}"
}

@Test @MainActor func dayPagesReportedLanesUsesCalendarDaysAndFindsNearby() async throws {
    let transport = FakeTransport { request in
        let path = request.url!.path
        if path == "/api/auth/token" { return FakeTransport.token }
        if path.hasSuffix("/health") { return FakeTransport.health }
        if path.contains("/screen/") { return FakeTransport.json(indexJSON(request.url!.lastPathComponent)) }
        if path.hasSuffix("/events") { return FakeTransport.json(eventsJSON(next: query(request, "after") == nil)) }
        if path.hasSuffix("/days") {
            let from = query(request, "from")!, to = query(request, "to")!
            let rows = #"[{"day":"2026-03-08","screen":{"frames":6,"events":1},"browser":{"events":2}},{"day":"2026-03-09","messages":{"events":1}}]"#
            return FakeTransport.json("{\(FakeTransport.meta),\"from\":\"\(from)\",\"to\":\"\(to)\",\"days\":\(rows)}")
        }
        return (200, Data([1]))
    }
    let model = DayModel(client: transport.client, images: ImagePipeline(store: EmptyStore()))
    await model.open(.time(start + 280))
    #expect(model.day == day)
    #expect(model.position == 3)
    #expect(model.appID == "example.app")
    #expect(model.lanes == [.screen, .browser])
    #expect(model.events.map(\.eventId) == ["early", "late"])
    #expect(model.nearby.map(\.eventId) == ["early"])
    #expect(model.x(at: start + 3600, width: 230) == 10)
    #expect(model.nearestFrame(x: 1.7, width: 230) == 4)
    let calls = await transport.requests.filter { $0.url!.path.hasSuffix("events") }
    #expect(calls.count == 2 && calls.allSatisfy { query($0, "limit") == "500" && query($0, "source") == "browser" })
    await model.showMonth()
    #expect(model.calendarDays.count == 31)
    #expect(model.calendarDays[7].shade == 4 && model.calendarDays[8].shade == 1 && model.calendarDays[9].shade == 0)
    await model.stepDay(1)
    #expect(model.day == Day("2026-03-09"))
    await model.stepDay(-1)
    #expect(model.day == day)
    await model.open(.frame("e", day))
    #expect(model.position == 4)
}

@Test @MainActor func scrubThrottlesSmallImagesAndSettlesWithFourNeighbours() async {
    let transport = FakeTransport { request in
        let path = request.url!.path
        if path == "/api/auth/token" { return FakeTransport.token }
        if path.hasSuffix("/days") {
            return FakeTransport.json("{\(FakeTransport.meta),\"from\":\"\(day)\",\"to\":\"\(day)\",\"days\":[]}")
        }
        if path.hasPrefix("/api/timeline/screen/") { return FakeTransport.json(indexJSON(day.description)) }
        return (200, Data(request.url!.lastPathComponent.utf8))
    }
    let clock = ManualClock()
    let model = DayModel(client: transport.client, images: ImagePipeline(store: EmptyStore()), clock: clock)
    await model.load(day)
    #expect(await eventually { clock.sleepers == 1 })
    model.scrub(to: 1)
    #expect(await eventually { model.image == .image(Data("b".utf8)) && clock.sleepers == 2 })
    clock.advance(0.05)
    model.scrub(to: 2)
    #expect(await eventually { clock.sleepers == 3 })
    #expect(await transport.requests.filter { query($0, "size") == "360" }.count == 1)
    clock.advance(0.06)
    model.scrub(to: 3)
    #expect(await eventually { model.image == .image(Data("d".utf8)) && clock.sleepers == 4 })
    clock.advance(0.24)
    #expect(await transport.requests.filter { query($0, "size") == "1280" }.isEmpty)
    clock.advance(0.02)
    #expect(await eventually { await transport.requests.filter { query($0, "size") == "1280" }.count == 5 })
    let keys = await transport.requests.filter { query($0, "size") == "1280" }.map { $0.url!.lastPathComponent }
    #expect(keys.first == "d" && Set(keys) == Set(["b", "c", "d", "e", "f"]))
}

@Test @MainActor func frameDetailLoadsMaskedTextAndHidesCancellation() async {
    let transport = FakeTransport { request in
        if request.url!.path == "/api/auth/token" { return FakeTransport.token }
        if request.url!.lastPathComponent == "cancel" { throw CancellationError() }
        return FakeTransport.json("""
        {\(FakeTransport.meta),"key":"a","captured_at":"2026-03-08T00:00:00-05:00","day":"\(day)","t":0,
         "text":"masked example","text_truncated":false,"masked":1,
         "media":{"connection":"screen","kind":"screenshots","key":"a","state":"stored"}}
        """)
    }
    let model = FrameDetailModel(client: transport.client)
    await model.load("a")
    #expect(model.frame?.text == "masked example")
    #expect(model.frame?.media.state.displayMessage == "No thumbnail yet (original stored)")
    #expect(MediaRef.State.unknown.displayMessage == "Image state not known yet")
    #expect(MediaRef.State.withheld.displayMessage == "Withheld")
    await model.load("cancel")
    #expect(model.frame == nil && model.error == nil)
}
