// SPDX-License-Identifier: GPL-2.0-or-later

import Foundation

/// The root part of a bug report: one small text file inside Android's report,
/// so that whoever reads a report can tell a rooted virtual machine from a
/// stock one before looking at anything else. It holds no identifier, path or
/// package list.
public enum RootReport {
    /// The entry's name in the report's archive.
    public static let name = "andarium/root.txt"

    /// `lastBoot` is the ramdisk the last boot used as the runtime's record of
    /// that boot says (`SessionRecord.ramdisk`), nil when no record says.
    /// `safeStart` is that this process's last start was the person's "Start in
    /// safe mode"; the runtime's own start log carries what it did with it.
    public static func entry(
        state: RootState, release: RootRelease?, lastBoot: SessionRecord.BootRamdisk? = nil, safeStart: Bool = false
    ) -> BugReportArchive.Entry {
        .init(
            name: name,
            data: Data(text(state: state, release: release, lastBoot: lastBoot, safeStart: safeStart).utf8))
    }

    public static func text(
        state: RootState, release: RootRelease?, lastBoot: SessionRecord.BootRamdisk? = nil, safeStart: Bool = false
    ) -> String {
        let activeProvider: RootProvider = (lastBoot == .kernelsu || state.provider == .kernelsu)
            ? .kernelsu : .magisk
        let providerLabel = activeProvider.displayName
        let switchState: String
        switch state.provider {
        case nil: switchState = "off"
        case .magisk?: switchState = "on"
        case .kernelsu?: switchState = "on (KernelSU)"
        }
        let booted = lastBoot.map { $0 == activeProvider.ramdisk ? "yes" : "no" } ?? "unknown"
        var lines = [
            "root switch: \(switchState)",
            "last start booted the \(providerLabel) ramdisk: \(booted)",
        ]
        if safeStart { lines.append("last start: safe mode") }
        switch state.attention {
        case .failedStart?: lines.append("paused: a start with root ended before Android booted")
        case .turnedOffAfterFailure?: lines.append("turned off: a start with root ended before Android booted")
        case .stoppedStart?: lines.append("a start with root was stopped before Android booted")
        case nil: break
        }
        let carried: String
        if let release {
            var parts: [String] = []
            if let m = release.magisk { parts.append("Magisk \(m.versionName) (\(m.versionCode))") }
            if let k = release.kernelsu { parts.append("KernelSU \(k.versionName) (\(k.versionCode))") }
            carried = parts.isEmpty ? "no" : parts.joined(separator: ", ")
        } else {
            carried = "no"
        }
        lines.append("the release carries root: \(carried)")
        let recordedProvider = state.provider ?? activeProvider
        let recordedLabel = recordedProvider.displayName
        lines.append(
            "\(recordedLabel) app version code the application recorded: "
                + "\(state.versionCode(for: recordedProvider).map(String.init) ?? "none")")
        if let install = state.installRecord(for: recordedProvider) {
            let why: String
            switch install.reason {
            case .absent: why = "the app was not in the virtual machine"
            case .older: why = "the app there was older than the release's"
            case .notRecorded: why = "the app there was not recorded as put in by the application for this release"
            }
            lines.append("last \(recordedLabel) app install: \(install.installed ? "done" : "did not finish"), \(why)")
            if let opened = install.opened {
                lines.append("\(recordedLabel) app on the screen after that install: \(opened ? "yes" : "no")")
            }
        }
        return lines.joined(separator: "\n") + "\n"
    }
}
