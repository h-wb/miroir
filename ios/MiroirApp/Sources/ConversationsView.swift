import SwiftUI
import MiroirFeatures
import MiroirKit

struct ConversationsView: View {
    let model: ConversationListModel
    let client: MiroirClient
    let images: ImagePipeline
    let router: Router
    let lock: LockModel
    @Binding var settings: Bool
    @Environment(\.horizontalSizeClass) private var sizeClass

    var body: some View {
        GeometryReader { geometry in
            if sizeClass == .regular && isWide(sizeClass, width: geometry.size.width) {
                NavigationSplitView {
                    conversationList
                        .navigationSplitViewColumnWidth(min: 250, ideal: 330)
                } detail: {
                    if let target = model.selection { thread(for: target) }
                    else { ContentUnavailableView("Select a conversation", systemImage: "bubble.left") }
                }
            } else {
                NavigationStack(path: Binding(get: { model.selection.map { [$0] } ?? [] },
                                               set: { model.select($0.last) })) {
                    conversationList
                        .navigationDestination(for: Router.ThreadDestination.self) { thread(for: $0) }
                }
            }
        }
        .onChange(of: router.threadRequest, initial: true) { _, _ in
            guard let target = router.thread else { return }
            model.select(target)
            router.threadHandled()
        }
    }

    @ViewBuilder private func thread(for target: Router.ThreadDestination) -> some View {
        if let thread = model.thread, model.selection == target {
            ThreadView(target: target, client: client, images: images, lock: lock, model: thread).id(target)
        }
    }

    private var conversationList: some View {
        List {
                ForEach(model.rows, id: \.conversationId) { row in
                    Button { model.select(.init(id: row.conversationId)) } label: {
                      HStack(alignment: .top, spacing: 10) {
                        avatar(row)
                        VStack(alignment: .leading, spacing: 5) {
                            HStack {
                                Text(verbatim: row.displayName).font(.headline)
                                if row.isGroup { Image(systemName: "person.2").accessibilityLabel("Group") }
                                Spacer()
                                if let time = row.lastMessageAt { Text(time, format: .dateTime.month().day().hour().minute()).font(.caption) }
                            }
                            if let preview = row.preview {
                                Text(verbatim: (row.previewFromMe == true ? "You: " : "") + preview)
                                    .font(.subheadline).foregroundStyle(.secondary).lineLimit(2)
                            }
                        }
                      }.foregroundStyle(.primary)
                    }
                    .listRowBackground(model.selection?.id == row.conversationId ? Color.accentColor.opacity(0.12) : nil)
                }
                if let error = model.error {
                    ViewerProblem(message: error) { Task { await model.loadMore() } }
                } else if model.hasMore {
                    LoadingRows().frame(maxWidth: .infinity, alignment: .leading)
                        .task(id: model.pageRevision) { await model.loadMore() }
                } else if model.rows.isEmpty {
                    ContentUnavailableView("No conversations", systemImage: "bubble.left.and.bubble.right")
                }
            }
            .refreshable { await model.refresh() }
            .navigationTitle("Conversations")
            .toolbar { Button { settings = true } label: { Label("Settings", systemImage: "gearshape") } }
    }

    private func avatar(_ row: ConversationSummary) -> some View {
        let colors: [Color] = [.blue, .teal, .indigo, .orange, .mint, .pink]
        let hash = row.conversationId.utf8.reduce(UInt32(2_166_136_261)) { ($0 ^ UInt32($1)) &* 16_777_619 }
        let color = colors[Int(hash % UInt32(colors.count))]
        let monogram = row.displayName.split(whereSeparator: \.isWhitespace).prefix(2).compactMap(\.first)
        return Text(verbatim: monogram.isEmpty ? "?" : String(monogram).uppercased())
            .font(.subheadline.weight(.semibold)).padding(8).frame(minWidth: 40, minHeight: 40)
            .background(color.opacity(0.2), in: Circle()).accessibilityHidden(true)
    }
}

private struct ThreadView: View {
    let target: Router.ThreadDestination
    let client: MiroirClient
    let images: ImagePipeline
    let lock: LockModel
    @Bindable var model: ThreadModel
    @State private var jump = false
    @State private var date = Date()
    @State private var attachment: MediaRef?

