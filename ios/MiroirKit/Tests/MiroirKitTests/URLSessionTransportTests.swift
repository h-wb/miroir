import Foundation
import Dispatch
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
#if canImport(Glibc)
import Glibc
#elseif canImport(Darwin)
import Darwin
#endif
import XCTest
import MiroirKit

#if canImport(Glibc) || canImport(Darwin)
@MainActor
final class URLSessionTransportTests: XCTestCase {
    func testURLSessionTransportReturnsRedirectResponse() async throws {
        // macOS may require an explicit interface alias for 127.0.0.2.
        let destination = try (try? LoopbackServer(host: "127.0.0.2", status: "200 OK"))
            ?? LoopbackServer(host: "127.0.0.1", status: "200 OK")
        let location = destination.url.appendingPathComponent("elsewhere").absoluteString
        let origin = try LoopbackServer(host: "127.0.0.1", status: "302 Found", location: location)
        var request = URLRequest(url: origin.url, timeoutInterval: 5)
        request.setValue("Bearer synthetic", forHTTPHeaderField: "Authorization")

        let (data, response) = try await URLSessionTransport().send(request)

        XCTAssertEqual(response.statusCode, 302)
        XCTAssertEqual(response.value(forHTTPHeaderField: "Location"), location)
        XCTAssertTrue(data.isEmpty)
        XCTAssertEqual(origin.requests, 1)
        XCTAssertEqual(destination.requests, 0)

        let session = URLSession(configuration: .ephemeral)
        defer { session.finishTasksAndInvalidate() }
        let (_, followed) = try await session.data(for: URLRequest(url: origin.url, timeoutInterval: 5))
        XCTAssertEqual((followed as? HTTPURLResponse)?.statusCode, 200)
        XCTAssertEqual(followed.url?.absoluteString, location)
        XCTAssertEqual(destination.requests, 1)
    }
}

private final class LoopbackServer {
    let url: URL
    private let source: any DispatchSourceRead
    private let count = OSRequestCount()
    var requests: Int { count.value }

    init(host: String, status: String, location: String? = nil) throws {
        #if canImport(Glibc)
        let fd = socket(AF_INET, Int32(SOCK_STREAM.rawValue), 0)
        #else
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        #endif
        guard fd >= 0 else { throw POSIXError(.ENOTSOCK) }
        var listening = false
        defer { if !listening { close(fd) } }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        #if canImport(Darwin)
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        #endif
        var size = socklen_t(MemoryLayout<sockaddr_in>.size)
        guard inet_pton(AF_INET, host, &address.sin_addr) == 1 else { throw POSIXError(.EINVAL) }
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, size) }
        }
        guard bound == 0 else { throw POSIXError(.EADDRNOTAVAIL) }
        guard listen(fd, 4) == 0 else { throw POSIXError(.EIO) }
        let named = withUnsafeMutablePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &size) }
        }
        guard named == 0 else { throw POSIXError(.EIO) }
        url = URL(string: "http://\(host):\(UInt16(bigEndian: address.sin_port))/")!

        let locationHeader = location.map { "Location: \($0)\r\n" } ?? ""
        let reply = Array("HTTP/1.1 \(status)\r\n\(locationHeader)Content-Length: 0\r\nConnection: close\r\n\r\n".utf8)
        source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: DispatchQueue(label: "MiroirKitTests.loopback"))
        source.setEventHandler { [count] in
            let peer = accept(fd, nil, nil)
            guard peer >= 0 else { return }
            defer { close(peer) }
            var timeout = timeval(tv_sec: 5, tv_usec: 0)
            setsockopt(peer, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
            #if canImport(Darwin)
            var noSignal: Int32 = 1
            setsockopt(peer, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout<Int32>.size))
            let flags: Int32 = 0
            #else
            let flags = Int32(MSG_NOSIGNAL)
            #endif
            var request: [UInt8] = []
            var chunk = [UInt8](repeating: 0, count: 1024)
            while request.count < 8192 {
                let received = recv(peer, &chunk, chunk.count, 0)
                guard received > 0 else { return }
                request.append(contentsOf: chunk.prefix(received))
                if Data(request).range(of: Data([13, 10, 13, 10])) != nil { break }
            }
            count.increment()
            reply.withUnsafeBytes { bytes in
                var sent = 0
                while sent < bytes.count {
                    let n = send(peer, bytes.baseAddress!.advanced(by: sent), bytes.count - sent, flags)
                    guard n > 0 else { return }
                    sent += n
                }
            }
        }
        source.setCancelHandler { close(fd) }
        listening = true
        source.resume()
    }

    deinit { source.cancel() }
}

private final class OSRequestCount: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0
    var value: Int { lock.withLock { count } }
    func increment() { lock.withLock { count += 1 } }
}
#endif
