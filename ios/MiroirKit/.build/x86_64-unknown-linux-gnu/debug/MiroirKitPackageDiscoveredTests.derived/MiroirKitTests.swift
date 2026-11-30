import XCTest
@testable import MiroirKitTests

fileprivate extension ClientTests {
    @available(*, deprecated, message: "Not actually deprecated. Marked as deprecated to allow inclusion of deprecated tests (which test deprecated functionality) without warnings")
    static nonisolated(unsafe) let __allTests__ClientTests = [
        ("testConcurrentCallsShareExchange", asyncTest(testConcurrentCallsShareExchange)),
        ("testExpiredRetriesOnce", asyncTest(testExpiredRetriesOnce)),
        ("testHTTPErrorMappingWithoutRetry", asyncTest(testHTTPErrorMappingWithoutRetry)),
        ("testMediaRedirectsUseOriginAndStopAtThree", asyncTest(testMediaRedirectsUseOriginAndStopAtThree)),
        ("testQueriesAndPaths", asyncTest(testQueriesAndPaths)),
        ("testRenewsAtSixtySecondsBeforeExpiry", asyncTest(testRenewsAtSixtySecondsBeforeExpiry)),
        ("testRevokedCredentialDoesNotRetry", asyncTest(testRevokedCredentialDoesNotRetry)),
        ("testSearchOnlySendsWordsInJSONBody", asyncTest(testSearchOnlySendsWordsInJSONBody))
    ]
}

fileprivate extension ContractTests {
    @available(*, deprecated, message: "Not actually deprecated. Marked as deprecated to allow inclusion of deprecated tests (which test deprecated functionality) without warnings")
    static nonisolated(unsafe) let __allTests__ContractTests = [
        ("testDaysAndOpenValues", testDaysAndOpenValues),
        ("testFixtureCoverage", testFixtureCoverage),
        ("testFixture_auth_token", testFixture_auth_token),
        ("testFixture_conversation", testFixture_conversation),
        ("testFixture_conversations", testFixture_conversations),
        ("testFixture_days", testFixture_days),
        ("testFixture_error", testFixture_error),
        ("testFixture_events", testFixture_events),
        ("testFixture_frame", testFixture_frame),
        ("testFixture_health", testFixture_health),
        ("testFixture_message_events", testFixture_message_events),
        ("testFixture_messages_around", testFixture_messages_around),
        ("testFixture_messages_latest", testFixture_messages_latest),
        ("testFixture_screen", testFixture_screen),
        ("testFixture_search_browser", testFixture_search_browser),
        ("testFixture_search_messages", testFixture_search_messages),
        ("testFixture_search_screen", testFixture_search_screen),
        ("testNewSearchLaneUsesTheVisitsShape", testNewSearchLaneUsesTheVisitsShape),
        ("testTimestampOffsetsAndFractions", testTimestampOffsetsAndFractions)
    ]
}
@available(*, deprecated, message: "Not actually deprecated. Marked as deprecated to allow inclusion of deprecated tests (which test deprecated functionality) without warnings")
func __MiroirKitTests__allTests() -> [XCTestCaseEntry] {
    return [
        testCase(ClientTests.__allTests__ClientTests),
        testCase(ContractTests.__allTests__ContractTests)
    ]
}