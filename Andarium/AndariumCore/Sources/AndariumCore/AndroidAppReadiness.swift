// SPDX-License-Identifier: GPL-2.0-or-later

import Foundation

/// Whether Android is ready for an app to be opened after a start. Android's
/// boot is reported done (`apexd` marks it) before the activity manager has
/// finished `sys.boot_completed`, before the home screen has taken its first
/// focus (an activity started that early is pushed behind it) and, on a first
/// start, while Android's own setup is on the screen. The request waits for all
/// of these, by asking Android, not by guessing a delay.
public enum AndroidAppReadiness {
    /// One look at Android.
    public enum State: Equatable, Sendable {
        case ready
        /// Something is still starting.
        case notYet
        /// Android's first-run setup is on the screen: an app opened now would
        /// land in it, and nothing here knows when the person will be done.
        case setupUnfinished
    }

    /// How the wait ended.
    public enum Outcome: Equatable, Sendable {
        case ready
        case setupUnfinished
        /// Android did not become ready within the limit.
        case timedOut
    }

    /// How often Android is looked at, and how long Android has to become
    /// ready (counted in the guest's own running time).
    public static let pollInterval = Duration.milliseconds(400)
    public static let limit = Duration.seconds(30)

    /// One adb shell per look. Stop at the first missing prerequisite, including
    /// a failed resolver or activity dump that printed a plausible answer before
    /// failing (`pipefail`). Keep the resolver's last nonempty line in sed's hold
    /// space. It names HOME as package/class. Only the package is used, as
    /// literal text in the foreground check.
    private static let prerequisites = [
        "set -o pipefail",
        "set -f",
        "boot=$(getprop sys.boot_completed) || exit 1",
        #"set -- $boot; [ "$#" = 1 ] && [ "$1" = 1 ] || exit 1"#,
        "\(InternalStorage.ready) || exit 1",
        "home=$(cmd package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME "
            + #"| sed -nE '/[^[:space:]]/h; $ { x; s@^[[:space:]]*([A-Za-z][A-Za-z0-9_]*([.][A-Za-z][A-Za-z0-9_]*)+)"#
            + #"/[^/[:space:]]+[[:space:]]*$@\1@p; }') || exit 1"#,
        #"[ -n "$home" ] && [ "${#home}" -le \#(AndroidComponent.longestPackageName) ] || exit 1"#,
        "setup=$(settings --user current get secure user_setup_complete) || exit 1",
        #"set -- $setup; [ "$#" = 1 ] || exit 1"#,
        #"case "$1" in 0) echo setup; exit 0;; 1) ;; *) exit 1;; esac"#,
    ].joined(separator: "; ")

    /// Read the whole pipeline so an early match cannot close the pipe under
    /// dumpsys. The package and the resume marker must occur on the same line.
    private static let focus =
        "dumpsys activity activities | grep -E '^[[:space:]]*(top|m)?ResumedActivity[:=]' "
        + #"| grep -F -e " $home/" -e "{$home/" >/dev/null || exit 1"#

    /// Until HOME first resumes, Android can push an app started by the caller
    /// behind it. After that another app in front is normal. Both looks require
    /// completed boot, mounted storage, a HOME activity and setup for the current
    /// user. Only an explicit zero from the setting ends the wait for setup.
    public static func check(
        shell: any GuestShell, homeReached: Bool = false, remaining: Duration = limit
    ) async -> State {
        let command = homeReached ? prerequisites : "\(prerequisites); \(focus)"
        guard let answer = try? await shell.run("\(command); echo ready", limit: min(.seconds(15), remaining)),
            answer.exitCode == 0
        else { return .notYet }
        switch answer.text {
        case "ready\n": return .ready
        case "setup\n": return .setupUnfinished
        default: return .notYet
        }
    }

    /// Looks every `pollInterval` until Android is ready, its setup is on the
    /// screen, or `limit` of the guest's running time has passed (`now` is
    /// that clock, so the time Andarium spends in the background does not
    /// count). Ready is what a look observed: nothing is waited for blind.
    public static func wait(
        check: (_ remaining: Duration) async -> State, now: () -> Duration, sleep: (Duration) async -> Void,
        limit: Duration = AndroidAppReadiness.limit, interval: Duration = pollInterval
    ) async -> Outcome {
        let deadline = now() + limit
        while !Task.isCancelled {
            let remaining = deadline - now()
            guard remaining > .zero else { return .timedOut }
            let state = await check(remaining)
            let left = deadline - now()
            guard !Task.isCancelled, left > .zero else { return .timedOut }
            switch state {
            case .setupUnfinished:
                return .setupUnfinished
            case .ready:
                return .ready
            case .notYet:
                await sleep(min(interval, left))
            }
        }
        return .timedOut
    }
}

/// Settings > Apps > Add to Home Screen's switch for Search: whether Android's
/// apps are offered to Spotlight. On until the person turns it off; it lasts
/// across launches. The Shortcuts tiles, the entities and the Siri phrase do
/// not follow it. It also keeps what the index was last made to hold, so that
/// a launch can finish a write that did not.
public struct AndroidAppSearchPreference {
    public static let key = "andarium.androidAppsInSearch"
    public static let indexedKey = "andarium.androidAppsIndexed"

    private let defaults: UserDefaults

    public init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    public var isOn: Bool { defaults.object(forKey: Self.key) as? Bool ?? true }

    public func keep(_ on: Bool) {
        defaults.set(on, forKey: Self.key)
    }

    /// What Spotlight was last made to hold, as the writer names it; nil when it never was.
    public var indexed: String? { defaults.string(forKey: Self.indexedKey) }

    public func keepIndexed(_ state: String?) {
        defaults.set(state, forKey: Self.indexedKey)
    }
}
