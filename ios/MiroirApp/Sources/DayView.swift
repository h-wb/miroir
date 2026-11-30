import SwiftUI
import UIKit
import MiroirFeatures
import MiroirKit

struct DayView: View {
    let model: DayModel
    let client: MiroirClient
    let images: ImagePipeline
    let router: Router
    let lock: LockModel
    @State private var showingCalendar = false
    @Environment(\.horizontalSizeClass) private var sizeClass
    @Namespace private var glass
    @Namespace private var frameZoom

    var body: some View {
        GeometryReader { proxy in
            let wide = isWide(sizeClass, width: proxy.size.width)
            let layout = wide ? AnyLayout(HStackLayout(alignment: .top, spacing: 0))
                              : AnyLayout(VStackLayout(alignment: .leading, spacing: 0))
            ScrollView {
                layout {
                    hero(height: min(proxy.size.height * (wide ? 0.75 : 0.55), 520))
                        .frame(width: wide ? proxy.size.width * 0.53 : nil)
                    VStack(alignment: .leading, spacing: 18) {
                        if let error = model.error {
                            ViewerProblem(message: error) { Task { await reload() } }
                        } else if model.loading {
                            LoadingRows()
                        } else if model.frame == nil && model.events.isEmpty {
                            ContentUnavailableView("Nothing recorded", systemImage: "calendar")
                        }
                        if !model.lanes.isEmpty || model.frameCount > 1 { scrubber }
                        if model.frame != nil || !model.events.isEmpty { nearby }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding()
                }
            }
        }
        .environment(\.timeZone, model.calendar.calendar.timeZone)
        .navigationTitle("Day")
        .sensoryFeedback(.selection, trigger: model.appID) { _, _ in model.isScrubbing }
        .task(id: router.dayRequest) {
            if let destination = router.day {
                router.dayHandled()
                await model.open(destination)
            } else if model.day == nil {
                await model.open()
            }
        }
        .sheet(isPresented: $showingCalendar) {
            NavigationStack {
                MonthView(model: model).privateSurface(lock)
            }
            .presentationDetents([.medium, .large])
        }
        .navigationDestination(item: Binding(get: { model.detailKey }, set: { model.detailKey = $0 })) { key in
            FrameDetailView(key: key, client: client, images: images)
                .navigationTransition(.zoom(sourceID: key, in: frameZoom))
        }
    }

    private func hero(height: CGFloat) -> some View {
        ZStack(alignment: .bottom) {
            Group {
                if let frame = model.frame {
                    Button { model.detailKey = frame.key } label: {
                        FrameImage(result: model.image, message: model.media?.state.displayMessage ?? model.imageError)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Open frame details")
                    .accessibilityValue(frameDescription)
                    .matchedTransitionSource(id: frame.key, in: frameZoom)
                } else {
                    Image(systemName: "rectangle.on.rectangle").font(.largeTitle)
                        .foregroundStyle(.secondary).accessibilityHidden(true)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .redacted(reason: model.loading ? .placeholder : [])
                }
            }
            .background(Color(uiColor: .secondarySystemBackground))
            .backgroundExtensionEffect()
            GlassEffectContainer(spacing: 12) {
                VStack(alignment: .leading, spacing: 8) {
                    if let frame = model.frame {
                        HStack {
                            Text(frame.at, style: .time).monospacedDigit()
                                .padding(8).glassEffect(.regular, in: .capsule).glassEffectID("time", in: glass)
                            Text(verbatim: frame.app?.name ?? "Unknown app")
                                .padding(8).glassEffect(.regular.tint((Color(hex: frame.app?.colour) ?? .accentColor).opacity(0.35)), in: .capsule)
                                .glassEffectID("app", in: glass)
                        }
                        .font(.subheadline)
                    }
                    dayHeader
                }.padding(12)
            }
        }
        .frame(height: max(height, 170))
    }

    private var frameDescription: Text {
        if let frame = model.frame {
            let style = Date.FormatStyle(date: .omitted, time: .standard, timeZone: model.calendar.calendar.timeZone)
            return Text(verbatim: "\(frame.at.formatted(style)) - \(frame.app?.name ?? "Unknown app")")
        }
        return Text("No frame")
    }

    private func reload() async {
        if let day = model.day { await model.load(day) }
        else { await model.open() }
    }

    private var dayHeader: some View {
        HStack {
            Button { Task { await model.stepDay(-1) } } label: { Image(systemName: "chevron.left").padding(5) }
                .accessibilityLabel("Previous day").disabled(model.day == nil)
                .glassEffect(.regular.interactive(), in: .capsule).glassEffectID("previous", in: glass)
            Spacer()
            Button { showingCalendar = true } label: {
                Label(model.day?.description ?? "Calendar", systemImage: "calendar").padding(5)
            }
            .disabled(model.day == nil)
            .glassEffect(.regular.interactive(), in: .capsule).glassEffectID("calendar", in: glass)
            Spacer()
            Button { Task { await model.stepDay(1) } } label: { Image(systemName: "chevron.right").padding(5) }
                .accessibilityLabel("Next day").disabled(model.day == nil)
                .glassEffect(.regular.interactive(), in: .capsule).glassEffectID("next", in: glass)
        }
        .buttonStyle(.plain)
    }

    private var scrubber: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(model.lanes, id: \.self) { lane in
                Text(lane.title).font(.caption).foregroundStyle(.secondary)
                LaneView(model: model, lane: lane, router: router)
                    .accessibilityLabel(Text(lane.title))
                    .accessibilityValue(frameDescription)
                    .accessibilityAdjustableAction { direction in
                        switch direction {
                        case .increment: model.stepFrame(1)
                        case .decrement: model.stepFrame(-1)
                        @unknown default: break
                        }
                    }
            }
            if model.frameCount > 1 {
                Slider(value: Binding(get: { Double(model.position) }, set: { model.scrub(to: Int($0)) }),
                       in: 0...Double(max(1, model.frameCount - 1)), step: 1)
                    .accessibilityLabel("Frame").accessibilityValue(frameDescription)
            }
        }
        .padding()
        .glassEffect(.regular, in: .rect(cornerRadius: 24))
    }

