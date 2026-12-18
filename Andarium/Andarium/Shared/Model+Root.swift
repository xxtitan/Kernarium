// SPDX-License-Identifier: GPL-2.0-or-later

import AndariumCore
import Foundation

/// The root switch on the model. The guest's root state is `Guest.root`
/// (AndariumCore); its three rules (when the Magisk app is put in, what
/// becomes of it with root off, and what a failed start does) are the
/// `Root...Rule` enums there.
extension AppModel {
    /// Selected root provider on the guest, nil when root is off.
    var rootProvider: RootProvider? { guest?.root.provider }

    /// Whether Home presents the three-state menu (`Off` / `Magisk` / `KernelSU`).
    var usesRootMenu: Bool {
        availableRootProviders.count > 1 || availableRootProviders == [.kernelsu]
    }

    /// Provider whose name Home, alerts or the boot screen currently speak for.
    var displayedRootProvider: RootProvider {
        pendingRootProvider
            ?? guest?.root.startProvider
            ?? guest?.root.provider
            ?? availableRootProviders.first
            ?? .magisk
    }

    /// The switch as Home shows it: on is the person's choice, and a pause that
    /// the application put on root after a failed start does not turn it off.
    var rootOn: Bool { guest?.root.on ?? false }

    /// What Home owes the person about root, if anything.
    var rootAttention: RootState.Attention? { guest?.root.attention }

    /// Selects a root provider (`nil` for Off). Choosing a provider asks for
    /// confirmation first; choosing Off applies immediately.
    func selectRootProvider(_ target: RootProvider?) {
        guard guest != nil, rootAvailable else { return }
        if let target {
            guard availableRootProviders.contains(target) else { return }
            guard rootProvider != target else { return }
            pendingRootProvider = target
            rootWarningShowing = true
        } else {
            pendingRootProvider = nil
            guard rootOn || rootAttention != nil else { return }
            guest?.root.setProvider(nil)
            rootPeriod &+= 1
            persistNow()
        }
    }

    /// The Root switch (single-provider toggle compatibility).
    func setRoot(_ on: Bool) {
        if on {
            guard !rootOn else { return }
            selectRootProvider(availableRootProviders.first ?? .magisk)
        } else {
            selectRootProvider(nil)
        }
    }

    /// The warning's Turn On.
    func confirmRoot() {
        let target = pendingRootProvider ?? availableRootProviders.first ?? .magisk
        pendingRootProvider = nil
        rootWarningShowing = false
        guard guest != nil, availableRootProviders.contains(target) else { return }
        guest?.root.setProvider(target)
        rootPeriod &+= 1
        persistNow()
    }

    /// The warning's Cancel.
    func cancelRootWarning() {
        pendingRootProvider = nil
        rootWarningShowing = false
    }

    // MARK: A failed or stopped start with root

    /// A start with root ended before Android booted (`RootFallbackRule`):
    /// the switch's state follows the rule's behaviour, and the state is
    /// saved as soon as a driver is there to save it. A save that fails stays
    /// owed (`rootStateUnsaved`), and no run begins before it is paid.
    func applyRootFallback() {
        guard guest != nil else { return }
        var state = guest?.root ?? RootState()
        if RootFallbackRule.failed(&state) {
            guest?.root = state
            rootPeriod &+= 1
            if driver == nil || !persistNow() { rootStateUnsaved = true }
        } else {
            guest?.root.startProvider = nil
        }
    }

    /// After the driver is attached, and before a start: saves a fallback
    /// decided at launch, before there was a driver, or whose save failed.
    func saveRootStateIfPending() {
        if rootStateUnsaved, driver != nil, persistNow() { rootStateUnsaved = false }
        keepPreviousSessionIfDecided()
        keepRunRecordIfDecided()
    }

    /// Moves the previous session's record aside for the bug report once what
    /// was decided from it is saved.
    func keepPreviousSessionIfDecided() {
        guard previousSessionHeld, !rootStateUnsaved, let diagnosticsDirectory else { return }
        PreviousSession.keep(in: diagnosticsDirectory)
        previousSessionHeld = false
    }

    /// Moves the record of the run that ended aside for the bug report once
    /// the pause decided from it is saved, so that a relaunch does not read it
    /// again and pause root once more after "Try with root again".
    func keepRunRecordIfDecided() {
        guard runRecordHeld, !rootStateUnsaved else { return }
        driver?.retireRunRecord()
        runRecordHeld = false
    }

    /// The boot the run that is under way, or the last one, used: the runtime's
    /// record of it, never the request that was made.
    private var currentRootRecord: SessionRecord? { driver?.currentSessionRecord() }

