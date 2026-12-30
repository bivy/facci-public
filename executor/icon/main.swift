// The executor's menu-bar icon (executor/docs/spec.md, Icon). It reads GET /api/state and keeps nothing: the pause is
// the executor's. FACCI_EXECUTOR_URL names another address than the page's.
// --print reads once, prints the title and the panel, and shows nothing. With it, --press presses Pause or Resume first.
import AppKit

struct State: Decodable {
    struct Executor: Decodable { let state: String; let lastPassAt: Double? }
    struct Load: Decodable {
        let cpuCores, cpuTotal, cpuTargetPct, memoryGb, memoryTargetGb, diskFreeGb, diskTotalGb: Double?
    }
    struct Guard: Decodable { let active: Bool?; let text: String }
    struct Guards: Decodable { let lowDisk, memoryPressure: Guard }
    struct Counts: Decodable { let running, queued: Int }
    struct Wait: Decodable { let reason: String? }
    struct Job: Decodable { let title, project: String?; let startedAt: Double?; let wait: Wait? }
    let at: Double
    let machine: String
    let executor: Executor
    let load: Load?
    let guards: Guards
    let counts: Counts
    let running, queued: [Job]
}

let base = URL(string: ProcessInfo.processInfo.environment["FACCI_EXECUTOR_URL"] ?? "http://127.0.0.1:8791")!
let session: URLSession = {
    let settings = URLSessionConfiguration.ephemeral
    settings.timeoutIntervalForRequest = 3
    settings.requestCachePolicy = .reloadIgnoringLocalCacheData
    return URLSession(configuration: settings)
}()

// Waits for the answer: every caller is the one background queue, or --print.
func send(_ request: URLRequest) -> (Data, Int)? {
    var answer: (Data, Int)?
    let done = DispatchSemaphore(value: 0)
    session.dataTask(with: request) { data, response, _ in
        if let data = data, let response = response as? HTTPURLResponse { answer = (data, response.statusCode) }
        done.signal()
    }.resume()
    done.wait()
    return answer
}

enum Reading { case state(State), noAnswer, otherProgram }

func read() -> Reading {
    guard let (data, status) = send(URLRequest(url: base.appendingPathComponent("api/state"))) else { return .noAnswer }
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    guard status == 200, let state = try? decoder.decode(State.self, from: data),
          ["running", "paused", "stopped"].contains(state.executor.state) else { return .otherProgram }
    return .state(state)
}

// nil when the executor took it, else the words to show.
func post(paused: Bool) -> String? {
    var request = URLRequest(url: base.appendingPathComponent("api/pause"))
    request.httpMethod = "POST"
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.httpBody = try? JSONSerialization.data(withJSONObject: ["paused": paused])
    guard let (data, status) = send(request) else { return "No answer to the button" }
    if status == 200 { return nil }
    let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    return "Not done: \(body?["error"] as? String ?? "status \(status)")"
}

// What the icon and its panel show for one reading.
struct Shown {
    enum Style { case heading, plain, dim, warning }
    var title = "Off"
    var lines: [(String, Style)] = []
    var paused = false
    var canPause = false

    init(_ reading: Reading) {
        let address = base.absoluteString
        switch reading {
        case .noAnswer: lines = [("Executor: off", .heading), ("No answer from \(address)", .warning)]
        case .otherProgram: lines = [("Executor: off", .heading), ("Another program answers at \(address)", .warning)]
        case .state(let state): show(state)
        }
    }

    mutating func show(_ state: State) {
        let stopped = state.executor.state == "stopped"
        paused = state.executor.state == "paused"
        canPause = !stopped
        if stopped { title = "Off" }
        else if paused { title = "Paused" }
        else if state.guards.lowDisk.active == true { title = "Low disk" }
        else { title = "▶ \(state.counts.running)  ⧗ \(state.counts.queued)" }

        lines = [("\(state.machine): \(state.executor.state)", .heading)]
        if stopped {
            lines.append(("The executor has stopped", .warning))
            if let last = state.executor.lastPassAt {
                lines.append(("Last check \(span(state.at - last)) ago", .dim))
            }
        }
        if paused { lines.append(("New jobs wait until resumed", .warning)) }
        for held in [state.guards.lowDisk, state.guards.memoryPressure] where held.active == true {
            lines.append((held.text, .warning))
        }

        let load = state.load
        if let used = load?.cpuCores, let total = load?.cpuTotal, let target = load?.cpuTargetPct {
            lines.append(("CPU: \(one(used)) of \(Int(total)) cores, target \(Int(target))%", .plain))
        } else { lines.append(("CPU: not known", .plain)) }
        if let used = load?.memoryGb, let target = load?.memoryTargetGb {
            lines.append(("Memory: \(one(used)) GB, target \(one(target)) GB", .plain))
        } else { lines.append(("Memory: not known", .plain)) }
        if let free = load?.diskFreeGb, let total = load?.diskTotalGb {
            let shown = free < 100 ? one(free) : String(Int(free.rounded()))
            lines.append(("Disk: \(shown) GB free of \(Int(total.rounded())) GB", .plain))
        } else { lines.append(("Disk: not known", .plain)) }

        list("Running", state.counts.running, state.running) { job in
            job.startedAt.map { span(state.at - $0) } ?? ""
        }
        list("Waiting", state.counts.queued, state.queued) { job in job.wait?.reason ?? "" }
        if state.counts.running + state.counts.queued == 0 { lines.append(("No job is running or waiting", .dim)) }
    }

