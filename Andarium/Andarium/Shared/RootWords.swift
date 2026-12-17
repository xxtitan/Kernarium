// SPDX-License-Identifier: GPL-2.0-or-later

import AndariumCore
import SwiftUI

/// Every word of the root switch, in one place. The UI says "Android" or
/// "virtual machine", and names Magisk because the person grants root there.
enum RootWords {
    // MARK: Home

    static let sectionTitle: LocalizedStringKey = "Root"
    static let rowTitle = String(localized: "Root access")
    static let offChoice = String(localized: "Off")
    static let note = String(
        localized:
            "Applies at the next start. Turn it off here, not with Magisk’s Uninstall."
    )
    static let menuNote = String(
        localized:
            "Applies at the next start. Turn it off or switch it here."
    )
    /// The line under the switch while a failed start has paused root.
    static let paused = String(localized: "Paused after a failed start")

    static func choiceTitle(_ provider: RootProvider?) -> String {
        provider?.displayName ?? offChoice
    }

    // MARK: The warning before root is turned on

    static let warningTitle = String(localized: "Turn on root access?")
    static let warningBody = String(
        localized:
            "Apps you allow in Magisk can read and change everything in the virtual machine, including other apps’ data. Some apps don’t run on a rooted device. You can turn root off whenever the virtual machine is stopped."
    )
    static let ksuWarningBody = String(
        localized:
            "Apps you allow in KernelSU can read and change everything in the virtual machine, including other apps’ data. Some apps don’t run on a rooted device. You can turn root off whenever the virtual machine is stopped."
    )

    static func warningBody(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuWarningBody : warningBody
    }

    // MARK: The boot screen's manager app step

    static let stepTitle = String(localized: "Magisk app")
    static let ksuStepTitle = String(localized: "KernelSU app")
    static let stepDetail = String(localized: "Installs the official Magisk app")
    static let ksuStepDetail = String(localized: "Installs the official KernelSU app")
    static let appFailedTitle = String(localized: "Magisk app not installed")
    static let ksuAppFailedTitle = String(localized: "KernelSU app not installed")
    static let appFailedMessage = String(
        localized:
            "No app can get root until the Magisk app is installed. Andarium tries again at the next start."
    )
    static let ksuAppFailedMessage = String(
        localized:
            "No app can get root until the KernelSU app is installed. Andarium tries again at the next start."
    )

    static func stepTitle(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuStepTitle : stepTitle
    }

    static func stepDetail(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuStepDetail : stepDetail
    }

    static func appFailedTitle(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuAppFailedTitle : appFailedTitle
    }

    static func appFailedMessage(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuAppFailedMessage : appFailedMessage
    }

    // MARK: Home's cards after a start with root that did not finish

    static let pausedTitle = String(localized: "Root is paused")
    static let pausedText = String(
        localized:
            "Starting with root didn’t finish. Until you choose, Android starts without root."
    )
    static let tryAgain = String(localized: "Try with root again")
    static let turnOff = String(localized: "Turn off root")
    static let turnedOffTitle = String(localized: "Root turned off")
    static let turnedOffText = String(
        localized:
            "Starting with root didn’t finish. Turn it on again under Root."
    )
    static let stoppedTitle = String(localized: "Start was stopped")
    static let stoppedText = String(
        localized:
            "If root is the problem, start once without it."
    )
    static let startWithoutRoot = String(localized: "Start without root")

    // MARK: Start in safe mode

    static let safeStart = String(localized: "Start in safe mode")
    static let safeStartTitle = String(localized: "Start in safe mode?")
    static let safeStartMessage = String(
        localized:
            "Magisk modules and Zygisk stay off until you turn them on in the Magisk app. Apps you installed don’t open until Android restarts."
    )
    static let ksuSafeStartMessage = String(
        localized:
            "KernelSU modules stay off until you turn them on in the KernelSU app. Apps you installed don’t open until Android restarts."
    )
    /// The paused and stopped cards' words where the release can start in safe mode.
    static let pausedTextSafe = String(
        localized:
            "Starting with root didn’t finish. Until you choose, Android starts without root. Safe mode turns off Magisk modules."
    )
    static let ksuPausedTextSafe = String(
        localized:
            "Starting with root didn’t finish. Until you choose, Android starts without root. Safe mode turns off KernelSU modules."
    )
    static let stoppedTextSafe = String(
        localized:
            "If a Magisk module is the problem, start in safe mode; if root is, start once without it."
    )
    static let ksuStoppedTextSafe = String(
        localized:
            "If a KernelSU module is the problem, start in safe mode; if root is, start once without it."
    )
    /// A line under the unfinished-update card's text where the start is offered.
    static let unfinishedSafe = String(localized: "Start in safe mode tries it again with Magisk modules turned off.")
    static let ksuUnfinishedSafe = String(localized: "Start in safe mode tries it again with KernelSU modules turned off.")

    static func safeStartMessage(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuSafeStartMessage : safeStartMessage
    }

    static func pausedTextSafe(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuPausedTextSafe : pausedTextSafe
    }

    static func stoppedTextSafe(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuStoppedTextSafe : stoppedTextSafe
    }

    static func unfinishedSafe(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuUnfinishedSafe : unfinishedSafe
    }

    // MARK: Home's card before an update of a rooted guest

    static let updateTitle = String(localized: "Root is on")
    static let updateText = String(
        localized:
            "Magisk modules can break this update. Take a snapshot first so you can go back."
    )
    static let ksuUpdateText = String(
        localized:
            "KernelSU modules can break this update. Take a snapshot first so you can go back."
    )
    static let takeSnapshot = String(localized: "Take snapshot…")

    static func updateText(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuUpdateText : updateText
    }

    // MARK: The manager app after removal

    /// The line under the row's title: the official app is not in Android.
    static let appAbsent = String(localized: "Not in Android")
    static let reinstall = String(localized: "Reinstall")
    /// What VoiceOver says for the row's button, and what it does.
    static let reinstallName = String(localized: "Reinstall Magisk app")
    static let ksuReinstallName = String(localized: "Reinstall KernelSU app")
    static let reinstallHint = String(localized: "Starts Android and installs the official Magisk app")
    static let ksuReinstallHint = String(localized: "Starts Android and installs the official KernelSU app")

    static func reinstallName(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuReinstallName : reinstallName
    }

    static func reinstallHint(for provider: RootProvider) -> String {
        provider == .kernelsu ? ksuReinstallHint : reinstallHint
    }
}