    /// The run of a start with root ended: a restart loop before Android booted
    /// is a failed start, and so is a kernel's error exit the record shows; a
    /// stop by the person before it is a stopped one. Whether the boot used
    /// the Magisk ramdisk is the record's word.
    func rootRunEnded(_ end: RunEnd) {
        guard let record = currentRootRecord, record.ramdisk?.isRooted == true else { return }
        let booted = bootTracker.isReady
        if RootFallbackRule.endedBeforeBoot(end, bootCompleted: booted) || RootFallbackRule.endedBeforeBoot(record) {
            // The pause is decided from this run's record, which stays until it is saved.
            runRecordHeld = true
            previousBootRamdisk = record.ramdisk
            applyRootFallback()
            keepRunRecordIfDecided()
        } else if end.stoppedByUser, !booted {
            var state = guest?.root ?? RootState()
            RootFallbackRule.stopped(&state)
            guest?.root = state
        }
    }

    /// Android booted with the Magisk ramdisk: a stopped start that waited for
    /// the person's decision is answered by it.
    func rootBootFinished(_ kind: BootKind) {
        guard kind != .recovery, guest?.root.attention == .stoppedStart,
            currentRootRecord?.ramdisk?.isRooted == true
        else { return }
        guest?.root.attention = nil
    }

    /// The paused card's "Try with root again": the pause ends and Android
    /// starts with root, through the Start button's path (`start`), with its
    /// admission and its refusals. A start that cannot begin leaves the pause
    /// ended and says what Start would say.
    func tryRootAgain() {
        guard guest != nil, !jitCoordinator.startWaitsForStikDebug else { return }
        rootActionCapture = guest?.root
        guest?.root.tryAgain()
        rootPeriod &+= 1
        persistNow()
        start(.normal)
    }

    /// The cards' close button, for the two that only inform.
    func dismissRootNotice() {
        guard let attention = rootAttention, attention != .failedStart else { return }
        guest?.root.attention = nil
        persistNow()
    }

    // MARK: Start in safe mode

    /// Whether Home offers "Start in safe mode": the guest boots with root
    /// (switched on; a pause or a stopped start is answered by the start), the
    /// release this copy carries turns the argument into Android's safe mode,
    /// and the plan allows a start. Where the release has no support the action
    /// is absent, not dimmed: only an update of the application brings it.
    var rootSafeStartOffered: Bool {
        guard rootSafeModeAvailable, let guest, let chosen = guest.root.provider,
            availableRootProviders.contains(chosen)
        else { return false }
        return plan.allowsStart(.normal)
    }

    /// The card's button: asks first, as the alert says what stays changed.
    func askSafeStart() {
        guard rootSafeStartOffered, !jitCoordinator.startWaitsForStikDebug else { return }
        rootSafeStartAlertShowing = true
    }

    /// The alert's Cancel.
    func cancelSafeStart() {
        rootSafeStartAlertShowing = false
    }

    /// The alert's Start: the start the Start button makes, with Magisk's
    /// modules off. It answers a pause as Try with root again does and a stopped
    /// start as Start without root does, then goes through `start` (its
    /// admission, its refusals, an unfinished update tried again).
    func startSafely() {
        rootSafeStartAlertShowing = false
        guard rootSafeStartOffered, !jitCoordinator.startWaitsForStikDebug else { return }
        rootActionCapture = guest?.root
        switch guest?.root.attention {
        case .failedStart: guest?.root.tryAgain()
        case .stoppedStart: guest?.root.attention = nil
        case .turnedOffAfterFailure, nil: break
        }
        rootPeriod &+= 1
        persistNow()
        start(.normal, safeMode: true)
    }

    // MARK: The rooted update notice

    /// Whether Home's "Root is on" card stands under "System image updated"
    /// for the update to `release`: the notice itself is up (a restored older
    /// snapshot says the update itself), and the start that follows boots
    /// Magisk, whose modules can hide what the update changes or keep Android
    /// from starting. The close button keeps it away for that release.
    func rootUpdateNoticeIsShown(to release: String) -> Bool {
        guard updateNoticeIsShown, let guest else { return false }
        return guest.bootRootProvider(mode: .normal, availableProviders: availableRootProviders) != nil
            && guest.root.updateNoticeClosed != release
    }

    /// The card's close button, and a snapshot taken while it is up.
    func closeRootUpdateNotice(for release: String) {
        guard guest != nil, guest?.root.updateNoticeClosed != release else { return }
        guest?.root.updateNoticeClosed = release
        persistNow()
    }

    /// The card's "Take snapshot…": the Snapshots sheet, or the Profiles one
    /// where there are profiles, opens and raises its own Take prompt once the
    /// listing is read and Take is allowed.
    func takeSnapshotBeforeRootedUpdate() {
        snapshots.takeWhenReady = true
        sheet = machines == nil ? .snapshots : .profiles
    }

    /// A snapshot was taken: the card that asked for one has nothing left to say.
    func rootSnapshotTaken() {
        guard case let .update(_, release) = plan, rootUpdateNoticeIsShown(to: release) else { return }
        closeRootUpdateNotice(for: release)
    }