    private var nearby: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(model.frame == nil ? "Events" : "Around this moment").font(.headline)
            ForEach(model.frame == nil ? model.events : model.nearby, id: \.eventId) { event in
                if let message = event.message {
                    Button { router.openThread(message.conversation, around: message.guid) } label: {
                        eventRow(event, title: message.displayName ?? "Message")
                    }.buttonStyle(.plain)
                } else {
                    eventRow(event, title: event.title ?? "Visit", body: event.body)
                }
            }
        }
    }

    private func eventRow(_ event: Event, title: String, body: String? = nil) -> some View {
        HStack(alignment: .top) {
            Text(event.startedAt, style: .time).font(.caption).monospacedDigit()
            VStack(alignment: .leading) {
                Text(verbatim: title).font(.subheadline.weight(.semibold))
                if let text = body ?? (event.message != nil ? event.title : nil) {
                    Text(verbatim: text).font(.subheadline).foregroundStyle(.secondary).lineLimit(3)
                }
            }
        }
    }
}

private struct LaneView: View {
    let model: DayModel
    let lane: TimelineLane
    let router: Router

    var body: some View {
        GeometryReader { geometry in
            let width = geometry.size.width
            let marks = model.marks(for: lane, width: width)
            let cursor = model.frame.map { model.x(at: $0.at, width: width) }
            Canvas { context, size in
                for mark in marks {
                    let tint = Color(hex: mark.colour) ?? .accentColor
                    context.fill(Path(CGRect(x: mark.x, y: 7, width: mark.width, height: size.height - 14)), with: .color(tint))
                }
                if let cursor {
                    context.fill(Path(CGRect(x: cursor, y: 0, width: 1, height: size.height)), with: .color(.primary))
                }
            }
            .background(.quaternary, in: RoundedRectangle(cornerRadius: 5))
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0).onChanged { gesture in
                if let frame = model.nearestFrame(x: gesture.location.x, width: width) { model.scrub(to: frame) }
            }.onEnded { gesture in
                if lane == .messages, abs(gesture.translation.width) < 4, abs(gesture.translation.height) < 4,
                   let message = model.messageNear(x: gesture.location.x, width: width) {
                    router.openThread(message.conversation, around: message.guid)
                }
            })
        }
        .frame(height: 28)
        .accessibilityElement(children: .ignore)
    }
}

private extension Color {
    init?(hex: String?) {
        guard let hex, hex.count == 7, hex.first == "#", let rgb = UInt32(hex.dropFirst(), radix: 16) else { return nil }
        self.init(red: Double((rgb >> 16) & 255) / 255, green: Double((rgb >> 8) & 255) / 255, blue: Double(rgb & 255) / 255)
    }
}

private struct MonthView: View {
    let model: DayModel
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        VStack(spacing: 16) {
            HStack {
                Button { Task { await model.showMonth(offset: -1) } } label: { Image(systemName: "chevron.left") }
                    .accessibilityLabel("Previous month")
                Spacer()
                if let month = model.month { Text(month, format: .dateTime.month(.wide).year()) }
                Spacer()
                Button { Task { await model.showMonth(offset: 1) } } label: { Image(systemName: "chevron.right") }
                    .accessibilityLabel("Next month")
            }
            .buttonStyle(.bordered)
            LazyVGrid(columns: Array(repeating: GridItem(.flexible()), count: 7)) {
                ForEach(0..<model.calendarLeadingSpaces, id: \.self) { _ in Color.clear.frame(height: 36) }
                ForEach(model.calendarDays) { day in
                    Button {
                        dismiss()
                        Task { await model.load(day.id) }
                    } label: {
                        Text(verbatim: day.number)
                            .frame(maxWidth: .infinity, minHeight: 36)
                            .background(Color.accentColor.opacity(Double(day.shade) * 0.16), in: RoundedRectangle(cornerRadius: 6))
                            .overlay { if day.id == model.day { RoundedRectangle(cornerRadius: 6).strokeBorder(Color.accentColor) } }
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(Text(verbatim: day.id.description))
                }
            }
            if let error = model.calendarError { ViewerProblem(message: error) }
            Spacer()
        }
        .padding()
        .navigationTitle("Choose a day")
        .environment(\.timeZone, model.calendar.calendar.timeZone)
        .task { await model.showMonth() }
    }
}

