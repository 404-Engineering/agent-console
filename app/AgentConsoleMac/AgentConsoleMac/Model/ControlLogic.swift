import Foundation
import AgentConsoleKit

// Pure rules for the control screens (MB3b). The bridge decides tiers and refuses what it must;
// these rules only decide what the app offers, and how a refusal reads. Nothing here sends anything.

// MARK: The gate

/// Whether the controls for one session are live, and if not, why. Live only when the session's
/// bridge said `read_only: false` on its last `/v1/state`, its link is up and its data is fresh.
nonisolated enum ControlGate: Equatable, Sendable {
    case live
    case preview
    case readOnly
    case notConfigured
    case unknown
    case disconnected
    case stale

    var isLive: Bool { self == .live }

    /// The note shown under the disabled controls.
    var note: String {
        switch self {
        case .live: ""
        case .preview: "Preview: control is off."
        case .readOnly: "This bridge is read-only, so control is off. Turning it on is the owner's choice (read_only: false)."
        case .notConfigured: "This server is not configured, so control is off."
        case .unknown: "Waiting for the bridge to say whether it takes control. Control is off until it does."
        case .disconnected: "The bridge is not connected, so control is off."
        case .stale: "This session's data is out of date, so control is off."
        }
    }

    /// - Parameters:
    ///   - readOnly: the bridge's `read_only` from its last `/v1/state` (nil: not read yet).
    ///   - link: the server's link state.
    ///   - stale: the session row is stale (server or session).
    ///   - preview: canned preview data (never live unless `previewWritable`).
    static func decide(readOnly: Bool?, link: LinkState, stale: Bool, preview: Bool = false,
                       previewWritable: Bool = false) -> ControlGate {
        if preview { return previewWritable ? .live : .preview }
        switch link {
        case .notConfigured: return .notConfigured
        case .down: return .disconnected
        case .up: break
        }
        guard let readOnly else { return .unknown }
        if readOnly { return .readOnly }
        if stale { return .stale }
        return .live
    }
}

// MARK: Keys

/// The key bar. `wire` is the bridge's key name (API.md section 5).
nonisolated enum ControlKey: String, CaseIterable, Identifiable, Sendable {
    case esc, ctrlC, up, down, tab, enter
    var id: String { rawValue }

    var label: String {
        switch self {
        case .esc: "Esc"
        case .ctrlC: "Ctrl+C"
        case .up: "↑"
        case .down: "↓"
        case .tab: "Tab"
        case .enter: "Enter"
        }
    }

    var wire: String {
        switch self {
        case .esc: "esc"
        case .ctrlC: "ctrl+c"
        case .up: "up"
        case .down: "down"
        case .tab: "tab"
        case .enter: "enter"
        }
    }

    /// While an agent is blocked on a prompt, only Esc and Ctrl+C go as keys (decision 14.28);
    /// everything else would answer the prompt, which is an approval.
    var allowedWhileBlocked: Bool { self == .esc || self == .ctrlC }
}

// MARK: What the session allows

nonisolated enum ControlRules {
    /// Agents that are blocked on a prompt (or the bridge's derived "blocked" states).
    static func isBlocked(_ s: Session) -> Bool {
        s.herdrStatus == .blocked || s.state == .blockedApproval
    }

    static func isAgent(_ s: Session) -> Bool { (s.agent ?? "").isEmpty == false }

    /// Why composer text can't go to this session now, or nil if it may (the bridge still decides).
    /// Text goes only to an idle or done agent (Tier 1) or to a plain shell pane (Tier 3).
    static func textRefusal(_ s: Session) -> String? {
        guard isAgent(s) else { return nil }
        if isBlocked(s) { return ControlText.blockedOnlyEscCtrlC }
        switch s.herdrStatus {
        case .idle?, .done?: return nil
        case nil where s.state == .idle || s.state == .done: return nil
        default: return ControlText.agentWorking   // working or unknown: the bridge says agent_busy
        }
    }

    /// Why this key can't go now, or nil.
    static func keyRefusal(_ key: ControlKey, _ s: Session) -> String? {
        if isBlocked(s) && !key.allowedWhileBlocked { return ControlText.blockedOnlyEscCtrlC }
        return nil
    }

    /// Checks the composer text the way the bridge will (1 to 4000 characters, no control characters
    /// except newline and tab), so an obviously bad send is not even made. Nil when fine.
    static func validateText(_ text: String) -> String? {
        if text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return "Type something to send." }
        if text.count > 4000 { return "At most 4000 characters (this is \(text.count))." }
        for u in text.unicodeScalars where u.properties.generalCategory == .control {
            if u != "\n" && u != "\t" { return "Control characters can't be sent (only newline and tab)." }
        }
        return nil
    }

    /// A waiting answer: one line, at most 1000 characters, no control characters, no `#` at the
    /// start or after a space (API.md section 8). Nil when fine.
    static func validateAnswer(_ answer: String) -> String? {
        let a = answer.trimmingCharacters(in: .whitespaces)
        if a.isEmpty { return "Type or pick an answer." }
        if a.count > 1000 { return "At most 1000 characters." }
        if a.unicodeScalars.contains(where: { $0.properties.generalCategory == .control }) {
            return "One line only, with no control characters."
        }
        if a.hasPrefix("#") || a.contains(" #") { return "An answer can't have # at the start or after a space." }
        return nil
    }
}

