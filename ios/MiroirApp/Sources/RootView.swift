import SwiftUI
import UIKit
import MiroirFeatures
import MiroirKit

@main @MainActor struct MiroirApp: SwiftUI.App {
    var body: some Scene { WindowGroup { RootView() } }
}

@MainActor struct RootView: View {
    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("faceIDEnabled") private var faceIDEnabled = true
    @State private var session: Session
    @State private var lock: LockModel
    @State private var restored = false
    @State private var images: ImagePipeline

    init() {
        let images = ImagePipeline(store: ProtectedImageStore())
        _images = State(initialValue: images)
        _session = State(initialValue: Session(storage: KeychainCredentialStorage(), images: images))
        _lock = State(initialValue: LockModel(authenticator: BiometricAuthenticator(),
                                             enabled: UserDefaults.standard.object(forKey: "faceIDEnabled") as? Bool ?? true))
    }

    var body: some View {
        Group {
            if let client = session.client {
                ViewerTabs(client: client, images: images, session: session, lock: lock, faceIDEnabled: $faceIDEnabled)
            } else if restored {
                ConnectView(session: session)
            } else {
                LoadingRows().frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .privateSurface(lock)
        .sensoryFeedback(.success, trigger: lock.isLocked) { old, new in old && !new && lock.enabled }
        .onChange(of: scenePhase, initial: true) { _, phase in
            switch phase {
            case .active:
                lock.changePhase(.active)
                if !restored { session.restore(); restored = true }
            case .inactive:
                lock.changePhase(.inactive)
                UIApplication.shared.sendAction(#selector(UIResponder.resignFirstResponder), to: nil, from: nil, for: nil)
            case .background: lock.changePhase(.background)
            @unknown default: lock.changePhase(.inactive)
            }
        }
    }
}

private struct ViewerTabs: View {
    let client: MiroirClient
    let images: ImagePipeline
    let session: Session
    let lock: LockModel
    @Binding var faceIDEnabled: Bool
    @State private var router = Router()
    @State private var day: DayModel
    @State private var conversations: ConversationListModel
    @State private var search: SearchModel
    @State private var settings = false

    init(client: MiroirClient, images: ImagePipeline, session: Session, lock: LockModel, faceIDEnabled: Binding<Bool>) {
        self.client = client
        self.images = images
        self.session = session
        self.lock = lock
        _faceIDEnabled = faceIDEnabled
        _day = State(initialValue: DayModel(client: client, images: images))
        _conversations = State(initialValue: ConversationListModel(client: client))
        _search = State(initialValue: SearchModel(client: client))
    }

    var body: some View {
        @Bindable var router = router
        TabView(selection: $router.tab) {
            Tab("Day", systemImage: "calendar", value: Router.Tab.day) {
                NavigationStack {
                    DayView(model: day, client: client, images: images, router: router, lock: lock)
                        .toolbar {
                            ToolbarItem(placement: .topBarTrailing) { settingsButton }
                        }
                }
            }
            Tab("Conversations", systemImage: "bubble.left.and.bubble.right", value: Router.Tab.conversations) {
                ConversationsView(model: conversations, client: client, images: images, router: router, lock: lock,
                                  settings: $settings)
            }
            Tab(value: Router.Tab.search, role: .search) {
                NavigationStack {
                    SearchView(model: search, router: router, lanes: day.availableLanes, client: client, images: images)
                        .toolbar { settingsButton }
                }
            }
        }
        .tabBarMinimizeBehavior(.onScrollDown)
        .sheet(isPresented: $settings) {
            NavigationStack {
                SettingsView(session: session, lock: lock, faceIDEnabled: $faceIDEnabled).privateSurface(lock)
            }
        }
    }

    private var settingsButton: some View {
        Button { settings = true } label: { Label("Settings", systemImage: "gearshape") }
    }
}

private struct ConnectView: View {
    let session: Session
    @State private var server = ""
    @State private var secret = ""

    var body: some View {
        NavigationStack {
            Form {
                Section("Connect to your server") {
                    TextField("Server URL", text: $server)
                        .keyboardType(.URL).textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField("Timeline credential", text: $secret)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                }
                Section {
                    Button("Connect") {
                        Task { await session.connect(server: server, secret: secret) }
                    }
                    .disabled(session.busy || server.isEmpty || secret.isEmpty)
                    if session.busy { LoadingRows() }
                    if let error = session.error { ViewerProblem(message: error) }
                } footer: {
                    Text("Create a timeline:read credential on your server's Credentials page.")
                }
            }
            .navigationTitle("Miroir")
        }
    }
}

private struct SettingsView: View {
    let session: Session
    let lock: LockModel
    @Binding var faceIDEnabled: Bool
    @Environment(\.dismiss) private var dismiss
    @State private var confirmForget = false

    var body: some View {
        Form {
            Section("Server") {
                if let server = session.server { Text(verbatim: server.absoluteString) }
            }
            Section("Privacy") {
                Toggle("Face ID", isOn: $faceIDEnabled)
                    .onChange(of: faceIDEnabled) { _, enabled in lock.setEnabled(enabled) }
                Button("Clear image cache") { Task { await session.clearCache() } }
                    .disabled(session.busy)
                Button("Forget credential", role: .destructive) { confirmForget = true }
                    .disabled(session.busy)
            }
            if session.busy { LoadingRows() }
            if let error = session.error { ViewerProblem(message: error) }
        }
        .navigationTitle("Settings")
        .toolbar { if !lock.isLocked && !lock.isCovered { Button("Done") { dismiss() } } }
        .confirmationDialog("Forget this server and clear its image cache?", isPresented: $confirmForget) {
            Button("Forget credential", role: .destructive) { Task { await session.forget() } }
        }
        .onChange(of: lock.isCovered) { _, covered in
            if covered { confirmForget = false }
        }
    }
}

extension View {
    @MainActor func privateSurface(_ lock: LockModel) -> some View {
        let hidden = lock.isCovered || lock.isLocked
        return self
            .opacity(hidden ? 0 : 1)
            .allowsHitTesting(!hidden)
            .accessibilityHidden(hidden)
            .overlay {
                if hidden {
                    ZStack {
                        Color(uiColor: .systemBackground).ignoresSafeArea()
                        if !lock.isCovered {
                            VStack(spacing: 16) {
                                Label("Miroir is locked", systemImage: "lock.shield").font(.title2)
                                Button("Unlock") { Task { await lock.unlock() } }
                                    .buttonStyle(.borderedProminent)
                                    .disabled(lock.isAuthenticating)
                                if let error = lock.error { Text(verbatim: error).foregroundStyle(.secondary) }
                            }
                            .padding()
                        }
                    }
                }
            }
            .transaction { if hidden { $0.animation = nil; $0.disablesAnimations = true } }
    }
}

struct ViewerProblem: View {
    let message: String
    var retry: (() -> Void)? = nil

    var body: some View {
        ContentUnavailableView {
            Label(message.localizedCaseInsensitiveContains("not been built") ? "Timeline not built yet" : "Could not load",
                  systemImage: "exclamationmark.circle")
        } description: {
            Text(verbatim: message)
        } actions: {
            if let retry { Button("Retry", action: retry).buttonStyle(.glass) }
        }
    }
}

struct LoadingRows: View {
    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Loading timeline").font(.headline)
            Text("Waiting for the server to respond").font(.subheadline)
        }
        .redacted(reason: .placeholder)
        .accessibilityLabel("Loading")
    }
}

func isWide(_ sizeClass: UserInterfaceSizeClass?, width: CGFloat) -> Bool {
    width >= (sizeClass == .compact ? 820 : 680)
}