    // MARK: The Magisk app after Magisk's own uninstall

    /// Home's "Magisk app / Not in Android / Reinstall" row: root is on and
    /// not paused, and the last start with root found the app absent and left
    /// it out (`RootState.appAbsentKept`).
    var rootAppReinstallOffered: Bool {
        guard let root = guest?.root, let chosen = root.provider,
            availableRootProviders.contains(chosen)
        else { return false }
        let state = driver?.rootRelease?.variant(for: chosen).map { root.forManager($0) } ?? root
        return !state.paused && state.absentKept(for: chosen)
    }

    /// The row's Reinstall: forgets the recorded manager app for the active
    /// provider and starts Android so `RootAppStep` installs and opens it.
    func reinstallRootApp() {
        guard rootAppReinstallOffered, !jitCoordinator.startWaitsForStikDebug,
            let chosen = guest?.root.provider
        else { return }
        rootActionCapture = guest?.root
        guest?.root.forgetApp(for: chosen)
        rootPeriod &+= 1
        persistNow()
        start(.normal)
    }

    func reinstallMagiskApp() {
        reinstallRootApp()
    }

    /// The report entry for a bug report. The ramdisk of the last boot is the
    /// record's: this run's when one has begun, the previous session's before.
    func rootReportEntry() -> BugReportArchive.Entry? {
        guard rootAvailable || rootOn, let state = guest?.root else { return nil }
        let lastBoot = currentRootRecord?.ramdisk ?? previousBootRamdisk
        return RootReport.entry(
            state: state, release: driver?.rootRelease, lastBoot: lastBoot, safeStart: lastStartWasSafe)
    }
}


/// The boot screen's Magisk app step.
extension AppModel {
    /// Which root provider the boot under way actually booted, verified from
    /// the runtime's own session record.
    private var bootedRootProvider: RootProvider? {
        guard let driver, let booted = currentRootRecord?.ramdisk?.rootProvider,
            availableRootProviders.contains(booted),
            driver.rootRelease?.variant(for: booted) != nil,
            driver.rootApkURL(for: booted) != nil
        else { return nil }
        return booted
    }

    func runRootAppStep(kind: BootKind, installing: @escaping @MainActor () -> Void) async {
        guard kind != .recovery, let driver, let shell = driver.guestShell else { return }
        // Android's safe mode would not open the app: the next boot has the step.
        guard safeBootRun != bootRun else { return }
        guard let booted = bootedRootProvider, let release = driver.rootRelease, let state = guest?.root else {
            await runRootOffStep(driver: driver, shell: shell)
            return
        }
        let run = bootRun
        let period = rootPeriod
        let outcome = await RootAppStep.run(
            shell: shell, release: release, state: state, provider: booted,
            installing: { @MainActor [weak self] in
                guard let self, self.bootRun == run, self.rootPeriod == period else { return }
                self.rootAppInstalling = true
                self.startTimeline?.reach(.rootApp, at: self.clock())
                installing()
            },
            install: { [weak self] in
                guard let self else { throw CancellationError() }
                try await self.installRootApp(for: booted)
            })
        guard bootRun == run, rootPeriod == period, !Task.isCancelled else { return }
        switch outcome {
        case .notNeeded:
            break
        case .appPresent:
            foundApp(absentKept: false, for: booted)
        case .absentKept:
            foundApp(absentKept: true, for: booted)
        case let .installed(learned):
            guest?.root.adoptApp(from: learned, for: booted)
            guest?.root.setAbsentKept(false, for: booted)
            persistNow()
        case let .failed(learned):
            guest?.root.adoptApp(from: learned, for: booted)
            persistNow()
            rootAppInstalling = false
            alert = AppAlert(
                title: RootWords.appFailedTitle(for: booted),
                message: RootWords.appFailedMessage(for: booted))
        }
    }

    private func foundApp(absentKept: Bool, for provider: RootProvider) {
        guard guest?.root.provider == provider, guest?.root.absentKept(for: provider) != absentKept else { return }
        guest?.root.setAbsentKept(absentKept, for: provider)
        persistNow()
    }

    private func installRootApp(for provider: RootProvider) async throws {
        guard let driver else { throw CancellationError() }
        try await driver.installRootApp(for: provider)
    }

    private func runRootOffStep(driver: any RuntimeDriver, shell: any GuestShell) async {
        guard let state = guest?.root, let release = driver.rootRelease else { return }
        for provider in release.availableProviders {
            guard let variant = release.variant(for: provider),
                RootOffRule.removesApp(state: state.forManager(variant), provider: provider)
            else { continue }
            if await RootOffRule.removeAppIfAny(shell: shell, package: variant.packageName, limit: .seconds(15)) {
                guest?.root.setEverHandled(false, for: provider)
                persistNow()
            }
        }
    }
}
