import Foundation

public struct Day: Codable, Comparable, Hashable, Sendable, CustomStringConvertible {
    public let description: String

    public init?(_ value: String) {
        let bytes = Array(value.utf8)
        guard bytes.count == 10, bytes[4] == 45, bytes[7] == 45,
              bytes.enumerated().allSatisfy({ $0.offset == 4 || $0.offset == 7 || (48...57).contains($0.element) }),
              let year = Int(String(decoding: bytes[0..<4], as: UTF8.self)), year > 0,
              let month = Int(String(decoding: bytes[5..<7], as: UTF8.self)), (1...12).contains(month),
              let day = Int(String(decoding: bytes[8..<10], as: UTF8.self)) else { return nil }
        let leap = year.isMultiple(of: 4) && (!year.isMultiple(of: 100) || year.isMultiple(of: 400))
        let days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        guard (1...days[month - 1]).contains(day) else { return nil }
        description = value
    }

    public init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        guard let day = Self(try value.decode(String.self)) else {
            throw DecodingError.dataCorruptedError(in: value, debugDescription: "Expected a valid YYYY-MM-DD day")
        }
        self = day
    }

    public func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        try value.encode(description)
    }

    public static func < (lhs: Day, rhs: Day) -> Bool { lhs.description < rhs.description }
}

public enum JSONValue: Codable, Equatable, Sendable {
    case null, bool(Bool), integer(Int64), number(Double), string(String)
    case array([JSONValue]), object([String: JSONValue])

    public init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if value.decodeNil() { self = .null }
        else if let item = try? value.decode(Bool.self) { self = .bool(item) }
        else if let item = try? value.decode(Int64.self) { self = .integer(item) }
        else if let item = try? value.decode(Double.self) { self = .number(item) }
        else if let item = try? value.decode(String.self) { self = .string(item) }
        else if let item = try? value.decode([JSONValue].self) { self = .array(item) }
        else { self = .object(try value.decode([String: JSONValue].self)) }
    }

    public func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .null: try value.encodeNil()
        case .bool(let item): try value.encode(item)
        case .integer(let item): try value.encode(item)
        case .number(let item): try value.encode(item)
        case .string(let item): try value.encode(item)
        case .array(let item): try value.encode(item)
        case .object(let item): try value.encode(item)
        }
    }
}

public enum MiroirJSON: Sendable {
    public static func decoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        decoder.dateDecodingStrategy = .custom { decoder in
            let value = try decoder.singleValueContainer()
            let text = try value.decode(String.self)
            let pattern = #"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$"#
            guard text.range(of: pattern, options: .regularExpression) != nil,
                  Day(String(text.prefix(10))) != nil else {
                throw DecodingError.dataCorruptedError(in: value, debugDescription: "Expected an ISO 8601 time with offset")
            }
            let formatter = ISO8601DateFormatter()
            // Parse the whole second and add the fraction ourselves; formatter precision differs by platform.
            let whole: String
            let fraction: Double
            if let dot = text.firstIndex(of: ".") {
                let end = text[dot...].firstIndex(where: { $0 == "Z" || $0 == "+" || $0 == "-" })!
                whole = String(text[..<dot]) + text[end...]
                fraction = Double("0" + text[dot..<end]) ?? 0
            } else {
                whole = text
                fraction = 0
            }
            guard let date = formatter.date(from: whole) else {
                throw DecodingError.dataCorruptedError(in: value, debugDescription: "Invalid ISO 8601 time")
            }
            return date.addingTimeInterval(fraction)
        }
        return decoder
    }
}
