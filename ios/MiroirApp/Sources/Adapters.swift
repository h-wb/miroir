import Foundation
import LocalAuthentication
import MiroirFeatures
import Security

@MainActor struct KeychainCredentialStorage: CredentialStorage {
    private var identity: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: Bundle.main.bundleIdentifier ?? "example.miroir.viewer",
         kSecAttrAccount as String: "timeline-credential",
         kSecAttrSynchronizable as String: false]
    }

    private struct KeychainError: Error { let status: OSStatus }

    func load() throws -> Credential? {
        var query = identity
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data else { throw KeychainError(status: status) }
        return try JSONDecoder().decode(Credential.self, from: data)
    }

    func save(_ credential: Credential) throws {
        let values: [String: Any] = [
            kSecValueData as String: try JSONEncoder().encode(credential),
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        ]
        var status = SecItemUpdate(identity as CFDictionary, values as CFDictionary)
        if status == errSecItemNotFound {
            status = SecItemAdd(identity.merging(values) { _, value in value } as CFDictionary, nil)
        }
        guard status == errSecSuccess else { throw KeychainError(status: status) }
    }

    func delete() throws {
        let status = SecItemDelete(identity as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw KeychainError(status: status) }
    }
}

@MainActor struct BiometricAuthenticator: DeviceAuthenticator {
    func authenticate(reason: String) async -> Bool {
        let context = LAContext()
        var failure: NSError?
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &failure) else {
            // Without a passcode the device has no owner check to ask for: locking
            // would shut the owner out for good, and protect nothing.
            return failure?.code == LAError.Code.passcodeNotSet.rawValue
        }
        return (try? await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)) ?? false
    }
}

struct ProtectedImageStore: ImageStore {
    private var directory: URL { URL.cachesDirectory.appendingPathComponent("MiroirImages", isDirectory: true) }
    private var store: DirectoryImageStore {
        DirectoryImageStore(directory: directory, writingOptions: [.atomic, .completeFileProtection])
    }

    func get(_ key: String) throws -> Data? { try store.get(key) }
    func put(_ data: Data, for key: String) throws {
        var root = directory
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true,
                                                attributes: [.protectionKey: FileProtectionType.complete])
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try root.setResourceValues(values)
        try store.put(data, for: key)
    }
    func remove(_ key: String) throws { try store.remove(key) }
    func removeAll() throws { try store.removeAll() }
    func size() throws -> Int { try store.size() }
    func evict() throws { try store.evict() }
}
