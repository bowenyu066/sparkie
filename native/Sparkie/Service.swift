import SwiftUI
import Security

struct Meeting: Decodable, Identifiable {
    let id, platform, number, stage, label: String
    let error, hint, boardUrl, reason: String?
    let managed: Bool?
    let startedAt: Double
    var active: Bool { !["ended", "failed"].contains(stage) }
    var provider: String { ["zoom":"Zoom", "meet":"Google Meet", "feishu":"Feishu", "tencent":"Tencent Meeting"][platform] ?? platform }
    var date: Date { Date(timeIntervalSince1970: startedAt / 1000) }
    var status: String {
        ["starting":"正在启动", "joining":"正在加入", "waiting_for_host":"等待主持人开始会议",
         "waiting_room":"等待主持人准入", "waiting_for_you":"请先加入 Zoom 会议",
         "recording":"等待主持人允许录制", "live":"会中", "stopping":"正在离开",
         "ended":"已离会", "failed":"连接失败"][stage] ?? label
    }
}
struct Snapshot: Decodable {
    struct Account: Decodable { let signedIn, configured: Bool }
    let account: Account
    let sessions: [Meeting]
    let backends: [String:String]?
    let privateHost: Bool?
}

struct ServiceFailure: Error, Decodable { let error: String }

struct Access {
    let host: String
    var query: [String:Any] {
        [kSecClass as String:kSecClassGenericPassword, kSecAttrService as String:"app.sparkie.meetings", kSecAttrAccount as String:host]
    }
    // The operator's Mac already has the pairing credential. Only use it for
    // the exact origin in the user's installed launch agent.
    func localHostKey() -> String? {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let file = home.appendingPathComponent("Library/LaunchAgents/app.sparkie.meeting-host.plist")
        guard let data = try? Data(contentsOf:file),
              let config = try? PropertyListSerialization.propertyList(from:data, format:nil) as? [String:Any],
              let env = config["EnvironmentVariables"] as? [String:String],
              env["SPARKIE_HOST_ORIGIN"] == host else { return nil }
        let key = home.appendingPathComponent("Library/Application Support/Sparkie/MeetingHost/access")
        return try? String(contentsOf:key, encoding:.utf8).trimmingCharacters(in:.whitespacesAndNewlines)
    }
    func read() -> String {
        var request = query
        request[kSecReturnData as String] = true
        var item: CFTypeRef?
        guard SecItemCopyMatching(request as CFDictionary, &item) == errSecSuccess, let data = item as? Data else { return "" }
        return String(decoding: data, as: UTF8.self)
    }
    func save(_ value: String) -> Bool {
        let fields = [kSecValueData as String:Data(value.utf8)]
        let result = SecItemUpdate(query as CFDictionary, fields as CFDictionary)
        if result == errSecItemNotFound {
            return SecItemAdd(query.merging(fields) { _, new in new } as CFDictionary, nil) == errSecSuccess
        }
        return result == errSecSuccess
    }
}