    var body: some View {
        VStack(spacing: 0) {
            if let header = model.header {
                let participants = header.participants.map { $0.displayName ?? $0.handle }.joined(separator: ", ")
                VStack(spacing: 4) {
                    if !participants.isEmpty { Text(verbatim: participants).lineLimit(3) }
                    if header.undated > 0 { Text("\(header.undated) undated messages") }
                }
                .font(.caption).foregroundStyle(.secondary).padding(.horizontal)
            }
            if let notice = model.notice { Text(verbatim: notice).font(.footnote).padding(8) }
            if let error = model.error { ViewerProblem(message: error).padding(8) }
            if model.loading { LoadingRows().padding(8) }
            ScrollView {
                VStack(spacing: 8) {
                    if model.hasOlder {
                        Button("Older messages") { Task { await model.loadOlder() } }
                            .disabled(model.loadingOlder)
                            .onScrollVisibilityChange { visible in
                                guard visible else { return }
                                Task { @MainActor in
                                    if model.scrollGUID != nil { await model.loadOlder() }
                                }
                            }
                    }
                    LazyVStack(spacing: 10) {
                        ForEach(model.messages, id: \.guid) { message in
                            VStack(spacing: 8) {
                                if model.startsDay(message), let day = message.day {
                                    Text(verbatim: day.description).font(.caption).foregroundStyle(.secondary)
                                }
                                bubble(message)
                            }.id(message.guid)
                        }
                    }.scrollTargetLayout()
                    if model.hasNewer {
                        Button("Newer messages") { Task { await model.loadNewer() } }
                            .disabled(model.loadingNewer)
                            .onScrollVisibilityChange { visible in
                                guard visible else { return }
                                Task { @MainActor in
                                    if model.scrollGUID != nil { await model.loadNewer() }
                                }
                            }
                    }
                    if !model.loading, model.messages.isEmpty, model.error == nil {
                        ContentUnavailableView("No dated messages", systemImage: "bubble.left")
                    }
                }.padding()
            }
            .scrollPosition(id: $model.scrollGUID)
            .safeAreaInset(edge: .bottom) {
                Button { jump = true } label: { Label("Jump to day", systemImage: "calendar") }
                    .buttonStyle(.glass).padding(.vertical, 8)
            }
        }
        .environment(\.timeZone, model.calendar.calendar.timeZone)
        .navigationTitle(Text(verbatim: model.header?.summary.displayName ?? "Conversation"))
        .navigationBarTitleDisplayMode(.inline)
        .task(id: target) {
            if !model.opened { await open(target.guid.map(MessagePage.around) ?? .latest) }
        }
        .sheet(isPresented: $jump) {
            NavigationStack {
                VStack {
                    DatePicker("Jump to day", selection: $date, displayedComponents: .date)
                        .datePickerStyle(.graphical)
                    Button("Jump") {
                        if let day = model.calendar.day(at: date) {
                            jump = false
                            Task { await open(.at(day)) }
                        }
                    }.buttonStyle(.borderedProminent)
                    Spacer()
                }
                .padding().navigationTitle("Jump to day")
                .environment(\.timeZone, model.calendar.calendar.timeZone)
                .privateSurface(lock)
            }
        }
        .sheet(isPresented: Binding(get: { attachment != nil }, set: { if !$0 { attachment = nil } })) {
            if let attachment {
                NavigationStack {
                    RemoteImage(ref: attachment, size: .large1280, client: client, images: images, zoomable: true)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .privateSurface(lock)
                        .navigationTitle("Attachment")
                }
            }
        }
    }

    private func open(_ page: MessagePage) async {
        await model.open(page)
    }

    private func bubble(_ message: Message) -> some View {
        HStack {
            if message.fromMe { Spacer(minLength: 32) }
            VStack(alignment: .leading, spacing: 6) {
                if model.header?.summary.isGroup == true, let sender = message.sender, model.startsSenderRun(message) {
                    Text(verbatim: sender.displayName ?? sender.handle).font(.caption.weight(.semibold))
                }
                if let reply = message.replyTo {
                    Button { Task { await open(.around(reply)) } } label: {
                        Text(verbatim: model.replyPreview(reply) ?? "Reply to an earlier message")
                            .font(.caption).lineLimit(1)
                    }
                }
                if message.unsent { Text("Unsent").italic() }
                else if let text = message.text { Text(verbatim: text) }
                else if message.textUnreadable { Text("The text could not be read").italic() }
                else if message.audio { Text("Audio message").italic() }
                ForEach(Array(message.attachments.enumerated()), id: \.offset) { _, item in
                    if let media = item.media, media.state == .thumbnails {
                        Button { attachment = media } label: {
                            RemoteImage(ref: media, size: .small360, client: client, images: images)
                                .frame(width: 144, height: 96)
                        }.buttonStyle(.plain).accessibilityLabel("Open attachment")
                    } else {
                        Label {
                            Text(verbatim: item.transferName ?? item.media?.state.displayMessage ?? "Not available")
                        } icon: { Image(systemName: "paperclip") }.font(.caption)
                    }
                }
                HStack {
                    Text(message.sentAt, style: .time)
                    if message.edited { Text("Edited") }
                }.font(.caption2).foregroundStyle(.secondary)
                ForEach(Array(message.reactions.enumerated()), id: \.offset) { _, reaction in
                    Text(verbatim: "\(reaction.kind ?? "Reaction") - \(reaction.fromMe ? "You" : reaction.sender ?? "Unknown")")
                        .font(.caption2)
                }
            }
            .padding(10)
            .background(message.fromMe ? Color.accentColor.opacity(0.18) : Color.secondary.opacity(0.12),
                        in: RoundedRectangle(cornerRadius: 12))
            .overlay {
                if target.guid == message.guid { RoundedRectangle(cornerRadius: 12).strokeBorder(Color.accentColor) }
            }
            if !message.fromMe { Spacer(minLength: 32) }
        }
    }
}
