import SwiftUI
import AgentConsoleKit

/// Jobs: big numbers, one row per job with a 14-day strip, fire records, and expiring session crons.
struct JobsView: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        let now = model.now()
        let stats = JobLogic.stats(model.jobs, now: now)
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                Text("Scheduled jobs").font(.title2.weight(.semibold)).foregroundStyle(Theme.textPrimary)
                if model.jobs.isEmpty {
                    GlassPanel {
                        Text(model.allNotConfigured ? "No server configured, so no jobs to show."
                                                    : "No jobs reported yet.")
                            .foregroundStyle(Theme.textSecondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                HStack(spacing: 12) {
                    JobStat(value: stats.firedToday, label: "Fired today", icon: "checkmark.circle", led: .white)
                    JobStat(value: stats.late, label: "Late", icon: "clock.badge.exclamationmark", led: .amber)
                    JobStat(value: stats.missedThisWeek, label: "Missed this week", icon: "xmark.octagon", led: .red)
                    JobStat(value: stats.expiringSessionCrons, label: "Expiring session crons",
                            icon: "hourglass", led: .amber)
                }
                JobTable(jobs: model.jobs, now: now)
                HStack(alignment: .top, spacing: 16) {
                    FireRecords(jobs: model.jobs, now: now)
                    ExpiringCrons(jobs: model.jobs, now: now)
                }
            }
            .padding(24)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Theme.base)
    }
}

private struct JobStat: View {
    var value: Int
    var label: String
    var icon: String
    var led: LEDColor

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 6) {
                Text("\(value)").font(.system(size: 34, weight: .light, design: .rounded))
                    .monospacedDigit().foregroundStyle(Theme.textPrimary)
                HStack(spacing: 6) {
                    LED(color: value == 0 ? .unlit : led, size: 7)
                    Image(systemName: icon).font(.caption)
                    Text(label).font(.caption)
                }
                .foregroundStyle(Theme.textSecondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label) \(value)")
    }
}

private enum JobFormat {
    static func time(_ epoch: Double?, now: Date) -> String {
        guard let epoch else { return "none" }
        let d = Date(timeIntervalSince1970: epoch)
        let f = DateFormatter()
        let cal = Calendar.current
        if cal.isDate(d, inSameDayAs: now) { f.dateFormat = "'Today' HH:mm" }
        else if let tomorrow = cal.date(byAdding: .day, value: 1, to: now), cal.isDate(d, inSameDayAs: tomorrow) {
            f.dateFormat = "'Tomorrow' HH:mm"
        } else { f.dateFormat = "EEE d MMM HH:mm" }
        return f.string(from: d)
    }
    static func host(_ job: Job) -> String {
        let kind: String = switch job.kind {
        case .launchd: "launchd"
        case .systemd: "systemd"
        case .sessionCron: "session cron"
        case .unknown(let s): s
        }
        return "\(job.serverId) \(kind)"
    }
}

private struct JobTable: View {
    var jobs: [Job]
    var now: Date

