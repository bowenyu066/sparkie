// swiftc native/Sparkie/Service.swift tests/MacRecovery.swift -o .runtime/test-recovery
import Foundation

final class TestConnection: URLProtocol {
    static var status = "live"
    static var writes = 0
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        if request.httpMethod == "POST" { Self.writes += 1 }
        if Self.status == "offline" {
            client?.urlProtocol(self,didFailWithError:URLError(.notConnectedToInternet))
            return
        }
        let meetings = Self.status == "reset" ? "[]" :
            #"[{"platform":"meet","number":"abc-defg-hij","id":"1","label":"Meeting","startedAt":1,"stage":"\#(Self.status)"}]"#
        let json = #"{"sessions":\#(meetings),"account":{"configured":false,"signedIn":false}}"#
        let response = HTTPURLResponse(url:request.url!,statusCode:200,httpVersion:nil,headerFields:nil)!
        client?.urlProtocol(self,didReceive:response,cacheStoragePolicy:.notAllowed)
        client?.urlProtocol(self,didLoad:Data(json.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main struct RecoveryTest {
    @MainActor static func main() async {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [TestConnection.self]
        let session = URLSession(configuration:configuration)
        let info = ["LocalRoot":"/invalid-test-root","ServiceOrigin":"http://localhost:53125"]
        let m = Meetings(info:info, session:session)
        defer { m.dismissRestore() }
        await m.sync()
        precondition(m.online && m.current.count == 1)
        TestConnection.status = "offline"
        await m.sync()
        precondition(!m.online && m.current.count == 1)
        await m.act("retry",["id":"1"])
        TestConnection.status = "live"
        await m.sync()
        precondition(m.online && m.current.first?.id == "1")
        let reopened = Meetings(info:info, session:session)
        await reopened.sync()
        precondition(reopened.online && reopened.current.count == 1)
        TestConnection.status = "reset"
        await reopened.sync()
        precondition(reopened.restored == "abc-defg-hij" && TestConnection.writes == 0)
        TestConnection.status = "failed"
        await reopened.sync()
        precondition(reopened.current.isEmpty && reopened.meetings[0].stage == "failed")
        await reopened.act("retry",["id":"1"])
        precondition(TestConnection.writes == 1)
        print("Connection loss, relaunch, service reset, manual retry passed")
    }
}
