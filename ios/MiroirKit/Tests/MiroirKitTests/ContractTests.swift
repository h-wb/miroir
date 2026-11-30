import Foundation
import XCTest
@testable import MiroirKit

final class ContractTests: XCTestCase {
    func testFixtureCoverage() throws {
        let directory = try XCTUnwrap(Bundle.module.url(forResource: "Fixtures", withExtension: nil))
        let files = try FileManager.default.contentsOfDirectory(atPath: directory.path)
            .filter { $0.hasSuffix(".json") }.map { String($0.dropLast(5)) }
        XCTAssertEqual(Set(files), Set(fixtures.keys))
        for (name, type) in fixtures {
            _ = try MiroirJSON.decoder().decode(type, from: fixtureData(name))
        }
    }

    private var fixtures: [String: any Decodable.Type] { [
        "health": Health.self, "days": Days.self, "screen": ScreenIndex.self, "frame": Frame.self,
        "events": EventsPage.self, "message_events": EventsPage.self, "conversations": ConversationsPage.self,
        "conversation": Conversation.self, "messages_latest": MessagesPage.self, "messages_around": MessagesPage.self,
        "search_screen": SearchResults.self, "search_browser": SearchResults.self, "search_messages": SearchResults.self,
        "error": ErrorAnswer.self, "auth_token": TokenAnswer.self,
    ] }

    func testFixture_health() throws { XCTAssertTrue(try fixture(Health.self).ready) }
    func testFixture_days() throws { XCTAssertFalse(try fixture(Days.self).days.isEmpty) }

    func testFixture_screen() throws {
        let screen = try fixture(ScreenIndex.self)
        let first = try XCTUnwrap(screen.frame(at: 0))
        XCTAssertEqual(first.at, screen.start)
        XCTAssertEqual(first.app?.name, "Safari")
        XCTAssertEqual(first.media, .thumbnails)
        XCTAssertNil(screen.frame(at: screen.count))
    }

    func testFixture_frame() throws { XCTAssertEqual(try fixture(Frame.self).media.state, .thumbnails) }

    func testFixture_events() throws {
        let events = try fixture(EventsPage.self).events
        XCTAssertEqual(events.compactMap(\.visit).first?.visitId, 7)
        XCTAssertEqual(events.compactMap(\.appSession).first?.frames, 3)
    }

    func testFixture_message_events() throws {
        XCTAssertTrue(try fixture(EventsPage.self).events.compactMap(\.message).contains { $0.attachments > 0 })
    }

    func testFixture_conversations() throws { XCTAssertNotNil(try fixture(ConversationsPage.self).next) }
    func testFixture_conversation() throws { XCTAssertEqual(try fixture(Conversation.self).undated, 1) }

    func testFixture_messages_latest() throws {
        let page = try fixture(MessagesPage.self)
        XCTAssertNotNil(page.before)
        XCTAssertNil(page.after)
    }

    func testFixture_messages_around() throws {
        let page = try fixture(MessagesPage.self)
        XCTAssertFalse(page.messages.isEmpty)
        XCTAssertEqual(page.messages.dropFirst(page.messages.count / 2).first?.guid, "a11")
        XCTAssertFalse(page.messages.flatMap(\.attachments).isEmpty)
        XCTAssertFalse(page.messages.flatMap(\.reactions).isEmpty)
    }

    func testFixture_search_screen() throws {
        guard case .screen(let page) = try fixture(SearchResults.self) else { return XCTFail("Expected screen") }
        XCTAssertFalse(page.apps.isEmpty)
        XCTAssertEqual(page.moments.first?.snippet.parts.prefix(2), [.plain(""), .match("invoice")])
    }

    func testFixture_search_browser() throws {
        guard case .browser(let page) = try fixture(SearchResults.self) else { return XCTFail("Expected browser") }
        XCTAssertFalse(page.visits.isEmpty)
    }

    func testFixture_search_messages() throws {
        guard case .messages(let page) = try fixture(SearchResults.self) else { return XCTFail("Expected messages") }
        XCTAssertFalse(page.messages.isEmpty)
    }

    func testFixture_error() throws { XCTAssertEqual(try fixture(ErrorAnswer.self).error, "Missing parameter: from") }
    func testFixture_auth_token() throws { XCTAssertEqual(try fixture(TokenAnswer.self).permissions, ["timeline:read"]) }

    func testDaysAndOpenValues() throws {
        XCTAssertNil(Day("1900-02-29"))
        XCTAssertNil(Day("0000-01-01"))
        XCTAssertNil(Day("2026-2-01"))
        let leap = try XCTUnwrap(Day("2000-02-29"))
        XCTAssertLessThan(leap, try XCTUnwrap(Day("2000-03-01")))
        XCTAssertEqual(try JSONEncoder().encode(leap), Data(#""2000-02-29""#.utf8))
        let raw = #"{"analysis":"timeline","timezone":"UTC","from":"2000-02-29","to":"2000-02-29","days":[{"day":"2000-02-29","new_lane":{"events":2}}]}"#
        let days = try MiroirJSON.decoder().decode(Days.self, from: Data(raw.utf8))
        XCTAssertEqual(days.days.first?.lanes["new_lane"]?.events, 2)
        XCTAssertEqual(try MiroirJSON.decoder().decode(MediaRef.State.self, from: Data(#""queued""#.utf8)), .unrecognized("queued"))
    }

    func testTimestampOffsetsAndFractions() throws {
        for (text, seconds) in [("2000-01-01T05:30:00+05:30", 0.0),
                                ("1999-12-31T19:00:00.123456-05:00", 0.123456),
                                ("2000-01-01T00:00:00.123456789123Z", 0.123456789123)] {
            let date = try MiroirJSON.decoder().decode(Date.self, from: Data("\"\(text)\"".utf8))
            XCTAssertEqual(date.timeIntervalSince1970 - 946684800, seconds, accuracy: 0.0000001)
        }
    }

    func testNewSearchLaneUsesTheVisitsShape() throws {
        let raw = #"{"analysis":"timeline","timezone":"UTC","kind":"reading_list","visits":[],"next":null}"#
        let result = try MiroirJSON.decoder().decode(SearchResults.self, from: Data(raw.utf8))
        guard case .browser(let page) = result else { return XCTFail("Expected a visits page") }
        XCTAssertEqual(page.kind, "reading_list")
    }

    private func fixture<T: Decodable>(_ type: T.Type, _ function: String = #function) throws -> T {
        let name = String(function.dropFirst("testFixture_".count).dropLast(2))
        return try MiroirJSON.decoder().decode(type, from: fixtureData(name))
    }
}

func fixtureData(_ name: String) throws -> Data {
    let url = try XCTUnwrap(Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures"))
    return try Data(contentsOf: url)
}
