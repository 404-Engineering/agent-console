import Foundation
import Observation
import LocalAuthentication
import AgentConsoleKit

// MARK: Authentication

nonisolated enum AuthResult: Equatable, Sendable {
    case success
    case failed(String)
}

/// Asks the person at the Mac to prove they are the owner before a Tier 2+ confirm.
protocol Authenticator {
    func authenticate(reason: String) async -> AuthResult
}

/// Touch ID, or the Mac's password where there is no Touch ID (`.deviceOwnerAuthentication` falls
/// back by itself). A **new** `LAContext` every time, with no reuse window: an approval is never cached.
struct DeviceOwnerAuthenticator: Authenticator {
    func authenticate(reason: String) async -> AuthResult {
        let context = LAContext()
        context.touchIDAuthenticationAllowableReuseDuration = 0
        var error: NSError?
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) else {
            return .failed(error?.localizedDescription ?? "This Mac can't check who is at it.")
        }
        do {
            let ok = try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
            return ok ? .success : .failed("Not confirmed.")
        } catch {
            return .failed("Not confirmed: \(error.localizedDescription)")
        }
    }
}

// MARK: The flow

/// One open confirmation: the bridge's pending action and what the sheet shows.
struct ConfirmSheetState: Identifiable, Equatable {
    var pending: PendingActionInfo
    var server: String
    var content: ConfirmContent
    /// Local clock times worked out from the bridge's offsets, so a clock difference between the Mac
    /// and the server can't shorten or stretch them.
    var deadline: Date
    var notBefore: Date
    var id: String { pending.id }
    var needsTypedName: Bool { content.typedNameHint != nil }
}

/// Runs control actions for one screen: request, then (Tier 2+) the confirm sheet, Touch ID and the
/// confirm. Holds no approval between actions: every confirm asks the authenticator again.
@Observable
final class ControlFlow {
    var sheet: ConfirmSheetState?
    /// The last result line ("Sent ..." or a failure).
    var status: String?
    var failure: ControlFailure?
    var busy = false
    /// 429: no sends until then.
    var retryUntil: Date?
    /// Set after Edit: Owner types what to do instead, once the agent is idle.
    var editHint = false

    @ObservationIgnored private let writesProvider: () -> BridgeWrites
    @ObservationIgnored let authenticator: Authenticator
    @ObservationIgnored let now: () -> Date
    /// Called when a write answers 404 with no code: the bridge has no write routes (read-only).
    @ObservationIgnored var onReadOnly: (String) -> Void = { _ in }

    var writes: BridgeWrites { writesProvider() }

    init(writes: @escaping () -> BridgeWrites, authenticator: Authenticator = DeviceOwnerAuthenticator(),
         now: @escaping () -> Date = { Date() }) {
        self.writesProvider = writes
        self.authenticator = authenticator
        self.now = now
    }

    convenience init(writes: BridgeWrites, authenticator: Authenticator = DeviceOwnerAuthenticator(),
                     now: @escaping () -> Date = { Date() }) {
        self.init(writes: { writes }, authenticator: authenticator, now: now)
    }

    func isRateLimited(at t: Date) -> Bool { retryUntil.map { $0 > t } ?? false }

    // MARK: Requests

    /// Composer text. Returns true when the text went (Tier 1) or a confirm sheet opened.
    @discardableResult
    func sendText(_ text: String, to row: SessionRow) async -> Bool {
        if let refusal = ControlRules.textRefusal(row.session) { fail(ControlFailure(code: nil, text: refusal)); return false }
        if let bad = ControlRules.validateText(text) { fail(ControlFailure(code: nil, text: bad)); return false }
        return await request(row) { try await self.writes.inputText(row.key.server, row.key.terminalId, text) }
    }

    @discardableResult
    func sendKey(_ key: ControlKey, to row: SessionRow) async -> Bool {
        if let refusal = ControlRules.keyRefusal(key, row.session) { fail(ControlFailure(code: nil, text: refusal)); return false }
        return await request(row) { try await self.writes.inputKeys(row.key.server, row.key.terminalId, [key.wire]) }
    }

    /// Approve, Edit or Reject: always `/v1/approve` with the card's hash as given (never typed keys).
    @discardableResult
    func answerPrompt(_ option: PromptOption, card: PromptCard, row: SessionRow, edit: Bool = false) async -> Bool {
        editHint = false
        let ok = await request(row, secret: card.secretSuspected) {
            try await self.writes.approve(row.key.server, row.key.terminalId, option.key, card.promptHash)
        }
        if ok && edit { editHint = true }
        return ok
    }

    private func request(_ row: SessionRow, secret: Bool = false,
                         _ call: @escaping () async throws -> ControlOutcome) async -> Bool {
        guard !busy, !isRateLimited(at: now()) else { return false }
        busy = true
        defer { busy = false }
        failure = nil
        status = nil
        do {
            switch try await call() {
            case .sent(let r):
                status = "Sent. " + (r.note ?? "Watch the pane.")
            case .pending(let p):
                openSheet(p, row: row, secret: secret)
            }
            return true
        } catch {
            handle(error, server: row.key.server)
            return false
        }
    }

    private func openSheet(_ p: PendingActionInfo, row: SessionRow, secret: Bool) {
        let t = now()
        let created = p.createdAt ?? p.expiresAt - 60
        let deadline = t.addingTimeInterval(max(0, p.expiresAt - created))
        let notBefore = t.addingTimeInterval(max(0, (p.confirmNotBefore ?? created) - created))
        let content = ConfirmContent(pending: p, server: row.key.server, sessionName: row.displayName,
                                     secretSuspected: secret, isAgentPane: ControlRules.isAgent(row.session))
        sheet = ConfirmSheetState(pending: p, server: row.key.server, content: content, deadline: deadline, notBefore: notBefore)
    }

