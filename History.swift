import AppKit
import Charts
import SwiftUI

struct HistorySnapshot: Decodable {
    let time: Int
    let days, months: [Period]
    let app: String?
    let apps: [String]
    let typical: Typical?
    let unusual: Bool

    struct Typical: Decodable {
        let medianBytes, baselineDays: Int
    }

    struct Period: Decodable, Identifiable {
        let time, sampledMinutes, bytes, allBytes: Int
        let writers: [AppTotal]
        var id: String { String(time) }
        var date: Date { Date(timeIntervalSince1970: TimeInterval(time)) }
        var sampled: Bool { sampledMinutes > 0 }
    }

    struct AppTotal: Decodable {
        let app: String
        let bytes: Int
    }
}

final class HistoryModel: ObservableObject {
    @Published var snapshot: HistorySnapshot?
    @Published var error: String?
}

final class HistoryWindow: NSWindow {
    let model = HistoryModel()

    init(refresh: @escaping (String?) -> Void) {
        super.init(contentRect: NSRect(x: 0, y: 0, width: 660, height: 630),
                   styleMask: [.titled, .closable, .resizable, .miniaturizable],
                   backing: .buffered, defer: false)
        title = "WriteWatch History"
        isReleasedWhenClosed = false
        contentMinSize = NSSize(width: 620, height: 610)
        contentView = NSHostingView(rootView: HistoryView(model: model, refresh: refresh)
            .environment(\.timeZone, TimeZone(secondsFromGMT: 0)!))
        center()
    }
}

