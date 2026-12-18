// SPDX-License-Identifier: GPL-2.0-or-later

import Darwin
import Foundation

/// Images without GApps show a notice on the boot screen and, where Send
/// feedback is compiled in, a line at the top of its mail.
///
/// The panel belongs to a new installation's first Android boot, and nothing
/// is kept for it: a first start (a new virtual machine and one after Erase
/// alike) and the retry of one that ended before Android booted
/// (`InstanceFiles.firstBootPending`, the same condition as `SlowStart`'s).
/// A person who finished their first start before the notice existed meets it
/// only as the line. A start that restarts the running guest, boots recovery
/// or is any other normal or update start never shows the panel. The line in
/// Send feedback is there, closed, whenever the sheet opens; closing it takes
/// it away from that sheet alone, and nothing about it is kept.
public enum NoGoogleNotice {
    /// Relative path of the companion GApps manifest inside a staged system directory.
    public static let gappsManifest = "gapps/manifest.json"

    /// Whether the staged system directory `folder` carries the companion GApps manifest.
    public static func carriesGapps(in folder: URL) -> Bool {
        guard let descriptor = try? FileChunkReader.openRegularFile(gappsManifest, under: folder) else { return false }
        Darwin.close(descriptor)
        return true
    }

    /// Whether the boot screen of a start of this kind carries the panel.
    /// `firstBootPending` is the guest's record when the start began.
    public static func showsOnBoot(
        _ kind: BootKind, firstBootPending: Bool, carriesGapps: Bool
    ) -> Bool {
        !carriesGapps && (kind == .firstStart || (kind == .normal && firstBootPending))
    }
}