// MARK: Prompt options for Approve, Edit, Reject

/// Which prompt option each button sends. Claude Code's permission prompt is "1. Yes", "2. Yes, and
/// don't ask again ...", "3. No, and tell Claude what to do differently". Approve is the first "Yes";
/// Reject and Edit both take the "No" option (Edit then lets Owner type what to do instead, once the
/// agent is idle). A button whose option can't be found is not offered.
nonisolated struct PromptChoices: Equatable, Sendable {
    var approve: PromptOption?
    var reject: PromptOption?
    var edit: PromptOption?

    init(_ card: PromptCard) {
        let opts = card.options
        func label(_ o: PromptOption) -> String { o.label.lowercased().trimmingCharacters(in: .whitespaces) }
        approve = opts.first { label($0).hasPrefix("yes") } ?? (opts.count > 1 ? opts.first : nil)
        let no = opts.last { label($0).hasPrefix("no") }
        reject = no
        edit = opts.first { label($0).contains("tell claude") || label($0).contains("differently") } ?? no
        if approve == reject { approve = nil }
    }
}

// MARK: Error wording

nonisolated enum ControlText {
    static let agentWorking = "Agent is working: text refused. Wait until it is idle."
    static let blockedOnlyEscCtrlC = "Blocked agent: only Esc / Ctrl+C. Use Approve, Edit or Reject on the prompt."
}

/// A control or answer failure, in the words the screen shows.
nonisolated struct ControlFailure: Equatable, Sendable {
    var code: ErrorCode?
    var text: String
    /// 429: whole seconds to wait.
    var retryAfter: Int?
    /// 409 `prompt_changed`: the new card (masked) the bridge sent back.
    var newCard: PromptCard?

    static func from(_ error: Error) -> ControlFailure {
        guard let e = error as? BridgeError else {
            return ControlFailure(code: nil, text: String(describing: error))
        }
        switch e {
        case .rateLimited(let after, let body):
            let s = max(1, Int((body?.retryAfter ?? after).rounded(.up)))
            return ControlFailure(code: .rateLimited, text: "Too many sends from this Mac. Try again in \(s) s.", retryAfter: s)
        case .transport:
            return ControlFailure(code: nil, text: "The bridge could not be reached. Nothing is known to be sent.")
        case .decoding:
            return ControlFailure(code: nil, text: "The bridge's answer could not be read. Look at the pane before trying again.")
        case .invalidRequest(let m):
            return ControlFailure(code: nil, text: m)
        case .http(let status, let body):
            let code = e.code
            if code == .tooManyPending {
                return ControlFailure(code: code, text: "Too many unconfirmed actions open (10). Wait for one to expire, then try again.")
            }
            return ControlFailure(code: code, text: text(for: code, status: status, body: body),
                                  newCard: code == .promptChanged ? body?.promptCard : nil)
        }
    }

    static func text(for code: ErrorCode?, status: Int, body: ErrorBody?) -> String {
        switch code {
        case .otherDepartment?: return "This session is not in that department, so nothing was sent."
        case .deviceBusy?: return "This Mac already watches 6 terminals on that server. Close one and try again."
        case .tooManySockets?: return "This Mac has 4 live connections to that server already. Close one and try again."
        case .agentBusy?: return ControlText.agentWorking
        case .agentBlocked?, .useApprove?: return ControlText.blockedOnlyEscCtrlC
        case .promptChanged?: return "The prompt changed, so nothing was sent. Read the new one before you answer."
        case .unparseablePrompt?: return "The bridge can't read this prompt. Answer it at the terminal."
        case .unknownOption?: return "That option is not on the prompt any more. Nothing was sent."
        case .notBlocked?: return "The agent is no longer waiting on a prompt. Nothing was sent."
        case .notAgent?: return "This pane has no agent, so there is no prompt to approve."
        case .secretText?: return "That looks like a secret, so the bridge refused it. Nothing was sent."
        case .unknownPane?: return "That pane is not on this server any more."
        case .unknownDepartment?: return "That pane is in no department, so the bridge takes no input for it."
        case .noSuchPending?: return "That confirmation is not known to the bridge (it may have restarted). Start again."
        case .expired?: return "The 60 seconds to confirm ran out. Nothing was sent; start again."
        case .hashMismatch?: return "The confirmation did not match the request. Nothing was sent; start again."
        case .typedNameWrong?: return "The typed name was wrong. Nothing was sent; start again."
        case .tooEarly?: return "Confirmed too early (sensitive actions wait 5 s). Nothing was sent; start again."
        case .stateChanged?: return "The pane changed before sending, so nothing was sent. Look again."
        case .paneGone?: return "The pane is gone. Nothing was sent."
        case .herdrRefused?: return "herdr refused the input."
        case .herdrUnavailable?: return "herdr did not answer. The input may or may not have arrived: read the pane before trying again."
        case .notTier1?, .needsConfirmation?: return "That would need a confirmation, so nothing was sent."
        case .notFound? where body?.code == nil:
            return "This bridge has no control routes (it is read-only). Nothing was sent."
        case .notFound?, .notOpen?: return body?.message ?? "Not found, or no longer open."
        case .changed?: return "The item changed on the server while answering. Look again."
        case .notAnOption?:
            let opts = body?.options?.joined(separator: ", ") ?? ""
            return opts.isEmpty ? "That is not one of the options." : "That is not one of the options (\(opts))."
        case .forbidden?: return "The bridge refused this Mac (403)."
        case .unavailable?: return "The bridge could not write its audit line, so nothing was done."
        case .badRequest?, .badAnswer?, .badId?:
            return "The bridge refused the request as malformed" + (body?.field.map { " (\($0))" } ?? "") + "."
        default:
            return body?.message ?? "The bridge refused it (\(status))."
        }
    }
}

