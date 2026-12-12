import SwiftUI
import WebKit
import CoreText

// The app speaks the meeting board's language (frontend/src/dashboard.css, join.css): a dark bar and a
// dark left column for what goes to Sparkie, a white sheet on the right for what it reports back.
// One accent marks Sparkie being active, ended meetings are grey, failures red. Thin rules, 3 pt
// corners, text links. No pills, dots, cards or motion.
extension Color {
    init(hex: UInt32) { self.init(red:Double(hex >> 16 & 255)/255, green:Double(hex >> 8 & 255)/255, blue:Double(hex & 255)/255) }
}
let dark = Color(hex:0x141414), dark2 = Color(hex:0x1f1f1f), onDark = Color(hex:0xf2f2ee), dim = Color(hex:0x9b9b95)
let ink = Color(hex:0x1b1b1b), soft = Color(hex:0x55554f), mute = Color(hex:0x85857e), line = Color(hex:0xe2e2dd)
let ruleDark = Color(hex:0x2f2f2c), fieldEdge = Color(hex:0x3a3a36), faint = Color(hex:0x5c5c57)
let accent = Color(hex:0xd9481f), bad = Color(hex:0xb42318), badOnDark = Color(hex:0xff8a70)

/// The board's typeface when the app carries it, the system's otherwise. Chinese falls through to PingFang either way.
enum Face {
    static let family = "Schibsted Grotesk"
    static let loaded: Bool = {
        for url in Bundle.main.urls(forResourcesWithExtension:"ttf",subdirectory:nil) ?? [] {
            CTFontManagerRegisterFontsForURL(url as CFURL,.process,nil)
        }
        return NSFontManager.shared.availableFontFamilies.contains(family)
    }()
}
func face(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font {
    Face.loaded ? Font.custom(Face.family,fixedSize:size).weight(weight) : Font.system(size:size,weight:weight)
}

struct Mark: View {
    var body: some View {
        ZStack {
            ForEach(0..<6) { i in
                Capsule().fill(accent).frame(width:5,height:30).rotationEffect(.degrees(Double(i)*30))
            }
            HStack(spacing:3) {
                Capsule().frame(width:3,height:7)
                Capsule().frame(width:3,height:7)
            }.foregroundStyle(.white)
        }.frame(width:32,height:32)
    }
}
struct Board: NSViewRepresentable {
    let url: URL
    func makeNSView(context: Context) -> WKWebView {
        let view = WKWebView()
        view.load(URLRequest(url:url))
        return view
    }
    func updateNSView(_ view: WKWebView, context: Context) {}
}
/// An action written as a word with a rule under it, as on the board's pages.
struct TextLink: ButtonStyle {
    var colour = ink
    var rule = line
    @Environment(\.isEnabled) private var enabled
    func makeBody(configuration: Configuration) -> some View { Word(configuration:configuration,colour:colour,rule:rule,enabled:enabled) }
    struct Word: View {
        let configuration: Configuration
        let colour: Color, rule: Color, enabled: Bool
        @State private var over = false
        var body: some View {
            configuration.label.foregroundStyle(colour).lineLimit(1).fixedSize()
                .padding(.bottom,2).overlay(alignment:.bottom) { Rectangle().fill(over && enabled ? colour : rule).frame(height:1) }
                .opacity(!enabled ? 0.4 : configuration.isPressed ? 0.6 : 1)
                .contentShape(Rectangle()).onHover { over = $0 }
        }
    }
}
/// The one filled button: light on the dark column.
struct Solid: ButtonStyle {
    @Environment(\.isEnabled) private var enabled
    func makeBody(configuration: Configuration) -> some View {
        configuration.label.font(face(15,.medium)).foregroundStyle(ink)
            .padding(.horizontal,20).padding(.vertical,10)
            .background(configuration.isPressed ? Color.white : onDark,in:RoundedRectangle(cornerRadius:3))
            .opacity(enabled ? 1 : 0.5)
    }
}
/// A labelled input on the dark column.
struct Entry: View {
    let label: String
    let hint: String
    @Binding var text: String
    var secret = false
    var lines = 1
    var focus: FocusState<Bool>.Binding
    var submit: () -> Void
    var body: some View {
        VStack(alignment:.leading,spacing:7) {
            Text(label).font(face(13)).foregroundStyle(dim)
            Group {
                if secret { SecureField("",text:$text) }
                else { TextField("",text:$text,axis:.vertical).lineLimit(1...lines) }
            }
            .textFieldStyle(.plain).font(face(16)).foregroundStyle(onDark).tint(onDark).focused(focus).onSubmit(submit)
            .accessibilityLabel(label)
            .background(alignment:.topLeading) { if text.isEmpty { Text(hint).font(face(16)).foregroundStyle(faint).allowsHitTesting(false) } }
            .padding(.horizontal,13).padding(.vertical,10)
            .background(dark2,in:RoundedRectangle(cornerRadius:3))
            .overlay(RoundedRectangle(cornerRadius:3).strokeBorder(focus.wrappedValue ? onDark : fieldEdge))
        }
    }
}
/// The interface language: the person's choice in Settings, or the system's.
enum Lang {
    static let key = "language"
    static var english: Bool {
        switch UserDefaults.standard.string(forKey:key) {
        case "en": return true
        case "zh": return false
        default: return !(Locale.preferredLanguages.first ?? "zh").hasPrefix("zh")
        }
    }
    static var locale: Locale { Locale(identifier:english ? "en_GB" : "zh-Hans") }
}
func t(_ zh: String, _ en: String) -> String { Lang.english ? en : zh }
/// What the service layer says in Chinese, in the interface language. Anything else passes through as it came.
func said(_ text: String) -> String {
    guard Lang.english else { return text }
    return ["无法启动本机服务，请检查 Sparkie 的安装位置。":"Could not start the local service. Check where Sparkie is installed.",
            "连接码已失效，请重新输入。":"That key no longer works. Enter it again.",
            "服务暂时不可用。":"The service is unavailable right now.",
            "本次已连接，连接码未存入钥匙串。":"Connected for now. The key was not saved to Keychain.",
            "正在恢复连接。会议可能仍在继续。":"Reconnecting. The meeting may still be running.",
            "正在连接会议服务，请稍候。":"Connecting to the meeting service.",
            "请输入 Zoom 或 Google Meet 邀请。":"Enter a Zoom or Google Meet invitation.",
            "未收到操作结果，请先查看会议状态再重试。":"No result came back. Check the meeting before trying again.",
            "剪贴板里没有会议链接。":"No meeting link on the clipboard."][text] ?? text
}
func stageText(_ meeting: Meeting) -> String {
    let names: [String:(String,String)] = [
        "starting":("正在启动","starting"), "joining":("正在加入","joining"),
        "waiting_for_host":("等待主持人开始会议","waiting for the host to start"),
        "waiting_room":("等待主持人准入","waiting to be admitted"),
        "waiting_for_you":("请先加入 Zoom 会议","join the Zoom meeting first"),
        "recording":("等待主持人允许录制","waiting for recording permission"),
        "live":("会中","in the meeting"), "stopping":("正在离开","leaving"),
        "ended":("已离会","left"), "failed":("连接失败","could not join")]
    guard let name = names[meeting.stage] else { return meeting.status }
    return t(name.0,name.1)
}
@MainActor func statusText(_ model: Meetings) -> String {
    if model.needsKey { return t("等待连接","Not connected") }
    if !model.online { return model.problem.isEmpty ? t("正在连接","Connecting") : t("重新连接中","Reconnecting") }
    return model.current.isEmpty ? t("已连接","Connected") : t("\(model.current.count) 场进行中","\(model.current.count) active")
}
func when(_ date: Date) -> String {
    let time = date.formatted(Date.FormatStyle(locale:Lang.locale).hour(.twoDigits(amPM:.omitted)).minute())
    if Calendar.current.isDateInToday(date) { return t("今天 ","Today ") + time }
    if Calendar.current.isDateInYesterday(date) { return t("昨天 ","Yesterday ") + time }
    return date.formatted(Date.FormatStyle(locale:Lang.locale).month(.abbreviated).day()) + " " + time
}

struct Home: View {
    @ObservedObject var model: Meetings
    @Environment(\.openWindow) private var openWindow
    @Environment(\.openSettings) private var openSettings
    @AppStorage(Lang.key) private var language = "system"
    @State private var key = ""
    @State private var connectingZoom = false
    @FocusState private var editing: Bool
    @FocusState private var onPassword: Bool
    @FocusState private var onKey: Bool
    private var recent: [Meeting] {
        var seen = Set<String>()
        for m in model.current { seen.insert(m.platform + m.number) }
        return model.meetings.filter { !$0.active && seen.insert($0.platform + $0.number).inserted }
    }
    var canSend: Bool { model.online && !model.busy && !model.draft.trimmingCharacters(in:.whitespacesAndNewlines).isEmpty }
    /// Whether this host takes a second meeting while one is running.
    var oneAtATime: Bool { !model.current.isEmpty && (model.snapshot?.privateHost == true || model.current.contains { $0.managed == true }) }
    var body: some View {
        VStack(spacing:0) {
            bar
            HStack(spacing:0) {
                ScrollView { send }.frame(width:372).frame(maxHeight:.infinity).background(dark)
                sheet.frame(maxWidth:.infinity,maxHeight:.infinity,alignment:.topLeading).background(Color.white)
            }
        }
        .frame(minWidth:880,idealWidth:1040,minHeight:540,idealHeight:640)
        .background(dark).ignoresSafeArea()
        .environment(\.locale,Lang.locale).preferredColorScheme(.dark).id(language)
        .onAppear { editing = true }
        .onChange(of:model.draft) { _, _ in model.password = ""; model.notice = "" }
    }
    // MARK: the bar: who we are, how the service is, the Zoom account
    var bar: some View {
        HStack(spacing:22) {
            HStack(spacing:9) {
                Mark().scaleEffect(0.62).frame(width:20,height:20)
                Text("Sparkie").font(face(18,.semibold)).foregroundStyle(onDark)
            }
            Spacer()
            Group {
                Text(statusText(model)).foregroundStyle(model.online || model.needsKey ? dim : badOnDark)
                if !model.needsKey && model.snapshot?.account.configured == true && model.snapshot?.account.signedIn == false {
                    if connectingZoom { Button(t("粘贴授权回调","Paste callback URL"),action:pasteCallback) }
                    Button(t("连接 Zoom 账号","Connect Zoom"),action:connectZoom)
                }
                Button(t("设置","Settings")) { openSettings() }
            }.font(face(14)).buttonStyle(TextLink(colour:onDark,rule:faint))
        }
        .padding(.leading,88).padding(.trailing,26).frame(height:52)
        .overlay(alignment:.bottom) { Rectangle().fill(Color(hex:0x2a2a2a)).frame(height:1) }
    }
    // MARK: the dark column: what goes to Sparkie
    var send: some View {
        VStack(alignment:.leading,spacing:20) {
            if model.needsKey {
                Text(t("连接到你的 Sparkie 服务","Connect to your Sparkie service")).font(face(26,.medium)).foregroundStyle(onDark)
                Entry(label:t("服务连接码","Access key"),hint:"",text:$key,secret:true,focus:$onKey,submit:connect)
                Button(t("连接","Connect"),action:connect).buttonStyle(Solid()).disabled(key.isEmpty).keyboardShortcut(.defaultAction)
                if !model.problem.isEmpty { Text(said(model.problem)).font(face(14)).foregroundStyle(badOnDark).textSelection(.enabled) }
            } else {
                Text(t("让 Sparkie 参加一场会议","Send Sparkie to a meeting")).font(face(26,.medium)).foregroundStyle(onDark)
                VStack(alignment:.leading,spacing:7) {
                    Entry(label:t("会议链接或会议号","Meeting link or ID"),hint:t("Zoom 或 Google Meet","Zoom or Google Meet"),text:$model.draft,lines:4,focus:$editing,submit:send_)
                    HStack(spacing:16) {
                        if model.zoom || model.meet {
                            Text(model.meet ? t("Google Meet 会议","Google Meet") : t("Zoom 会议","Zoom")).foregroundStyle(dim)
                        } else if !model.draft.isEmpty {
                            Text(t("还没认出这场会议","Not a meeting link yet")).foregroundStyle(dim)
                        }
                        Spacer()
                        if model.draft.isEmpty { Button(t("从剪贴板粘贴","Paste from clipboard")) { model.paste(); editing = true } }
                        else { Button(t("清空","Clear")) { model.draft = ""; editing = true } }
                    }.font(face(13)).buttonStyle(TextLink(colour:onDark,rule:faint))
                }
                if model.zoom && !model.meet && !model.draft.lowercased().contains("pwd=") {
                    Entry(label:t("会议密码（可选）","Passcode (optional)"),hint:"",text:$model.password,secret:true,focus:$onPassword,submit:send_)
                }
                Button(t("邀请入会","Send Sparkie"),action:send_).buttonStyle(Solid()).disabled(!canSend)
                    .keyboardShortcut(.return,modifiers:.command).help("⌘↩")
                if !model.notice.isEmpty {
                    Text(said(model.notice)).font(face(14)).foregroundStyle(badOnDark).textSelection(.enabled).fixedSize(horizontal:false,vertical:true)
                }
                if !model.online && !model.problem.isEmpty {
                    VStack(alignment:.leading,spacing:8) {
                        Text(said(model.problem)).foregroundStyle(badOnDark).fixedSize(horizontal:false,vertical:true)
                        Button(t("重新连接","Reconnect")) { model.bootIfNeeded(); Task { await model.sync() } }.buttonStyle(TextLink(colour:onDark,rule:faint))
                    }.font(face(14))
                }
                VStack(alignment:.leading,spacing:6) {
                    if oneAtATime { Text(t("这台主机一次参加一场会议。当前会议结束后再邀请下一场。","This host joins one meeting at a time. Send the next one after this one ends.")) }
                    Text(t("Sparkie 会转写并发言，请先征得与会者同意。","Sparkie transcribes and speaks. Get everyone’s consent first."))
                }.font(face(13)).foregroundStyle(dim).fixedSize(horizontal:false,vertical:true)
                    .frame(maxWidth:.infinity,alignment:.leading).padding(.top,14).overlay(alignment:.top) { Rectangle().fill(ruleDark).frame(height:1) }
            }
        }.padding(.leading,26).padding(.trailing,28).padding(.top,30).padding(.bottom,26).frame(maxWidth:.infinity,alignment:.leading)
    }
    // MARK: the white sheet: what Sparkie reports back
    var sheet: some View {
        VStack(alignment:.leading,spacing:0) {
            HStack(alignment:.firstTextBaseline,spacing:14) {
                Text(t("会议","Meetings")).font(face(22,.semibold)).foregroundStyle(ink)
                if !model.current.isEmpty {
                    (Text("\(model.current.count)").fontWeight(.semibold).foregroundColor(accent) + Text(t(" 场进行中"," active"))).font(face(14)).foregroundStyle(mute)
                }
                Spacer()
            }.padding(.bottom,9).overlay(alignment:.bottom) { Rectangle().fill(ink).frame(height:2) }
            ScrollView {
                VStack(alignment:.leading,spacing:0) {
                    if let last = model.restored, model.online {
                        HStack(alignment:.firstTextBaseline,spacing:18) {
                            (Text(t("上次会议 ","Last meeting ")) + Text(last).foregroundColor(ink)).foregroundStyle(soft)
                            Spacer()
                            Button(t("填入","Use")) { model.draft = last; model.dismissRestore(); editing = true }
                            Button(t("忽略","Dismiss")) { model.dismissRestore() }
                        }.font(face(15)).monospacedDigit().buttonStyle(TextLink()).padding(.vertical,14)
                            .overlay(alignment:.bottom) { Rectangle().fill(line).frame(height:1) }
                    }
                    ForEach(model.current) { row($0) }
                    ForEach(recent) { row($0) }
                    if model.meetings.isEmpty {
                        Text(model.needsKey ? t("连接后，这里会列出你的会议。","Your meetings appear here once connected.") : t("还没有会议。在左侧粘贴一个会议链接开始。","No meetings yet. Paste a meeting link on the left to start."))
                            .font(face(16)).foregroundStyle(mute).padding(.vertical,22)
                    }
                }
            }
        }.padding(.horizontal,28).padding(.top,20)
    }
    func row(_ meeting: Meeting) -> some View {
        let state = meeting.active ? accent : meeting.stage == "failed" ? bad : soft
        return VStack(alignment:.leading,spacing:5) {
            HStack(alignment:.firstTextBaseline,spacing:22) {
                Text(meeting.number).font(face(19,meeting.active ? .semibold : .medium)).foregroundStyle(meeting.active ? ink : mute)
                    .monospacedDigit().textSelection(.enabled)
                Spacer()
                Group {
                    if meeting.active { Text(meeting.date,style:.timer).foregroundStyle(accent).fontWeight(.medium) }
                    else { Text(when(meeting.date)).foregroundStyle(mute) }
                }.font(face(15)).monospacedDigit().fixedSize()
                HStack(spacing:16) {
                    if meeting.active {
                        if let path = meeting.boardUrl, model.localRoot != nil { Button(t("看板","Board")) { openWindow(id:"board",value:path) } }
                        Button(t("离会","Leave")) { Task { await model.act("stop",["id":meeting.id]) } }.disabled(meeting.stage == "stopping")
                    } else {
                        Button(t("编辑","Edit")) { model.draft = meeting.number; model.password = ""; editing = true }
                        Button(t("重新加入","Rejoin")) { Task { await model.act("retry",["id":meeting.id]) } }
                    }
                }.font(face(15)).buttonStyle(TextLink()).disabled(!model.online || model.busy)
            }
            Text(meeting.provider + t("，",", ") + stageText(meeting)).font(face(15,meeting.active || meeting.stage == "failed" ? .medium : .regular)).foregroundStyle(state)
            if let hint = meeting.error ?? (meeting.stage == "joining" ? meeting.hint : nil) {
                Text(hint).font(face(14)).foregroundStyle(mute).lineLimit(3).fixedSize(horizontal:false,vertical:true)
                    .textSelection(.enabled).frame(maxWidth:560,alignment:.leading)
            }
        }.padding(.vertical,14).overlay(alignment:.bottom) { Rectangle().fill(line).frame(height:1) }
    }
    func connect() {
        guard !key.isEmpty else { return }
        Task { await model.connect(key); key = "" }
    }
    func connectZoom() {
        if let url = URL(string:model.origin + "/api/zoom/login") {
            connectingZoom = true
            NSWorkspace.shared.open(url)
        }
    }
    func pasteCallback() {
        if let url = NSPasteboard.general.string(forType:.string) { Task { await model.act("callback",["url":url]) } }
    }
    func send_() {
        guard canSend else { return }
        Task { await model.act("sessions",["meeting":model.draft,"passcode":model.password]) }
    }
}

/// Settings: the language, and how this copy of the app is deployed.
struct Preferences: View {
    @ObservedObject var model: Meetings
    @AppStorage(Lang.key) private var language = "system"
    @State private var connectingZoom = false
    var local: Bool { model.localRoot != nil }
    var body: some View {
        VStack(alignment:.leading,spacing:28) {
            section(t("语言","Language")) {
                HStack(spacing:24) {
                    choice("system",t("跟随系统","Same as the system"))
                    choice("zh","中文")
                    choice("en","English")
                    Spacer()
                }.padding(.vertical,12).overlay(alignment:.bottom) { Rectangle().fill(line).frame(height:1) }
            }
            section(t("服务","Service")) {
                fact(t("运行在","Runs on"),local ? t("这台 Mac","This Mac") : t("私有服务器","A private server"))
                fact(t("地址","Address"),model.origin)
                fact(t("状态","Status"),statusText(model)) {
                    Button(t("刷新","Refresh")) { Task { await model.sync() } }.disabled(model.needsKey)
                }
                if let routes = model.snapshot?.backends {
                    fact(t("Zoom 通过","Zoom joins through"),route(routes["zoom"]))
                    fact(t("Google Meet 通过","Google Meet joins through"),route(routes["meet"]))
                }
                if let snapshot = model.snapshot {
                    fact(t("同时进行","At once"),snapshot.privateHost == true ? t("一次一场会议","One meeting at a time") : t("可以同时多场","Several meetings"))
                }
                fact(t("看板","Board"),local ? t("可用","Available") : t("这种部署不提供","Not available in this deployment"))
                if !local { fact(t("连接码","Access key"),model.needsKey ? t("需要输入","Needed") : t("已保存","Saved")) }
            }
            if model.snapshot?.account.configured == true {
                section(t("Zoom 账号","Zoom account")) {
                    if model.snapshot?.account.signedIn == true {
                        fact(t("状态","Status"),t("已连接","Connected")) {
                            Button(t("断开","Disconnect")) { Task { await model.act("logout",[:]) } }
                                .disabled(!model.online || model.busy || !model.current.isEmpty)
                        }
                    } else {
                        fact(t("状态","Status"),t("未连接","Not connected")) {
                            if connectingZoom {
                                Button(t("粘贴授权回调","Paste callback URL")) {
                                    if let url = NSPasteboard.general.string(forType:.string) { Task { await model.act("callback",["url":url]) } }
                                }
                            }
                            Button(t("连接","Connect")) {
                                if let url = URL(string:model.origin + "/api/zoom/login") { connectingZoom = true; NSWorkspace.shared.open(url) }
                            }
                        }
                    }
                }
            }
            Text("Sparkie " + (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "")).font(face(13)).foregroundStyle(mute)
        }
        .padding(.horizontal,30).padding(.top,26).padding(.bottom,24).frame(width:580,alignment:.leading)
        .background(Color.white).preferredColorScheme(.light).environment(\.locale,Lang.locale).id(language)
    }
    func route(_ name: String?) -> String {
        switch name {
        case "native": return t("主机上的 Zoom 应用组件","The Zoom SDK on the host")
        case "browser": return t("主机上的浏览器","A browser on the host")
        case "attendee": return t("托管的会议机器人","A managed meeting bot")
        default: return name ?? ""
        }
    }
    func section(_ title: String, @ViewBuilder _ rows: () -> some View) -> some View {
        VStack(alignment:.leading,spacing:0) {
            Text(title).font(face(17,.semibold)).foregroundStyle(ink).padding(.bottom,8)
                .frame(maxWidth:.infinity,alignment:.leading).overlay(alignment:.bottom) { Rectangle().fill(ink).frame(height:2) }
            rows()
        }
    }
    func fact(_ label: String, _ value: String) -> some View { fact(label,value) { EmptyView() } }
    func fact(_ label: String, _ value: String, @ViewBuilder _ actions: () -> some View) -> some View {
        HStack(alignment:.firstTextBaseline,spacing:16) {
            Text(label).foregroundStyle(soft).frame(width:190,alignment:.leading)
            Text(value).foregroundStyle(ink).textSelection(.enabled).lineLimit(2)
            Spacer()
            actions()
        }.font(face(14)).buttonStyle(TextLink()).padding(.vertical,11)
            .overlay(alignment:.bottom) { Rectangle().fill(line).frame(height:1) }
    }
    func choice(_ value: String, _ name: String) -> some View {
        Button { language = value } label: {
            Text(name).font(face(15,language == value ? .medium : .regular)).foregroundStyle(language == value ? ink : mute)
                .padding(.bottom,4).overlay(alignment:.bottom) { Rectangle().fill(language == value ? ink : Color.clear).frame(height:2) }
                .contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityAddTraits(language == value ? .isSelected : [])
    }
}

@main struct Sparkie: App {
    @StateObject private var model = Meetings.shared
    @Environment(\.openWindow) private var openWindow
    @AppStorage(Lang.key) private var language = "system"
    var body: some Scene {
        Window("Sparkie",id:"home") {
            Home(model:model).onAppear { model.start() }
        }.windowStyle(.hiddenTitleBar).defaultSize(width:1040,height:640)
        Settings { Preferences(model:model) }
        WindowGroup(t("会议看板","Meeting board"),id:"board",for:String.self) { path in
            if let path = path.wrappedValue, path.hasPrefix("/dashboard.html?"), let url = URL(string:model.origin + path) {
                Board(url:url).frame(minWidth:640,minHeight:360)
            }
        }.defaultSize(width:1120,height:630)
        MenuBarExtra {
            Button(t("打开 Sparkie","Open Sparkie")) { openWindow(id:"home"); NSApp.activate(ignoringOtherApps:true) }
            Button(t("粘贴会议邀请","Paste a meeting invitation")) { model.paste(); openWindow(id:"home"); NSApp.activate(ignoringOtherApps:true) }
            Divider()
            Text(statusText(model))
            ForEach(model.current) { m in
                Button(t("离开 ","Leave ") + m.provider + " " + m.number) { Task { await model.act("stop",["id":m.id]) } }.disabled(!model.online || model.busy)
            }
            Button(t("刷新连接","Refresh")) { Task { await model.sync() } }
            Divider()
            Button(t("退出 Sparkie（保留会中连接）","Quit Sparkie (meetings keep running)")) { NSApp.terminate(nil) }
        } label: {
            Image(systemName:model.current.isEmpty ? "waveform.circle" : "waveform.circle.fill").id(language)
        }
    }
}