    mutating func list(_ name: String, _ count: Int, _ jobs: [State.Job], _ detail: (State.Job) -> String) {
        if count == 0 { return }
        lines.append(("\(name) (\(count))", .heading))
        for job in jobs.prefix(5) {
            let parts = [job.title ?? "Job", job.project ?? "", detail(job)].filter { !$0.isEmpty }
            lines.append((parts.joined(separator: " · "), .plain))
        }
        if count > 5 { lines.append(("and \(count - 5) more", .dim)) }
    }
}

func one(_ value: Double) -> String { String(format: "%.1f", value) }

func span(_ seconds: Double) -> String {
    if seconds < 60 { return "\(Int(max(0, seconds))) s" }
    if seconds < 3600 { return "\(Int(seconds / 60)) min" }
    return "\(Int(seconds / 3600)) h \(Int(seconds / 60) % 60) min"
}

// The panel is a view in the status item's menu, so the system places it wherever it keeps the item.
final class Icon: NSObject, NSApplicationDelegate, NSMenuDelegate {
    var item: NSStatusItem?
    let menu = NSMenu()
    let stack = NSStackView()
    let pause = NSButton(title: "Pause new jobs", target: nil, action: nil)
    let page = NSButton(title: "Open page", target: nil, action: nil)
    let queue = DispatchQueue(label: "executor")
    var shown = Shown(.noAnswer)
    var failure: String?

    override init() {
        super.init()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        stack.edgeInsets = NSEdgeInsets(top: 12, left: 14, bottom: 12, right: 14)
        pause.target = self
        pause.action = #selector(togglePause)
        page.target = self
        page.action = #selector(openPage)
    }

    func apply(_ next: Shown) {
        shown = next
        item?.button?.title = " " + shown.title
        for view in stack.arrangedSubviews { view.removeFromSuperview() }
        for (text, style) in shown.lines + (failure.map { [($0, Shown.Style.warning)] } ?? []) {
            let label = NSTextField(wrappingLabelWithString: text)
            label.isSelectable = false
            label.font = style == .heading ? .boldSystemFont(ofSize: 13) : .systemFont(ofSize: style == .dim ? 11 : 13)
            label.textColor = style == .dim ? .secondaryLabelColor : style == .warning ? .systemOrange : .labelColor
            label.preferredMaxLayoutWidth = 300  // without it the fitting height misses the wrapped lines
            label.widthAnchor.constraint(equalToConstant: 300).isActive = true
            stack.addArrangedSubview(label)
        }
        pause.title = shown.paused ? "Resume new jobs" : "Pause new jobs"
        pause.isEnabled = shown.canPause
        let buttons = NSStackView(views: [pause, page])
        stack.addArrangedSubview(buttons)
        stack.setCustomSpacing(12, after: stack.arrangedSubviews[stack.arrangedSubviews.count - 2])
        stack.setFrameSize(stack.fittingSize)
        stack.layoutSubtreeIfNeeded()
    }

    func refresh() {
        queue.async {
            let reading = read()
            DispatchQueue.main.async { self.apply(Shown(reading)) }
        }
    }

    @objc func togglePause() {
        let paused = !shown.paused
        queue.async {
            let failure = post(paused: paused)
            DispatchQueue.main.async {
                self.failure = failure
                self.refresh()
            }
        }
    }

    @objc func openPage() {
        menu.cancelTracking()
        NSWorkspace.shared.open(base)
    }

    func menuWillOpen(_ menu: NSMenu) {
        failure = nil
        refresh()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        self.item = item
        item.button?.image = NSImage(systemSymbolName: "square.stack.3d.up", accessibilityDescription: "Executor")
        item.button?.imagePosition = .imageLeading
        let panel = NSMenuItem()
        panel.view = stack
        menu.addItem(panel)
        menu.delegate = self
        item.menu = menu
        apply(Shown(read()))
        // .common, so it also runs while the menu is open.
        RunLoop.main.add(Timer(timeInterval: 5, repeats: true) { [weak self] _ in self?.refresh() }, forMode: .common)
    }
}

let app = NSApplication.shared
let icon = Icon()
if CommandLine.arguments.contains("--print") {
    icon.apply(Shown(read()))
    if CommandLine.arguments.contains("--press") {
        // The button's own action; its answer comes back through the main queue.
        icon.pause.performClick(nil)
        icon.queue.sync {}
        RunLoop.main.run(until: Date().addingTimeInterval(0.2))
        icon.queue.sync {}
        RunLoop.main.run(until: Date().addingTimeInterval(0.2))
    }
    print("title: \(icon.shown.title)")
    for case let label as NSTextField in icon.stack.arrangedSubviews { print(label.stringValue) }
    for button in [icon.pause, icon.page] { print("button: \(button.title)\(button.isEnabled ? "" : " (disabled)")") }
    exit(0)
}
app.setActivationPolicy(.accessory)
app.delegate = icon
app.run()
