import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

public enum MiroirError: Error, Equatable, Sendable {
    case badRequest(String), unauthorized, forbidden, notFound(String)
    case unavailable(String), timeout(String), server(Int, String?)
    case transport(String), decoding(String)
}

public protocol HTTPTransport: Sendable {
    /// Returns the first response without following redirects.
    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse)
}

public struct URLSessionTransport: HTTPTransport, Sendable {
    private let session: URLSession

    public init() {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpShouldSetCookies = false
        configuration.urlCredentialStorage = nil
        session = URLSession(configuration: configuration, delegate: NoRedirects(), delegateQueue: nil)
    }

    public func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response): (Data, URLResponse)
        do {
            (data, response) = try await session.data(for: request, delegate: NoRedirects())
        } catch let error as URLError where error.code == .cancelled {
            throw CancellationError()
        }
        guard let response = response as? HTTPURLResponse else {
            throw MiroirError.transport("Expected an HTTP response")
        }
        return (data, response)
    }

    private final class NoRedirects: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask,
                        willPerformHTTPRedirection response: HTTPURLResponse,
                        newRequest request: URLRequest,
                        completionHandler: @escaping @Sendable (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }
}

struct ErrorAnswer: Decodable, Equatable, Sendable {
    let error: String
}

struct TokenAnswer: Decodable, Equatable, Sendable {
    let accessToken: String
    let tokenType: String
    let expiresIn: Int
    let permissions: [String]
}

struct HTTP: Sendable {
    let baseURL: URL
    let transport: any HTTPTransport

    func url(_ path: [String], query: [URLQueryItem] = []) throws -> URL {
        guard var parts = URLComponents(url: baseURL, resolvingAgainstBaseURL: true),
              ["http", "https"].contains(parts.scheme?.lowercased() ?? ""),
              parts.host != nil, parts.user == nil, parts.password == nil else {
            throw MiroirError.transport("Invalid server URL")
        }
        let unreserved = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")
        let encoded = try path.map { part in
            guard !part.isEmpty, part != ".", part != "..",
                  let encoded = part.addingPercentEncoding(withAllowedCharacters: unreserved) else {
                throw MiroirError.badRequest("Invalid path segment")
            }
            return encoded
        }.joined(separator: "/")
        parts.percentEncodedPath += (parts.percentEncodedPath.hasSuffix("/") ? "" : "/") + encoded
        parts.queryItems = query.isEmpty ? nil : query
        // The server decodes query values as form data, where a literal plus is a space.
        parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        parts.fragment = nil
        guard let url = parts.url else { throw MiroirError.transport("Invalid request URL") }
        return url
    }

    private func sameOrigin(_ url: URL) -> Bool {
        func port(_ url: URL) -> Int? {
            url.port ?? (url.scheme?.lowercased() == "https" ? 443 : 80)
        }
        return url.scheme?.lowercased() == baseURL.scheme?.lowercased()
            && url.host?.lowercased() == baseURL.host?.lowercased()
            && port(url) == port(baseURL)
    }

    func send(_ initial: URLRequest, bearer: String) async throws -> (Data, HTTPURLResponse) {
        var request = initial
        for hop in 0...3 {
            try Task.checkCancellation()
            guard let url = request.url else { throw MiroirError.transport("Missing request URL") }
            request.setValue(sameOrigin(url) ? "Bearer \(bearer)" : nil, forHTTPHeaderField: "Authorization")
            let data: Data
            let response: HTTPURLResponse
            do {
                (data, response) = try await transport.send(request)
            } catch is CancellationError {
                throw CancellationError()
            } catch let error as MiroirError {
                throw error
            } catch let error as URLError {
                if error.code == .cancelled { throw CancellationError() }
                throw MiroirError.transport("URL error \(error.code.rawValue)")
            } catch {
                throw MiroirError.transport(String(describing: type(of: error)))
            }
            guard [301, 302, 303, 307, 308].contains(response.statusCode) else { return (data, response) }
            guard hop < 3 else { throw MiroirError.transport("Too many redirects") }
            guard let location = response.value(forHTTPHeaderField: "Location"), !location.isEmpty,
                  let target = URL(string: location, relativeTo: url)?.absoluteURL,
                  ["http", "https"].contains(target.scheme?.lowercased() ?? ""),
                  target.host != nil, target.user == nil, target.password == nil else {
                throw MiroirError.transport("Invalid redirect location")
            }
            // Search bodies must not leave the server, even on a redirect that preserves the method.
            if request.httpMethod == "POST", !sameOrigin(target) {
                throw MiroirError.transport("Cross-origin POST redirect")
            }
            if response.statusCode == 303 || ([301, 302].contains(response.statusCode) && request.httpMethod == "POST") {
                request.httpMethod = "GET"
                request.httpBody = nil
                request.setValue(nil, forHTTPHeaderField: "Content-Type")
            }
            request.url = target
        }
        throw MiroirError.transport("Too many redirects")
    }

    static func checked(_ data: Data, _ response: HTTPURLResponse) throws -> Data {
        let status = response.statusCode
        guard !(200..<300).contains(status) else { return data }
        let decoder = MiroirJSON.decoder()
        let message = (try? decoder.decode(ErrorAnswer.self, from: data))?.error
        switch status {
        case 400: throw MiroirError.badRequest(message ?? "Bad request")
        case 401: throw MiroirError.unauthorized
        case 403: throw MiroirError.forbidden
        case 404: throw MiroirError.notFound(message ?? "Not found")
        case 503:
            let health = try? decoder.decode(Health.self, from: data)
            throw MiroirError.unavailable(message ?? health?.message ?? "Unavailable")
        case 504: throw MiroirError.timeout(message ?? "Timed out")
        default: throw MiroirError.server(status, message)
        }
    }

    static func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
        do { return try MiroirJSON.decoder().decode(type, from: data) }
        catch { throw MiroirError.decoding(String(describing: error)) }
    }
}