// MARK: What the confirm sheet shows

/// The exact text, keys or prompt the sheet shows, and where it goes. Masked when the prompt may hold
/// a secret: the sheet then says so and shows nothing of it.
nonisolated struct ConfirmContent: Equatable, Sendable {
    var title: String
    var target: String
    var body: String
    var masked: Bool
    var typedNameHint: String?

    static let hiddenText = "Hidden: this may contain a secret."

    init(pending p: PendingActionInfo, server: String, sessionName: String, secretSuspected: Bool,
         isAgentPane: Bool = true) {
        var parts = [sessionName]
        if let w = p.workspaceLabel, !w.isEmpty, w != sessionName { parts.append("workspace \(w)") }
        if let d = p.departmentId, !d.isEmpty, d != sessionName, d != p.workspaceLabel { parts.append("department \(d)") }
        parts.append(server)
        if let t = p.terminalId, !t.isEmpty { parts.append(t) }
        target = parts.filter { !$0.isEmpty }.joined(separator: " · ")
        masked = false
        switch p.action {
        case .approve?:
            let opt = p.option ?? "?"
            title = "Answer the prompt with option \(opt)"
            masked = secretSuspected
            body = masked ? Self.hiddenText : (p.promptText ?? "")
        case .keys?:
            title = "Send keys"
            body = (p.keys ?? []).joined(separator: " ")
        case .text?, .sessionStop?:
            title = p.action == .sessionStop ? "Stop the session" : "Send text"
            masked = secretSuspected
            body = masked ? Self.hiddenText : (p.text ?? "")
        default:
            title = "Confirm"
            body = p.text ?? p.keys?.joined(separator: " ") ?? p.argv?.joined(separator: " ") ?? ""
        }
        typedNameHint = Self.typedNameHint(tier: p.tier, required: p.typedNameRequired, isAgentPane: isAgentPane)
    }

    /// Tier 3 (shell pane): the workspace label. Tier 3T: the department's name on an agent pane,
    /// the workspace label on a shell pane (API.md section 5). Nil when no name is needed.
    static func typedNameHint(tier: Tier, required: Bool?, isAgentPane: Bool) -> String? {
        switch tier {
        case .three: return "Type the workspace label"
        case .threeT: return isAgentPane ? "Type the department's name" : "Type the workspace label"
        default: return required == true ? "Type the workspace label" : nil
        }
    }
}

nonisolated enum TierText {
    static func text(_ t: Tier) -> String {
        switch t {
        case .one: "Tier 1"
        case .two: "Tier 2: Touch ID"
        case .three: "Tier 3: Touch ID and the typed name"
        case .threeT: "Tier 3T (sensitive): Touch ID, the typed name and a 5 s wait"
        case .unknown(let w): "Tier \(w)"
        }
    }
}