@MainActor final class Meetings: ObservableObject {
    static let shared = Meetings()
    let origin: String
    let localRoot: String?
    let access: Access
    private let session: URLSession
    private var token = ""
    private var connectedOnce = false
    private var nextStart = Date.distantPast
    private var boot: Process?
    private var revision = 0
    private var refreshing = false
    private var polling: Task<Void,Never>?
    @Published var snapshot: Snapshot?
    @Published var online = false
    @Published var problem = ""
    @Published var notice = ""
    @Published var needsKey = false
    @Published var draft = ""
    @Published var password = ""
    @Published var busy = false
    @Published var restored: String?
    var meetings: [Meeting] { snapshot?.sessions.filter { ["zoom","meet"].contains($0.platform) } ?? [] }
    var current: [Meeting] { meetings.filter(\.active) }
    var status: String { needsKey ? "等待连接" : online ? (current.isEmpty ? "已连接" : "\(current.count) 场进行中") : (problem.isEmpty ? "正在连接" : "重新连接中") }
    var zoom: Bool { draft.lowercased().contains("zoom") || draft.first?.isNumber == true && !draft.contains("meet.google.com") }
    var meet: Bool { draft.lowercased().contains("meet.google.com") || draft.range(of: #"(?i)^\s*[a-z]{3}-?[a-z]{4}-?[a-z]{3}\s*$"#, options:.regularExpression) != nil }
    var historyKey: String { "lastActive." + origin }
    init(info: [String:Any] = Bundle.main.infoDictionary ?? [:], session: URLSession = .shared) {
        self.session = session
        origin = info["ServiceOrigin"] as? String ?? "http://127.0.0.1:5178"
        localRoot = info["LocalRoot"] as? String
        access = Access(host: origin)
        if localRoot == nil { token = access.localHostKey() ?? access.read(); needsKey = token.isEmpty }
        restored = UserDefaults.standard.string(forKey: historyKey)
    }
    func start() {
        guard polling == nil else { return }
        polling = Task {
            while !Task.isCancelled {
                if !refreshing { await sync() }
                try? await Task.sleep(for: .seconds(online && current.isEmpty ? 4 : 1.5))
            }
        }
    }
    func bootIfNeeded() {
        guard let root = localRoot, boot?.isRunning != true, nextStart < Date() else { return }
        nextStart = Date().addingTimeInterval(20)
        let task = Process()
        task.executableURL = URL(fileURLWithPath: root + "/.venv/bin/python")
        task.arguments = ["-m","sparkie.cli","app","--services-only"]
        task.currentDirectoryURL = URL(fileURLWithPath: root)
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:\(NSHomeDirectory())/.local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")
        task.environment = env
        task.standardOutput = FileHandle.nullDevice
        task.standardError = FileHandle.nullDevice
        do { try task.run(); boot = task }
        catch { problem = "无法启动本机服务，请检查 Sparkie 的安装位置。" }
    }
    func request(_ path: String, _ body: [String:String]? = nil) async throws -> Data {
        guard let url = URL(string:origin + "/api/zoom/" + path) else { throw URLError(.badURL) }
        var req = URLRequest(url:url, cachePolicy:.reloadIgnoringLocalCacheData, timeoutInterval:body == nil ? 4 : 25)
        if localRoot == nil {
            guard url.scheme == "https" else { throw URLError(.secureConnectionFailed) }
            req.setValue("Bearer " + token, forHTTPHeaderField:"Authorization")
        }
        if let body {
            req.httpMethod = "POST"
            req.setValue(origin, forHTTPHeaderField:"Origin")
            req.setValue("application/json", forHTTPHeaderField:"Content-Type")
            req.httpBody = try JSONEncoder().encode(body)
        }
        let (data, response) = try await session.data(for:req)
        let code = (response as? HTTPURLResponse)?.statusCode ?? 0
        if code == 401 { needsKey = true; throw ServiceFailure(error:"连接码已失效，请重新输入。") }
        guard code == 200 else {
            throw (try? JSONDecoder().decode(ServiceFailure.self, from:data)) ?? ServiceFailure(error:"服务暂时不可用。")
        }
        return data
    }
    func connect(_ value: String) async {
        token = value.trimmingCharacters(in:.whitespacesAndNewlines)
        needsKey = false
        await sync()
        if online && !access.save(token) { notice = "本次已连接，连接码未存入钥匙串。" }
    }
    func sync() async {
        guard !needsKey else { return }
        refreshing = true
        revision += 1
        let version = revision
        defer { if version == revision { refreshing = false } }
        do {
            let data = try await request("sessions")
            let result = try JSONDecoder().decode(Snapshot.self, from:data)
            guard version == revision else { return }
            snapshot = result
            online = true
            connectedOnce = true
            problem = ""
            // Store only the number/code. Never persist invitations or passcodes.
            if let latest = current.first {
                restored = nil
                UserDefaults.standard.set(latest.number, forKey:historyKey)
            } else if let last = UserDefaults.standard.string(forKey:historyKey) {
                restored = meetings.contains(where: { $0.number == last }) ? nil : last
                if restored == nil { UserDefaults.standard.removeObject(forKey:historyKey) }
            }
        } catch {
            guard version == revision else { return }
            online = false
            problem = (error as? ServiceFailure)?.error ?? (connectedOnce ? "正在恢复连接。会议可能仍在继续。" : "正在连接会议服务，请稍候。")
            if !needsKey { bootIfNeeded() }
        }
    }
    func act(_ path: String, _ body: [String:String]) async {
        guard online && !busy else { return }
        if path == "sessions" && !zoom && !meet {
            notice = "请输入 Zoom 或 Google Meet 邀请。"
            return
        }
        busy = true
        defer { busy = false }
        notice = ""
        do {
            _ = try await request(path, body)
            if path == "sessions" { draft = ""; password = ""; dismissRestore() }
        } catch let error as ServiceFailure { notice = error.error }
        catch { notice = "未收到操作结果，请先查看会议状态再重试。" }
        await sync()
    }
    func dismissRestore() {
        restored = nil
        UserDefaults.standard.removeObject(forKey:historyKey)
    }
    func paste() {
        if let text = NSPasteboard.general.string(forType:.string), !text.isEmpty {
            password = ""; draft = text; notice = ""
        } else { notice = "剪贴板里没有会议链接。" }
    }
}