    // MARK: Confirm

    /// Confirms the open sheet. `currentCard` is the session's prompt card **now** (from the live row):
    /// an approval whose prompt has changed since is refused here, before Touch ID and before any send.
    func confirm(typedName: String?, currentCard: PromptCard?) async {
        guard let s = sheet, !busy else { return }
        let t = now()
        if t >= s.deadline {
            sheet = nil
            fail(ControlFailure(code: .expired, text: ControlFailure.text(for: .expired, status: 410, body: nil)))
            return
        }
        if t < s.notBefore {
            failure = ControlFailure(code: .tooEarly, text: "Wait until the countdown ends (sensitive actions wait 5 s).")
            return
        }
        if s.needsTypedName, (typedName ?? "").trimmingCharacters(in: .whitespaces).isEmpty {
            failure = ControlFailure(code: nil, text: s.content.typedNameHint ?? "Type the name.")
            return
        }
        if s.pending.action == .approve, let asked = s.pending.promptHash, currentCard?.promptHash != asked {
            sheet = nil
            fail(ControlFailure(code: .promptChanged, text: ControlFailure.text(for: .promptChanged, status: 409, body: nil)))
            return
        }
        busy = true
        defer { busy = false }
        // Fresh every time; a failed or cancelled check sends nothing and leaves the pending as it is.
        let reason = "confirm: \(s.content.title) to \(s.content.target)"
        switch await authenticator.authenticate(reason: reason) {
        case .failed(let why):
            failure = ControlFailure(code: nil, text: why + " Nothing was sent.")
            return
        case .success:
            break
        }
        // Dismissed (so cancelled) while Touch ID was up: don't confirm a pending that was just cancelled.
        guard sheet?.id == s.id else { return }
        // The bridge uses a pending up on any confirm attempt, right or wrong.
        sheet = nil
        do {
            let typed = s.needsTypedName ? typedName?.trimmingCharacters(in: .whitespaces) : nil
            switch try await writes.confirm(s.server, s.pending.id, s.pending.hash, typed) {
            case .sent(let r): status = "Sent. " + (r.note ?? "Watch the pane.")
            case .done(let r): status = "Done" + (r.outputFirstLine.map { ": \($0)" } ?? ".")
            }
            failure = nil
        } catch {
            handle(error, server: s.server)
        }
    }

    /// Closes the sheet without confirming, and tells the bridge to end the pending now
    /// (`POST /v1/pending/<id>/cancel`) instead of letting it expire after 60 s. The sheet closes at once;
    /// if the call fails, the status line says so (the pending then still expires by itself).
    /// Returns the task that makes the call, so a test can wait for it.
    @discardableResult
    func cancelSheet() -> Task<Void, Never>? {
        guard let s = sheet else { return nil }
        sheet = nil
        status = "Not sent."
        // Already expired on the Mac's clock: the bridge has dropped it, so there is nothing to cancel.
        if now() >= s.deadline { return nil }
        return Task { [weak self] in
            guard let self else { return }
            do {
                _ = try await self.writes.cancelPending(s.server, s.pending.id, s.pending.hash)
            } catch {
                // 404 (no such pending) and 410 (expired) mean it is gone already: nothing to report.
                if case BridgeError.http(let code, _)? = error as? BridgeError, code == 404 || code == 410 { return }
                let why = ControlFailure.from(error).text
                self.status = "Not sent. The bridge could not cancel it (\(why)); it expires by itself within 60 s."
            }
        }
    }

    /// What the sheet's binding calls when the system or the person changes the item: a nil (Esc, click
    /// away) is a dismissal and takes the Cancel button's path. A no-op when no sheet is open any more
    /// (after a confirm or an expiry), so the cancel call is made once and never after those.
    func sheetWasSet(to value: ConfirmSheetState?) {
        if value == nil { cancelSheet() } else { sheet = value }
    }

    // MARK: Waiting answers (Tier 1: no pending step)

    @discardableResult
    func answerWaiting(_ row: WaitingRow, answer: String, tellSession: Bool) async -> Bool {
        if let bad = ControlRules.validateAnswer(answer) { fail(ControlFailure(code: nil, text: bad)); return false }
        guard !busy, !isRateLimited(at: now()) else { return false }
        busy = true
        defer { busy = false }
        failure = nil
        status = nil
        do {
            let r = try await writes.answer(row.server, row.item.id, answer.trimmingCharacters(in: .whitespaces), tellSession)
            var line = "Answered \"\(r.item.answer ?? answer)\"."
            if let tell = r.tell, tell.requested {
                if tell.sent { line += " The session was told." }
                else {
                    let why = ControlFailure.text(for: tell.code, status: 200, body: nil)
                    line += " The session was not told: " + (tell.code == nil ? (tell.message ?? "unknown reason.") : why)
                }
            }
            status = line
            return true
        } catch {
            handle(error, server: row.server)
            return false
        }
    }

    // MARK: Failures

    private func fail(_ f: ControlFailure) {
        failure = f
        status = nil
    }

    private func handle(_ error: Error, server: String) {
        let f = ControlFailure.from(error)
        if let s = f.retryAfter { retryUntil = now().addingTimeInterval(TimeInterval(s)) }
        if case BridgeError.http(404, let body)? = error as? BridgeError, body?.code == nil { onReadOnly(server) }
        fail(f)
    }
}
