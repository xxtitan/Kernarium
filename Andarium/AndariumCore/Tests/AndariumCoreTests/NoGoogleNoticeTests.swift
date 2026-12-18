// SPDX-License-Identifier: GPL-2.0-or-later

import Foundation
import Testing
@testable import AndariumCore

private let everyKind: [BootKind] = [.normal, .firstStart, .upgrade, .recovery, .restart]

struct NoGoogleNoticeTests {
    // MARK: The panel on the boot screen

    @Test func onlyAFirstStartShowsThePanel() {
        let shown = everyKind.filter { NoGoogleNotice.showsOnBoot($0, firstBootPending: false, carriesGapps: false) }
        #expect(shown == [.firstStart])
    }

    @Test func theRetryOfAFirstBootThatDidNotCompleteShowsItToo() {
        // A normal start of a guest whose first Android boot is unfinished is that boot still; no other kind changes.
        let shown = everyKind.filter { NoGoogleNotice.showsOnBoot($0, firstBootPending: true, carriesGapps: false) }
        #expect(shown == [.normal, .firstStart])
    }

    @Test func aReleaseCarryingGappsNeverShowsThePanel() {
        for pending in [false, true] {
            #expect(
                !everyKind.contains { NoGoogleNotice.showsOnBoot($0, firstBootPending: pending, carriesGapps: true) })
        }
    }

    @Test func carriesGappsChecksRegularManifestFile() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("gapps-notice-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        #expect(!NoGoogleNotice.carriesGapps(in: dir))
        let gappsDir = dir.appendingPathComponent("gapps", isDirectory: true)
        try FileManager.default.createDirectory(at: gappsDir, withIntermediateDirectories: true)
        #expect(!NoGoogleNotice.carriesGapps(in: dir))
        try Data("{}".utf8).write(to: gappsDir.appendingPathComponent("manifest.json"))
        #expect(NoGoogleNotice.carriesGapps(in: dir))
        let files = FileManager.default
        let other = dir.appendingPathComponent("other")
        try files.moveItem(at: gappsDir, to: other)
        try files.createSymbolicLink(at: gappsDir, withDestinationURL: other)
        #expect(!NoGoogleNotice.carriesGapps(in: dir))
        try files.removeItem(at: gappsDir)
        try files.createDirectory(at: gappsDir, withIntermediateDirectories: false)
        try files.createSymbolicLink(
            at: gappsDir.appendingPathComponent("manifest.json"),
            withDestinationURL: other.appendingPathComponent("manifest.json"))
        #expect(!NoGoogleNotice.carriesGapps(in: dir))
    }
}