    var body: some View {
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                Text("Jobs · one row each").font(.headline).foregroundStyle(Theme.textPrimary)
                Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 10) {
                    GridRow {
                        ForEach(["Job", "Host", "Schedule", "Last fire", "Next fire", "Last 14 days", "State"], id: \.self) {
                            Text($0).font(.caption.weight(.semibold)).foregroundStyle(Theme.textSecondary)
                        }
                    }
                    Divider().gridCellUnsizedAxes(.horizontal)
                    ForEach(jobs, id: \.id) { job in
                        let chip = JobLogic.chip(for: job)
                        GridRow {
                            VStack(alignment: .leading, spacing: 1) {
                                Text(job.label).foregroundStyle(Theme.textPrimary).lineLimit(1)
                                if let d = job.statusDetail {
                                    Text(d).font(.caption2).foregroundStyle(Theme.textTertiary).lineLimit(1)
                                }
                            }
                            Text(JobFormat.host(job)).foregroundStyle(Theme.textSecondary)
                            Text(job.schedule ?? "none").foregroundStyle(Theme.textSecondary).lineLimit(1)
                            Text(JobLogic.lastFire(job, now: now).map { JobFormat.time($0.expectedAt, now: now) } ?? "none")
                                .foregroundStyle(Theme.textSecondary)
                            Text(JobFormat.time(job.nextExpectedAt, now: now)).foregroundStyle(Theme.textSecondary)
                            FireStrip(marks: JobLogic.strip(job, now: now))
                            IndicatorChip(text: chip.text, icon: chip.icon, indicator: chip.indicator)
                        }
                        .font(.callout)
                        .accessibilityElement(children: .combine)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

/// 14 marks, oldest first. A mark is a shape plus a colour, so it never relies on colour alone.
private struct FireStrip: View {
    var marks: [JobStatus?]

    var body: some View {
        HStack(spacing: 3) {
            ForEach(Array(marks.enumerated()), id: \.offset) { _, status in
                if let status {
                    let chip = JobLogic.chip(for: status)
                    Image(systemName: shape(status))
                        .font(.system(size: 9, weight: .bold))
                        .foregroundStyle(LEDColor(chip.indicator.role).color)
                } else {
                    Circle().fill(Theme.ledUnlit.opacity(0.5)).frame(width: 4, height: 4).frame(width: 9)
                }
            }
        }
        .accessibilityLabel("Last 14 days: \(marks.compactMap { $0 }.count) fires")
    }

    private func shape(_ s: JobStatus) -> String {
        switch s {
        case .ok: "checkmark"
        case .running: "play.fill"
        case .late: "clock"
        case .missed, .failed: "xmark"
        case .pending, .unknown: "circle"
        }
    }
}

private struct FireRecords: View {
    var jobs: [Job]
    var now: Date

    var body: some View {
        let records = jobs.flatMap { job in job.fires.map { (job, $0) } }
            .filter { $0.1.status != .pending }
            .sorted { $0.1.expectedAt > $1.1.expectedAt }
            .prefix(8)
        GlassPanel {
            VStack(alignment: .leading, spacing: 8) {
                Text("Fire records · evidence of a start decides").font(.headline).foregroundStyle(Theme.textPrimary)
                if records.isEmpty { Text("No fire records.").foregroundStyle(Theme.textSecondary) }
                ForEach(Array(records.enumerated()), id: \.offset) { _, rec in
                    let chip = JobLogic.chip(for: rec.1.status)
                    HStack(alignment: .top, spacing: 10) {
                        Text(JobFormat.time(rec.1.expectedAt, now: now))
                            .font(.caption).foregroundStyle(Theme.textSecondary).frame(width: 110, alignment: .leading)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(rec.0.label).font(.callout).foregroundStyle(Theme.textPrimary)
                            if let d = rec.1.detail {
                                Text(d).font(.caption).foregroundStyle(Theme.textSecondary)
                            } else if let s = rec.1.startedAt {
                                Text("Process start seen at \(JobFormat.time(s, now: now))")
                                    .font(.caption).foregroundStyle(Theme.textSecondary)
                            }
                        }
                        Spacer(minLength: 4)
                        IndicatorChip(text: chip.text, icon: chip.icon, indicator: chip.indicator)
                    }
                    .accessibilityElement(children: .combine)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(maxWidth: .infinity)
    }
}

private struct ExpiringCrons: View {
    var jobs: [Job]
    var now: Date

    var body: some View {
        let crons = jobs.filter { $0.kind == .sessionCron }.sorted { ($0.expiresAt ?? .infinity) < ($1.expiresAt ?? .infinity) }
        GlassPanel {
            VStack(alignment: .leading, spacing: 10) {
                Text("Expiring session crons").font(.headline).foregroundStyle(Theme.textPrimary)
                Text("Session crons stop after 7 days. A job that lives only in a session will silently stop.")
                    .font(.caption).foregroundStyle(Theme.textSecondary)
                if crons.isEmpty { Text("None.").foregroundStyle(Theme.textSecondary) }
                ForEach(crons, id: \.id) { job in
                    HStack(spacing: 10) {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(job.label).font(.callout).foregroundStyle(Theme.textPrimary)
                            Text("Expires \(JobLogic.remaining(until: job.expiresAt, now: now)) · \(job.schedule ?? "no schedule")")
                                .font(.caption).foregroundStyle(Theme.textSecondary)
                        }
                        Spacer()
                        Button("Plan the move") {}.buttonStyle(.bordered).disabled(true)
                    }
                    .accessibilityElement(children: .combine)
                }
                Text("Moving a job isn't built yet: the bridge has no route for it. When it comes, each move will need your yes.")
                    .font(.caption).foregroundStyle(Theme.textTertiary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .frame(width: 400)
    }
}

#Preview("Jobs") {
    JobsView().environment(AppModel.preview()).frame(width: 1200, height: 800)
}

#Preview("Jobs · empty") {
    JobsView().environment(AppModel()).frame(width: 1200, height: 500)
}
