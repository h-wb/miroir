import Foundation
import MiroirFeatures
import MiroirKit
import Testing
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

private func summary(_ id: String) -> String {
    #"{"conversation_id":"\#(id)","display_name":"Example chat","is_group":true,"participant_count":1,"message_count":4}"#
}

@Test @MainActor func conversationListPagesDeduplicatesAndRefreshes() async {
    let transport = FakeTransport { request in
        if request.url!.path == "/api/auth/token" { return FakeTransport.token }
        let paging = query(request, "after") != nil
        let rows = paging ? ["a", "b"].map(summary) : [summary("a")]
        return FakeTransport.json("{\(FakeTransport.meta),\"conversations\":[\(rows.joined(separator: ","))],\"next\":\(paging ? "null" : "\"cursor\"")}")
    }
    let model = ConversationListModel(client: transport.client)
    await model.loadMore()
    #expect(model.rows.map(\.conversationId) == ["a"] && model.hasMore)
    await model.loadMore()
    #expect(model.rows.map(\.conversationId) == ["a", "b"] && !model.hasMore)
    await model.loadMore()
    await model.refresh()
    #expect(model.rows.map(\.conversationId) == ["a"] && model.hasMore)
    let calls = await transport.requests.filter { $0.url!.path.hasSuffix("conversations") }
    #expect(calls.map { query($0, "after") } == [nil, "cursor", nil])
    let target = Router.ThreadDestination(id: "a", guid: "m")
    model.select(target)
    let thread = model.thread
    thread?.scrollGUID = "m"
    model.select(target)
    #expect(model.thread === thread && model.thread?.scrollGUID == "m")
    model.select(nil)
    #expect(model.thread == nil)
}

private func message(_ guid: String) -> String {
    #"{"guid":"\#(guid)","sent_at":"2026-11-14T00:0\#(guid):00Z","day":"2026-11-14","from_me":true,"text":"Example","text_truncated":false,"text_unreadable":false,"edited":false,"unsent":false,"audio":false,"attachments":[],"reactions":[]}"#
}

@Test @MainActor func threadOpensAtTargetsAndMergesBothEnds() async {
    let transport = FakeTransport { request in
        let path = request.url!.path
        if path == "/api/auth/token" { return FakeTransport.token }
        if path.hasSuffix("/a") {
            return FakeTransport.json("{\(FakeTransport.meta),\(summary("a").dropFirst().dropLast()),\"undated\":1,\"participants\":[{\"handle\":\"sample\"}]}")
        }
        let messages: [String], before: String, after: String
        if query(request, "around") == "missing" { return (404, Data()) }
        if query(request, "around") == "2" { (messages, before, after) = (["3", "2"], "\"back\"", "\"forward\"") }
        else if query(request, "before") == "back" { (messages, before, after) = (["2", "1"], "null", "\"unused\"") }
        else if query(request, "after") == "forward" { (messages, before, after) = (["4", "3"], "\"unused\"", "null") }
        else if query(request, "at") == "2026-11-14" { (messages, before, after) = (["1", "2"], "null", "\"forward\"") }
        else { (messages, before, after) = (["3", "4"], "\"back\"", "null") }
        return FakeTransport.json("{\(FakeTransport.meta),\"conversation_id\":\"a\",\"messages\":[\(messages.map(message).joined(separator: ","))],\"before\":\(before),\"after\":\(after)}")
    }
    let model = ThreadModel(id: "a", client: transport.client)
    await model.open()
    #expect(model.targetGUID == "4" && model.hasOlder && !model.hasNewer)
    #expect(model.header?.undated == 1 && model.header?.participants.first?.handle == "sample")
    await model.open(.around("2"))
    #expect(model.targetGUID == "2" && model.messages.map(\.guid) == ["2", "3"])
    await model.loadOlder()
    #expect(!model.hasOlder && model.hasNewer)
    await model.loadNewer()
    #expect(model.messages.map(\.guid) == ["1", "2", "3", "4"])
    #expect(!model.hasNewer && !model.hasOlder)
    await model.open(.at(Day("2026-11-14")!))
    #expect(model.targetGUID == "1")
    await model.open(.around("missing"))
    #expect(model.targetGUID == "4" && model.notice != nil)
}

@Test @MainActor func searchDebouncesPagesAndRoutesTypedHits() async throws {
    let transport = FakeTransport { request in
        if request.url!.path == "/api/auth/token" { return FakeTransport.token }
        let body = try MiroirJSON.decoder().decode(SearchRequest.self, from: request.httpBody!)
        if body.kind == "screen" {
            let key = body.before == nil ? "a" : "b"
            let moment = #"{"key":"\#(key)","at":"2026-11-14T00:00:00Z","until":"2026-11-14T00:01:00Z","day":"2026-11-14","matches":1,"snippet":["","Example"],"media":1}"#
            return FakeTransport.json("{\(FakeTransport.meta),\"kind\":\"screen\",\"media_kind\":\"screenshots\",\"moment_seconds\":300,\"apps\":[],\"moments\":[\(moment)],\"next\":\(body.before == nil ? "\"earlier\"" : "null")}")
        }
        let match = #"{"guid":"m","conversation_id":"a","display_name":"Example","sent_at":"2026-11-14T00:00:00Z","day":"2026-11-14","from_me":true,"snippet":["Example"]}"#
        return FakeTransport.json("{\(FakeTransport.meta),\"kind\":\"messages\",\"messages\":[\(match)]}")
    }
    let clock = ManualClock()
    let model = SearchModel(client: transport.client, clock: clock)
    let router = Router()
    model.setKinds([.screen, .messages])
    model.setKind(.browser)
    #expect(model.kind == .screen)
    model.setQuery("Ex")
    #expect(await eventually { clock.sleepers == 1 })
    clock.advance(0.2)
    model.setQuery("Example")
    #expect(await eventually { clock.sleepers == 2 })
    clock.advance(0.39)
    #expect(await transport.requests.isEmpty)
    clock.advance(0.02)
    #expect(await eventually { model.hits.count == 1 && !model.loading })
    let hit = try #require(model.hits.first)
    model.select(hit)
    #expect(model.selected?.id == "a" && model.thumbnail(for: hit)?.kind == "screenshots")
    model.open(hit, in: router)
    #expect(router.tab == .day && router.day == .frame("a", Day("2026-11-14")))
    router.dayHandled()
    #expect(router.day == nil)
    model.loadMore()
    #expect(await eventually { model.hits.count == 2 && !model.loading })
    #expect(!model.hasMore)
    model.setKind(.messages)
    #expect(model.selected == nil)
    #expect(await eventually { !model.loading })
    model.setQuery("Immediate")
    model.submit()
    #expect(await eventually { model.hits.count == 1 && !model.loading })
    model.open(try #require(model.hits.first), in: router)
    #expect(router.tab == .conversations && router.thread?.id == "a" && router.thread?.guid == "m")
    router.threadHandled()
    #expect(router.thread == nil)
    let bodies = try await transport.requests.compactMap { $0.httpBody }.map { try JSONDecoder().decode(SearchRequest.self, from: $0) }
    #expect(bodies.map(\.q) == ["Example", "Example", "Example", "Immediate"])
    #expect(bodies.map(\.before) == [nil, "earlier", nil, nil])
}

private struct SearchRequest: Decodable {
    let kind: String
    let q: String
    let before: String?
}