private struct HistoryView: View {
    typealias Period = HistorySnapshot.Period
    @ObservedObject var model: HistoryModel
    let refresh: (String?) -> Void
    @State private var range = 7
    @State private var selection: String?
    @State private var pickingApp = false
    private var monthly: Bool { range == 12 }
    private var units: String { monthly ? "months" : "days" }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 12) {
                Button { pickingApp = true } label: {
                    HStack {
                        Image(systemName: "chart.bar.fill")
                        Text(verbatim: model.snapshot?.app ?? "All apps")
                            .lineLimit(1).truncationMode(.middle)
                        Image(systemName: "chevron.down").font(.caption)
                    }.font(.title3.bold())
                }
                .buttonStyle(.plain).help("Choose an app")
                .popover(isPresented: $pickingApp) {
                    AppPicker(apps: model.snapshot?.apps ?? []) { app in
                        pickingApp = false
                        refresh(app)
                    }
                }
                if model.snapshot?.app != nil {
                    Button { refresh(nil) } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.secondary)
                        .accessibilityLabel("Show all apps").help("Show all apps")
                }
                Spacer()
                Picker("Period", selection: $range) {
                    Text("7 days").tag(7)
                    Text("30 days").tag(30)
                    Text("12 months").tag(12)
                }
                .labelsHidden().pickerStyle(.segmented).fixedSize()
                .onChange(of: range) { selection = nil }
                Button { refresh(model.snapshot?.app) } label: { Image(systemName: "arrow.clockwise") }
                    .help("Refresh history").accessibilityLabel("Refresh history")
                    .keyboardShortcut("r", modifiers: .command)
            }
            if let error = model.error {
                Label(error, systemImage: "exclamationmark.triangle").foregroundStyle(.secondary)
            }
            if let snapshot = model.snapshot {
                let periods = monthly ? snapshot.months : Array(snapshot.days.suffix(range))
                if let today = periods.last, periods.contains(where: \.sampled) {
                    summary(periods, today: today)
                    chart(periods, selected: periods.first { $0.id == selection } ?? today)
                    Divider()
                    breakdown(periods, snapshot: snapshot)
                } else {
                    ContentUnavailableView("No samples in the last \(range) \(units)", systemImage: "clock",
                        description: Text("Refresh after a minute of monitoring."))
                }
                Divider()
                HStack {
                    Text("UTC \(units) · Completed minutes only")
                    Spacer()
                    let date = Date(timeIntervalSince1970: TimeInterval(snapshot.time))
                    Text("Updated \(date, format: .dateTime.hour().minute()) UTC")
                }
                .font(.caption).foregroundStyle(.secondary)
            } else if model.error == nil {
                ProgressView("Loading history…").frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                Spacer()
            }
        }
        .padding(22)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private func amount(_ bytes: Int) -> String {
        bytes == 0 ? "0 B" : volume(bytes)
    }

    private func metric(_ title: String, _ bytes: Int?) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.subheadline).foregroundStyle(.secondary)
            Text(bytes.map(amount) ?? "—").font(.title.bold()).monospacedDigit()
                .lineLimit(1).minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func summary(_ periods: [Period], today: Period) -> some View {
        let sampled = periods.filter(\.sampled)
        let total = sampled.reduce(0) { $0 + $1.bytes }
        return HStack(spacing: 18) {
            metric(monthly ? "This month" : "Today", today.sampled ? today.bytes : nil)
            Divider()
            metric(monthly ? "Monthly average" : "Daily average", total / sampled.count)
                .help("Average over sampled periods, including partially monitored periods.")
            Divider()
            metric("Last \(range) \(units)", total)
        }
        .fixedSize(horizontal: false, vertical: true)
        .padding(16)
        .background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 12))
    }

    private func chart(_ periods: [Period], selected: Period) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Chart(periods) { day in
                if day.sampled && day.bytes > 0 {
                    BarMark(x: .value("Period", day.id), y: .value("Bytes", day.bytes),
                            width: .ratio(0.64))
                        .cornerRadius(4)
                        .foregroundStyle(day.id == selected.id ? Color.teal : Color.teal.opacity(0.45))
                        .accessibilityLabel(periodLabel(day))
                        .accessibilityValue(Text(volume(day.bytes)))
                } else {
                    PointMark(x: .value("Period", day.id), y: .value("Bytes", 0))
                        .symbolSize(day.id == selected.id ? 50 : 24)
                        .foregroundStyle(day.sampled ? Color.teal : Color.secondary)
                        .accessibilityLabel(periodLabel(day))
                        .accessibilityValue(day.sampled ? "Zero bytes" : "No samples")
                }
            }
            .chartXScale(domain: periods.map(\.id))
            .chartXAxis {
                AxisMarks { value in
                    if periods.indices.contains(value.index), range != 30 || value.index % 5 == 2 {
                        let day = periods[value.index]
                        AxisValueLabel(anchor: .top) {
                            if monthly {
                                Text(day.date, format: .dateTime.month(.abbreviated))
                            } else if range == 7 {
                                Text(day.date, format: .dateTime.weekday(.abbreviated))
                            } else {
                                Text(day.date, format: .dateTime.month(.abbreviated).day())
                            }
                        }
                    }
                }
            }
            .chartYAxis {
                AxisMarks(position: .leading, values: .automatic(desiredCount: 4)) { value in
                    AxisGridLine(stroke: StrokeStyle(dash: [3, 4]))
                    if let bytes = value.as(Int.self) {
                        AxisValueLabel(anchor: .trailing) { Text(bytes == 0 ? "0" : volume(bytes)) }
                    }
                }
            }
            .chartXSelection(value: $selection)
            .chartGesture { proxy in
                SpatialTapGesture().onEnded { proxy.selectXValue(at: $0.location.x) }
            }
            .frame(minHeight: 115, idealHeight: 170, maxHeight: 240)
            HStack {
                Text("\(periods.filter(\.sampled).count) of \(range) \(units) sampled")
                Spacer()
                if periods.contains(where: { !$0.sampled }) {
                    Label("No samples", systemImage: "circle.fill").imageScale(.small)
                }
            }
            .foregroundStyle(.secondary).font(.caption)
        }
    }

    private func periodLabel(_ period: Period) -> Text {
        monthly ? Text(period.date, format: .dateTime.month().year())
                : Text(period.date, format: .dateTime.weekday(.abbreviated).month().day())
    }

    private func breakdown(_ periods: [Period], snapshot: HistorySnapshot) -> some View {
        let index = periods.firstIndex { $0.id == selection } ?? (periods.count - 1)
        let period = periods[index]
        return VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(snapshot.app == nil ? "Top writers" : "App writes").font(.headline)
                periodLabel(period)
                if period.sampled {
                    Text("·  \(amount(period.bytes))  ·  \(period.sampledMinutes) min sampled")
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button { selection = periods[index - 1].id } label: { Image(systemName: "chevron.left") }
                    .disabled(index == 0).accessibilityLabel(monthly ? "Previous month" : "Previous day")
                Button(monthly ? "This month" : "Today") { selection = nil }
                    .disabled(index == periods.count - 1)
                Button { selection = periods[index + 1].id } label: { Image(systemName: "chevron.right") }
                    .disabled(index == periods.count - 1).accessibilityLabel(monthly ? "Next month" : "Next day")
            }
            if let app = snapshot.app {
                appDetail(app, period: period, snapshot: snapshot)
            } else if period.writers.isEmpty {
                Text(period.sampled ? "No writes recorded." : "No samples for this period.")
                    .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    VStack(spacing: 12) {
                        ForEach(period.writers.indices, id: \.self) { i in
                            let writer = period.writers[i]
                            Button { refresh(writer.app) } label: {
                                HStack(spacing: 12) {
                                    Text(verbatim: writer.app).lineLimit(1).truncationMode(.middle)
                                        .frame(width: 175, alignment: .leading)
                                    ProgressView(value: Double(writer.bytes), total: Double(max(period.bytes, 1)))
                                        .tint(.teal)
                                    Text(volume(writer.bytes)).monospacedDigit()
                                        .frame(width: 94, alignment: .trailing)
                                    Image(systemName: "chevron.right").foregroundStyle(.secondary)
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain).help("Show app history")
                        }
                    }
                    .padding(.vertical, 2)
                }
                .id(period.id)
            }
        }
        .frame(minHeight: 140, maxHeight: .infinity, alignment: .top)
    }

    private func appDetail(_ app: String, period: Period, snapshot: HistorySnapshot) -> some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text(verbatim: app).fontWeight(.medium).lineLimit(1).truncationMode(.middle)
                Spacer()
                if period.allBytes > 0 {
                    let fraction = Double(period.bytes) / Double(period.allBytes)
                    Text("\(fraction, format: .percent.precision(.fractionLength(1))) of \(volume(period.allBytes))")
                        .foregroundStyle(.secondary)
                } else {
                    Text(period.sampled ? "No writes recorded" : "No samples").foregroundStyle(.secondary)
                }
            }
            ProgressView(value: Double(period.bytes), total: Double(max(period.allBytes, 1))).tint(.teal)
            if let typical = snapshot.typical {
                let today = snapshot.days.last
                let amountToday = today.flatMap { $0.sampled ? amount($0.bytes) : nil } ?? "—"
                Label {
                    Text("Today \(amountToday) · Daily median \(amount(typical.medianBytes)) over \(typical.baselineDays) days")
                } icon: {
                    Image(systemName: snapshot.unusual ? "arrow.up.right.circle.fill" : "calendar")
                }
                if snapshot.unusual {
                    Text("Unusual writes today").font(.headline).foregroundStyle(.orange)
                }
            } else {
                Text("A comparison needs 7 days with app writes and at least 8 hours monitored per day in the last 28 days.")
                    .foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

struct AppPicker: View {
    let apps: [String]
    var overrides: Set<String>? = nil
    let choose: (String?) -> Void
    @State private var query = ""

    var body: some View {
        VStack(alignment: .leading) {
            TextField("Find an app", text: $query)
            Button(overrides == nil ? "All apps" : "Default rule") { choose(nil) }
            if overrides != nil, !query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
               !apps.contains(query) {
                Button { choose(query) } label: {
                    Text("Use “\(query)”").lineLimit(1).truncationMode(.middle)
                }
            }
            Divider()
            let results = apps.filter { query.isEmpty || $0.localizedCaseInsensitiveContains(query) }
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    if results.isEmpty { Text("No matching apps").foregroundStyle(.secondary) }
                    ForEach(results.indices, id: \.self) { index in
                        Button { choose(results[index]) } label: {
                            HStack {
                                Text(verbatim: results[index]).lineLimit(1).truncationMode(.middle)
                                if overrides?.contains(results[index]) == true {
                                    Spacer()
                                    Text("Override").font(.caption).foregroundStyle(.secondary)
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.vertical, 5).contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
            }
        }
        .padding(12).frame(width: 300, height: 320)
    }
}
