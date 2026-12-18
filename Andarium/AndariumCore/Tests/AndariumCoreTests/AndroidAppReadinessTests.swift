// SPDX-License-Identifier: GPL-2.0-or-later

import Foundation
import Testing

@testable import AndariumCore

#if os(macOS)
/// Run the actual probe in a shell. Each Android command records its turn on
/// stderr and can fail even after printing a valid answer.
private actor AnswerShell: GuestShell {
    static let homeAnswer =
        "priority=0 preferredOrder=0 match=0x108000 specificIndex=-1 isDefault=true\ncom.android.launcher3/com.android.launcher3.uioverrides.QuickstepLauncher\n"
    static let launcherResumed = """
        ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
          topResumedActivity=ActivityRecord{1a2b3c u0 com.android.launcher3/.uioverrides.QuickstepLauncher t5}
          ResumedActivity: ActivityRecord{1a2b3c u0 com.android.launcher3/.uioverrides.QuickstepLauncher t5}
        """

    private let environment: [String: String]
    private(set) var asked: [String] = []
    private(set) var limits: [Duration] = []

    init(
        boot: String = "1", home: String = homeAnswer, setup: String = "1",
        resumed: String = launcherResumed, failing: String = "", uptime: Int = 301
    ) {
        environment = [
            "BOOT": boot, "RESOLVE": home, "SETUP": setup, "ACTIVITIES": resumed,
            "FAIL": failing, "UPTIME": String(uptime),
        ]
    }

    func run(_ command: String, limit: Duration) throws -> GuestShellOutput {
        limits.append(limit)
        let tools = #"""
            reply() { echo "$1" >&2; printf '%s\n' "$2"; [ "$FAIL" != "$1" ]; }
            getprop() { [ "$*" = sys.boot_completed ] && reply boot "$BOOT"; }
            grep() {
                if [ "$3" = /proc/mounts ]; then echo storage >&2; [ "$FAIL" != storage ]
                else command grep "$@"; fi
            }
            cut() { [ "$*" = "-d. -f1 /proc/uptime" ] && echo "$UPTIME"; }
            cmd() {
                [ "$*" = "package resolve-activity --brief -a android.intent.action.MAIN -c android.intent.category.HOME" ] &&
                    reply home "$RESOLVE"
            }
            settings() { [ "$*" = "--user current get secure user_setup_complete" ] && reply setup "$SETUP"; }
            dumpsys() { [ "$*" = "activity activities" ] && reply focus "$ACTIVITIES"; }
            """#
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/sh")
        // A writable path that cannot contain any of the standard folders.
        let probe = command.replacingOccurrences(of: "r=/storage/emulated/0", with: "r=/dev/null")
        process.arguments = ["-c", "\(tools)\n\(probe)"]
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        let output = Pipe()
        let calls = Pipe()
        process.standardOutput = output
        process.standardError = calls
        let ended = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in ended.signal() }
        try process.run()
        guard ended.wait(timeout: .now() + 5) == .success else {
            process.terminate()
            Issue.record("The readiness probe did not finish")
            throw AdbError.timedOut
        }
        let log = String(decoding: calls.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        asked += log.split(separator: "\n").map(String.init)
        let text = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        return GuestShellOutput(text: text, exitCode: Int(process.terminationStatus))
    }
}

struct AndroidAppReadinessShellTests {
    private let steps = ["boot", "storage", "home", "setup", "focus"]

    @Test func oneShellChecksEverythingUpToTheFirstMissingPiece() async {
        for (index, step) in steps.enumerated() {
            let shell = AnswerShell(failing: step)
            #expect(await AndroidAppReadiness.check(shell: shell) == .notYet, "\(step)")
            #expect(await shell.limits == [.seconds(15)])
            #expect(await shell.asked == Array(steps.prefix(index + 1)))
        }
        let ready = AnswerShell()
        #expect(await AndroidAppReadiness.check(shell: ready) == .ready)
        #expect(await ready.limits == [.seconds(15)])
        #expect(await ready.asked == steps)
    }

    @Test func anAppInFrontIsReadyOnceHomeWasSeenInTheRun() async {
        let settings = "topResumedActivity=ActivityRecord{7f u0 com.android.settings/.Settings t9}"
        #expect(await AndroidAppReadiness.check(shell: AnswerShell(resumed: settings)) == .notYet)
        let after = AnswerShell(resumed: settings)
        #expect(await AndroidAppReadiness.check(shell: after, homeReached: true) == .ready)
        #expect(await after.limits == [.seconds(15)])
        #expect(await after.asked == Array(steps.dropLast()))
        for step in steps.dropLast() {
            let shell = AnswerShell(failing: step)
            #expect(await AndroidAppReadiness.check(shell: shell, homeReached: true) == .notYet, "\(step)")
        }
    }

    @Test func standaloneAndShortcutStorageChecksAgreeWhenTheStandardFoldersAreMissing() async throws {
        for uptime in [300, 301] {
            let shell = AnswerShell(uptime: uptime)
            let answer = try await shell.run(InternalStorage.command, limit: .seconds(15))
            #expect(answer.exitCode == 0)
            #expect(InternalStorage.parse(answer.text) == (uptime > 300))
            let state = await AndroidAppReadiness.check(shell: shell)
            #expect(state == (uptime > 300 ? .ready : .notYet))
        }
    }

    @Test func setupIsOnlyAskedAfterBootStorageAndAValidHomePackage() async {
        for boot in ["", "0", "1\n0"] {
            let shell = AnswerShell(boot: boot, setup: "0")
            #expect(await AndroidAppReadiness.check(shell: shell) == .notYet)
            #expect(await shell.asked == ["boot"])
        }
        for home in [
            "", "No activity found", "x; id/y", "com..home/y", "com.1home/y", "pkg/y",
            "com.example.home/", "com.example.home/.Home other", "com.example.home/a/b",
            "com.\(String(repeating: "x", count: 252))/y", AnswerShell.homeAnswer + "error",
        ] {
            let shell = AnswerShell(home: home, setup: "0")
            #expect(await AndroidAppReadiness.check(shell: shell) == .notYet, "\(home)")
            #expect(await shell.asked == ["boot", "storage", "home"])
        }
    }

    @Test func onlyAnExplicitZeroEndsTheWaitForSetup() async {
        for reached in [false, true] {
            let unfinished = AnswerShell(setup: "0")
            #expect(await AndroidAppReadiness.check(shell: unfinished, homeReached: reached) == .setupUnfinished)
            #expect(await unfinished.asked == Array(steps.dropLast()))
            for value in ["", "null", "2", "1\n0", "Error: no such user", "0"] {
                let shell = AnswerShell(setup: value, failing: value == "0" ? "setup" : "")
                #expect(await AndroidAppReadiness.check(shell: shell, homeReached: reached) == .notYet, "\(value)")
                #expect(await shell.asked == Array(steps.dropLast()))
            }
        }
    }

    @Test func theExactResolvedPackageMustBeOnAResumedActivityLine() async {
        for line in [
            "", "ResumedActivity: ActivityRecord{1 u0 com.android.launcher3x/.Main t9}",
            "ResumedActivity: ActivityRecord{1 u0 comXandroidXlauncher3/.Main t9}",
            "ResumedActivity: ActivityRecord{1 u0 other.com.android.launcher3/.Main t9}",
            "topResumedActivity=other\n* ActivityRecord{1 u0 com.android.launcher3/.Main t5} state=STOPPED",
            "lastResumedActivity=ActivityRecord{1 u0 com.android.launcher3/.Main t5}",
            "  mLastResumedActivity: ActivityRecord{1 u0 com.android.launcher3/.Main t5}",
            "ResumedActivityHistory: ActivityRecord{1 u0 com.android.launcher3/.Main t5}",
        ] {
            #expect(await AndroidAppReadiness.check(shell: AnswerShell(resumed: line)) == .notYet, "\(line)")
        }
        for line in [
            "mResumedActivity: ActivityRecord{1 u0 com.android.launcher3/.Main t5}",
            "topResumedActivity=ActivityRecord{com.android.launcher3/.Main t5}",
        ] {
            #expect(await AndroidAppReadiness.check(shell: AnswerShell(resumed: line)) == .ready)
        }
        let other = AnswerShell(home: "com.example.other/.Home", resumed: "ResumedActivity: {com.example.other/.Home}")
        #expect(await AndroidAppReadiness.check(shell: other) == .ready)
    }
}
#endif

struct AndroidAppReadinessTests {
    @Test func aFailedOrIncompleteShellNeverClaimsReadinessOrSetup() async {
        struct Shell: GuestShell {
            let reply: GuestShellOutput?
            func run(_ command: String, limit: Duration) async throws -> GuestShellOutput {
                guard let reply else { throw AdbError.timedOut }
                return reply
            }
        }
        let replies: [GuestShellOutput?] = [
            nil, .init(text: "ready\n", exitCode: nil), .init(text: "setup\n", exitCode: 1),
            .init(text: "ready", exitCode: 0), .init(text: "setup\nready\n", exitCode: 0), .init(text: "", exitCode: 0),
        ]
        for reply in replies {
            #expect(await AndroidAppReadiness.check(shell: Shell(reply: reply)) == .notYet)
        }
    }
}

/// A scripted sequence of looks at Android, and a clock that only the waits
/// between them advance.
private final class Script: @unchecked Sendable {
    private let lock = NSLock()
    private var states: [AndroidAppReadiness.State]
    private var clock = Duration.zero
    private var sleeps: [Duration] = []

    init(_ states: [AndroidAppReadiness.State]) { self.states = states }

    var slept: [Duration] { lock.withLock { sleeps } }
    func next() -> AndroidAppReadiness.State { lock.withLock { states.isEmpty ? .notYet : states.removeFirst() } }
    func now() -> Duration { lock.withLock { clock } }
    func sleep(_ interval: Duration) { lock.withLock { clock += interval; sleeps.append(interval) } }
}

struct AndroidAppReadinessWaitTests {
    private func run(_ states: [AndroidAppReadiness.State], limit: Duration = .seconds(30)) async -> (AndroidAppReadiness.Outcome, [Duration]) {
        let script = Script(states)
        let outcome = await AndroidAppReadiness.wait(
            check: { _ in script.next() }, now: { script.now() }, sleep: { script.sleep($0) }, limit: limit)
        return (outcome, script.slept)
    }

    @Test func readyEndsTheWaitAtOnceNothingIsSleptForAfterIt() async {
        let (outcome, slept) = await run([.notYet, .notYet, .ready])
        #expect(outcome == .ready)
        #expect(slept == [AndroidAppReadiness.pollInterval, AndroidAppReadiness.pollInterval])
    }

    @Test func anUnfinishedSetupEndsTheWaitAtOnce() async {
        let (outcome, slept) = await run([.notYet, .setupUnfinished])
        #expect(outcome == .setupUnfinished)
        #expect(slept == [AndroidAppReadiness.pollInterval])
    }

    @Test func theWaitEndsWhenTheGuestsRunningTimeIsUp() async {
        let (outcome, slept) = await run([], limit: .seconds(2))
        #expect(outcome == .timedOut)
        // Five looks, 400 ms apart, bring the clock to the limit.
        #expect(slept.count == 5)
        let (late, _) = await run([.notYet, .notYet, .notYet, .notYet, .ready], limit: .seconds(30))
        #expect(late == .ready)
    }

    @Test func theLastLookAndSleepUseOnlyTheRemainingTime() async {
        let (result, slept) = await run([.notYet, .notYet, .ready], limit: .milliseconds(450))
        #expect(result == .timedOut)
        #expect(slept == [.milliseconds(400), .milliseconds(50)])
        let script = Script([])
        let late = await AndroidAppReadiness.wait(
            check: { remaining in
                #expect(remaining == .seconds(1))
                script.sleep(.seconds(2))
                return .ready
            },
            now: { script.now() }, sleep: { script.sleep($0) }, limit: .seconds(1))
        #expect(late == .timedOut)
    }

    @Test func aCancelledWaitIsTimedOut() async {
        let task = Task {
            await AndroidAppReadiness.wait(
                check: { _ in .notYet }, now: { .zero }, sleep: { _ in try? await Task.sleep(for: .milliseconds(5)) },
                limit: .seconds(10_000))
        }
        task.cancel()
        #expect(await task.value == .timedOut)
    }
}

struct AndroidAppSearchPreferenceTests {
    private func defaults() -> UserDefaults {
        let name = "andarium-search-pref-\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        defaults.removePersistentDomain(forName: name)
        return defaults
    }

    @Test func searchIsOnUntilTurnedOff() {
        let defaults = defaults()
        let preference = AndroidAppSearchPreference(defaults: defaults)
        #expect(preference.isOn)
        preference.keep(false)
        #expect(!AndroidAppSearchPreference(defaults: defaults).isOn)
        preference.keep(true)
        #expect(AndroidAppSearchPreference(defaults: defaults).isOn)
    }

    @Test func whatTheIndexWasLastMadeToHoldIsKept() {
        let defaults = defaults()
        let preference = AndroidAppSearchPreference(defaults: defaults)
        #expect(preference.indexed == nil)
        preference.keepIndexed("on:abc")
        #expect(AndroidAppSearchPreference(defaults: defaults).indexed == "on:abc")
        preference.keepIndexed(nil)
        #expect(AndroidAppSearchPreference(defaults: defaults).indexed == nil)
    }
}