struct FrameImage: View {
    let result: ImagePipeline.Result?
    var message: String? = nil
    var zoomable = false
    @State private var scale = 1.0
    @GestureState private var magnification = 1.0
    // Decoded off the main thread; the previous image stays on screen while the
    // next one loads, so scrubbing never flashes a placeholder.
    @State private var decoded: Decoded?

    private struct Decoded {
        let source: Data
        let image: UIImage
    }

    private var showsImage: Bool {
        if case .image = result { return decoded != nil }
        return result == nil && decoded != nil
    }

    var body: some View {
        content
            .foregroundStyle(.secondary)
            .task(id: result) {
                guard case .image(let data) = result else {
                    if result != nil { decoded = nil }
                    return
                }
                if decoded?.source == data { return }
                let image = await Task.detached(priority: .userInitiated) {
                    UIImage(data: data)?.preparingForDisplay()
                }.value
                guard !Task.isCancelled, let image else { return }
                decoded = Decoded(source: data, image: image)
            }
    }

    @ViewBuilder private var content: some View {
        Group {
            if showsImage, let image = decoded?.image {
                if zoomable {
                    Image(uiImage: image).resizable().scaledToFit()
                        .scaleEffect(scale * magnification)
                        .gesture(MagnifyGesture().updating($magnification) { value, scale, _ in scale = value.magnification }
                            .onEnded { scale = min(5, max(1, scale * $0.magnification)) })
                        .onTapGesture(count: 2) { scale = scale == 1 ? 2 : 1 }
                        .clipped()
                } else {
                    Image(uiImage: image).resizable().scaledToFit()
                }
            } else if case .image = result {
                Image(systemName: "photo").font(.title).redacted(reason: .placeholder)
                    .accessibilityLabel("Loading image")
            } else if let message {
                Label { Text(verbatim: message) } icon: { Image(systemName: "photo") }
            } else if result == .noThumbnail {
                Label("No thumbnail yet", systemImage: "photo")
            } else if result == .withheld {
                Label("Withheld", systemImage: "eye.slash")
            } else if result != nil {
                Label("The image could not be loaded", systemImage: "photo")
            } else {
                Image(systemName: "photo").font(.title).redacted(reason: .placeholder)
                    .accessibilityLabel("Loading image")
            }
        }
    }
}

private struct FrameDetailView: View {
    let key: String
    let client: MiroirClient
    let images: ImagePipeline
    @State private var model: FrameDetailModel
    @State private var original = false

    init(key: String, client: MiroirClient, images: ImagePipeline) {
        self.key = key
        self.client = client
        self.images = images
        _model = State(initialValue: FrameDetailModel(client: client))
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let frame = model.frame {
                    if frame.media.state == .thumbnails || original {
                        RemoteImage(ref: frame.media, size: original ? .original : .large1280, client: client,
                                    images: images, zoomable: true).frame(minHeight: 200)
                    } else if let message = frame.media.state.displayMessage {
                        Text(verbatim: message).foregroundStyle(.secondary)
                    }
                    if frame.media.state == .stored || frame.media.state == .thumbnails {
                        Button(original ? "Show thumbnail" : "Open original") { original.toggle() }
                    }
                    if let text = frame.text, frame.withheld == nil, frame.media.state != .withheld {
                        Button("Copy", systemImage: "doc.on.doc") {
                            UIPasteboard.general.setItems([["public.utf8-plain-text": text]], options: [.localOnly: true])
                        }
                        Text(verbatim: text)
                        if frame.textTruncated { Text("Text truncated").foregroundStyle(.secondary) }
                    }
                } else if let error = model.error {
                    ViewerProblem(message: error)
                } else { LoadingRows() }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding()
        }
        .navigationTitle("Frame details")
        .task(id: key) { await model.load(key) }
    }
}

struct RemoteImage: View {
    let ref: MediaRef
    let size: MediaSize
    let client: MiroirClient
    let images: ImagePipeline
    var zoomable = false
    @State private var result: ImagePipeline.Result?
    @State private var error: String?

    var body: some View {
        FrameImage(result: result, message: error, zoomable: zoomable)
            .task(id: request) {
                result = nil
                error = nil
                if size == .small360 || size == .large1280, let message = ref.state.displayMessage {
                    error = message
                    return
                }
                do {
                    let data = try await images.image(ref, size: size, client: client)
                    if !Task.isCancelled { result = data }
                } catch { self.error = viewMessage(error) }
            }
    }

    private var request: String { "\(ref.connection ?? "")/\(ref.kind)/\(ref.key)?\(size.rawValue)" }
}
