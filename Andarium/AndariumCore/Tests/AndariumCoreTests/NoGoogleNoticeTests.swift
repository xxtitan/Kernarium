// SPDX-License-Identifier: GPL-2.0-or-later

import Foundation
import Testing
@testable import AndariumCore

private let everyKind: [BootKind] = [.normal, .firstStart, .upgrade, .recovery, .restart]

struct NoGoogleNoticeTests {
    // MARK: The panel on the boot screen

    @Test func onlyAFirstStartShowsThePanel() {
        #expect(everyKind.filter { NoGoogleNotice.showsOnBoot($0, firstBootPending: false) } == [.firstStart])
    }

    @Test func theRetryOfAFirstBootThatDidNotCompleteShowsItToo() {
        // A normal start of a guest whose first Android boot is unfinished is that boot still; no other kind changes.
        #expect(everyKind.filter { NoGoogleNotice.showsOnBoot($0, firstBootPending: true) } == [.normal, .firstStart])
    }

    @Test func aReleaseCarryingGappsNeverShowsThePanel() {
        #expect(everyKind.filter { NoGoogleNotice.showsOnBoot($0, firstBootPending: false, carriesGapps: true) }.isEmpty)
        #expect(everyKind.filter { NoGoogleNotice.showsOnBoot($0, firstBootPending: true, carriesGapps: true) }.isEmpty)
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
    }
}
