import SwiftUI
import MiroirFeatures
import MiroirKit

struct SearchView: View {
    let model: SearchModel
    let router: Router
    let lanes: [TimelineLane]
    let client: MiroirClient
    let images: ImagePipeline
    @Environment(\.horizontalSizeClass) private var sizeClass

    var body: some View {
        GeometryReader { geometry in
            let wide = isWide(sizeClass, width: geometry.size.width)
            HStack(spacing: 0) {
                results(wide: wide)
                    .frame(width: wide ? geometry.size.width * 0.49 : nil)
                if wide {
                    Divider()
                    preview.frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
        .navigationTitle("Search")
        .searchable(text: Binding(get: { model.query }, set: { model.setQuery($0) }), prompt: "Search the timeline")
        .onSubmit(of: .search) { model.submit() }
        .onChange(of: lanes, initial: true) { _, lanes in model.setKinds(lanes) }
    }

    private func results(wide: Bool) -> some View {
        List {
            if let kind = model.kind {
                Picker("Kind", selection: Binding(get: { model.kind ?? kind }, set: { model.setKind($0) })) {
                    ForEach(model.kinds, id: \.self) { lane in Text(lane.title).tag(lane) }
                }.pickerStyle(.segmented)
            } else {
                ContentUnavailableView("No searchable lanes", systemImage: "magnifyingglass")
            }
            ForEach(model.hits) { hit in
                Button {
                    model.select(hit)
                    if !wide { model.open(hit, in: router) }
                } label: {
                    HStack(alignment: .top, spacing: 12) {
                        if let media = model.thumbnail(for: hit) {
                            RemoteImage(ref: media, size: .small360, client: client, images: images)
                                .frame(width: 76, height: 52).accessibilityHidden(true)
                        }
                        VStack(alignment: .leading, spacing: 6) {
                            heading(hit)
                            snippet(hit.snippet).font(.subheadline).foregroundStyle(.secondary)
                        }
                    }.foregroundStyle(.primary)
                }
                .listRowBackground(wide && model.selected?.id == hit.id ? Color.accentColor.opacity(0.12) : nil)
            }
            if model.loading { LoadingRows() }
            if let error = model.error { ViewerProblem(message: error) { model.submit() } }
            if model.hasMore { Button("Older results") { model.loadMore() }.disabled(model.loading) }
            if model.submitted && model.hits.isEmpty && !model.loading {
                ContentUnavailableView.search(text: model.query)
            }
        }
    }

    @ViewBuilder private var preview: some View {
        if let hit = model.selected {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if let media = model.thumbnail(for: hit) {
                        RemoteImage(ref: media, size: .large1280, client: client, images: images)
                            .frame(maxWidth: .infinity, minHeight: 140, maxHeight: 280)
                            .accessibilityLabel("Matching frame")
                    }
                    heading(hit)
                    snippet(hit.snippet)
                    Button("Open in timeline") { model.open(hit, in: router) }.buttonStyle(.glassProminent)
                }.frame(maxWidth: .infinity, alignment: .leading).padding()
            }.id(hit.id)
        } else {
            ContentUnavailableView("Select a result", systemImage: "magnifyingglass")
        }
    }

    @ViewBuilder private func heading(_ hit: SearchModel.Hit) -> some View {
        switch hit {
        case .screen(let moment, let app):
            Text(verbatim: app?.name ?? "Screen").font(.headline)
            Text(moment.at, format: .dateTime.month().day().hour().minute()).font(.caption)
        case .browser(let visit):
            Text(verbatim: visit.title ?? visit.site ?? visit.url ?? "Visit").font(.headline)
            Text(visit.at, format: .dateTime.month().day().hour().minute()).font(.caption)
        case .message(let match):
            Text(verbatim: match.displayName).font(.headline)
            if let sender = match.sender { Text(verbatim: sender).font(.caption) }
            Text(match.sentAt, format: .dateTime.month().day().hour().minute()).font(.caption)
        }
    }

    private func snippet(_ snippet: Snippet) -> Text {
        var text = AttributedString()
        for part in snippet.parts {
            switch part {
            case .plain(let plain): text.append(AttributedString(plain))
            case .match(let match):
                var emphasis = AttributedString(match)
                emphasis.inlinePresentationIntent = .stronglyEmphasized
                text.append(emphasis)
            }
        }
        return Text(text)
    }
}
