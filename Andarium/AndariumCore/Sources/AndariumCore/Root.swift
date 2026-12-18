// SPDX-License-Identifier: GPL-2.0-or-later

import Darwin
import Foundation

/// Which root implementation the guest runs on normal boots.
public enum RootProvider: String, Codable, CaseIterable, Equatable, Sendable {
    case magisk
    case kernelsu

    public var displayName: String {
        switch self {
        case .magisk: return "Magisk"
        case .kernelsu: return "KernelSU"
        }
    }

    public var runtimeValue: UInt32 {
        switch self {
        case .magisk: return 1
        case .kernelsu: return 2
        }
    }

    public var ramdisk: SessionRecord.BootRamdisk {
        switch self {
        case .magisk: return .root
        case .kernelsu: return .kernelsu
        }
    }
}

/// What the Android release Andarium carries holds for root: the Magisk files
/// under `root/`, the companion KernelSU files under `ksu/`, or both.
public struct RootRelease: Equatable, Sendable {
    /// The accepted companion identifies its manager by application ID and signing certificate.
    struct KsuManager: Equatable, Codable, Sendable {
        let packageName: String
        let certificateSHA256: String

        static let official = KsuManager(
            packageName: "me.weishu.kernelsu",
            certificateSHA256: "c371061b19d8c7d7d6133c6a9bafe198fa944e50c1b31c9d8daa8d7f1fc2d2d6")

        static func parse(schema: Int, fields: [String: Any]) -> Self? {
            if schema == 1 {
                guard fields["package_name"] == nil, fields["certificate_sha256"] == nil else { return nil }
                return .official
            }
            guard schema == 2,
                let package = fields["package_name"] as? String,
                AndroidComponent.isPackageName(package), package.utf8.count <= 254, package != MagiskApp.package,
                let digest = fields["certificate_sha256"] as? String, digest.utf8.count == 64,
                digest.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) })
            else { return nil }
            return Self(packageName: package, certificateSHA256: digest)
        }
    }

    public struct Variant: Equatable, Sendable {
        public var versionName: String
        public var versionCode: Int
        public var apkPath: String
        fileprivate var ksuManager: KsuManager?

        public var packageName: String { ksuManager?.packageName ?? MagiskApp.package }

        public init(versionName: String, versionCode: Int, apkPath: String) {
            self.versionName = versionName
            self.versionCode = versionCode
            self.apkPath = apkPath
        }
    }

    /// Where the runtime finds the Magisk ramdisk, relative to the release.
    public static let bootImage = "root/init_boot-magisk.img"
    /// Where the runtime finds the KernelSU ramdisk, relative to the release.
    public static let ksuBootImage = "ksu/init_boot-ksu.img"
    /// Companion KernelSU manifest path, relative to the release.
    public static let ksuManifest = "ksu/manifest.json"

    public var magisk: Variant?
    public var kernelsu: Variant?

    private var primaryVariant: Variant {
        magisk ?? kernelsu ?? Variant(versionName: "", versionCode: 1, apkPath: "")
    }

    /// "v31.1" (primary variant, Magisk when present).
    public var versionName: String {
        get { primaryVariant.versionName }
        set {
            if magisk != nil { magisk?.versionName = newValue }
            else if kernelsu != nil { kernelsu?.versionName = newValue }
        }
    }

    public var versionCode: Int {
        get { primaryVariant.versionCode }
        set {
            if magisk != nil { magisk?.versionCode = newValue }
            else if kernelsu != nil { kernelsu?.versionCode = newValue }
        }
    }

    public var apkPath: String {
        get { primaryVariant.apkPath }
        set {
            if magisk != nil { magisk?.apkPath = newValue }
            else if kernelsu != nil { kernelsu?.apkPath = newValue }
        }
    }

    public var availableProviders: [RootProvider] {
        var providers: [RootProvider] = []
        if magisk != nil { providers.append(.magisk) }
        if kernelsu != nil { providers.append(.kernelsu) }
        return providers
    }

    public func variant(for provider: RootProvider) -> Variant? {
        switch provider {
        case .magisk: return magisk
        case .kernelsu: return kernelsu
        }
    }

    public init(versionName: String, versionCode: Int, apkPath: String) {
        self.magisk = Variant(versionName: versionName, versionCode: versionCode, apkPath: apkPath)
        self.kernelsu = nil
    }

    public init?(magisk: Variant? = nil, kernelsu: Variant? = nil) {
        guard magisk != nil || kernelsu != nil, magisk?.ksuManager == nil else { return nil }
        self.magisk = magisk
        self.kernelsu = kernelsu
        if self.kernelsu?.ksuManager == nil { self.kernelsu?.ksuManager = .official }
    }

    /// The `root` object of a release manifest (schema 8), or nil when the
    /// release carries none or it is not one this reader accepts.
    public init?(manifest: Data) {
        guard let object = try? JSONSerialization.jsonObject(with: manifest) as? [String: Any],
            let root = object["root"] as? [String: Any],
            let magisk = root["magisk"] as? [String: Any],
            let name = magisk["version_name"] as? String, Self.isVersionName(name),
            let number = magisk["version_code"] as? NSNumber, Self.isVersionCode(number),
            let apk = root["apk"] as? [String: Any], let apkPath = apk["path"] as? String,
            Self.isSubdirectoryPath(apkPath, directory: "root"),
            let image = root["boot_image"] as? [String: Any], let imagePath = image["path"] as? String,
            imagePath == Self.bootImage
        else { return nil }
        self.init(versionName: name, versionCode: number.intValue, apkPath: apkPath)
    }

    /// Parses `ksu/manifest.json` and returns the KernelSU variant and all
    /// required payload paths under `ksu/`.
    static func parseKsuManifest(_ data: Data) -> (variant: Variant, files: [String])? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
            let schema = object["schema_version"] as? NSNumber, isVersionCode(schema),
            let ksu = object["kernelsu"] as? [String: Any],
            let manager = KsuManager.parse(schema: schema.intValue, fields: ksu),
            let name = ksu["version_name"] as? String, isVersionName(name),
            let number = ksu["version_code"] as? NSNumber, isVersionCode(number),
            let apk = object["apk"] as? [String: Any], let apkPath = apk["path"] as? String,
            isSubdirectoryPath(apkPath, directory: "ksu"),
            let image = object["boot_image"] as? [String: Any], let imagePath = image["path"] as? String,
            imagePath == ksuBootImage,
            let meta = object["meta_overlayfs"] as? [String: Any], let metaPath = meta["path"] as? String,
            isSubdirectoryPath(metaPath, directory: "ksu"),
            let resus = object["resusfs"] as? [String: Any], let resusPath = resus["path"] as? String,
            isSubdirectoryPath(resusPath, directory: "ksu"),
            let susfsBin = object["ksu_susfs"] as? [String: Any], let susfsPath = susfsBin["path"] as? String,
            isSubdirectoryPath(susfsPath, directory: "ksu")
        else { return nil }
        var variant = Variant(versionName: name, versionCode: number.intValue, apkPath: apkPath)
        variant.ksuManager = manager
        return (variant, [imagePath, apkPath, metaPath, resusPath, susfsPath])
    }

    /// One line of at most 32 bytes: the name goes into a bug report's line.
    static func isVersionName(_ name: String) -> Bool {
        guard !name.isEmpty, name.utf8.count <= 32 else { return false }
        return !name.unicodeScalars.contains {
            CharacterSet.controlCharacters.contains($0) || CharacterSet.newlines.contains($0)
        }
    }

    /// An integer from 1 to what an Android version code holds (2^31 - 1),
    /// written as one: 3.5, 31100.0 and a boolean are not.
    static func isVersionCode(_ number: NSNumber) -> Bool {
        guard CFGetTypeID(number) != CFBooleanGetTypeID(), !CFNumberIsFloatType(number) else { return false }
        guard let code = Int(exactly: number) else { return false }
        return code >= 1 && code <= Int(Int32.max)
    }

    /// A release-relative path inside `directory/`, with no dot segments.
    static func isSubdirectoryPath(_ path: String, directory: String) -> Bool {
        let prefix = "\(directory)/"
        guard path.hasPrefix(prefix), path.count > prefix.count, path.count <= 128 else { return false }
        return !path.split(separator: "/", omittingEmptySubsequences: false)
            .contains { $0.isEmpty || $0 == "." || $0 == ".." }
    }

    static func isRootPath(_ path: String) -> Bool {
        isSubdirectoryPath(path, directory: "root")
    }

    /// Reads the Magisk and/or KernelSU root payloads carried in `folder`.
    /// If `manifest` declares a `root` object, both of its `root/` files must
    /// be regular files without links; if `folder` has a `ksu/` directory, its
    /// `ksu/manifest.json` and all five declared files must be regular files.
    public static func carried(in folder: URL, manifest: Data) -> RootRelease? {
        guard let manifestObject = try? JSONSerialization.jsonObject(with: manifest) as? [String: Any] else {
            return nil
        }
        func regular(_ path: String) -> Bool {
            guard let descriptor = try? FileChunkReader.openRegularFile(path, under: folder) else { return false }
            Darwin.close(descriptor)
            return true
        }
        func readRegular(_ path: String, maxBytes: Int = 256 * 1024) -> Data? {
            guard let descriptor = try? FileChunkReader.openRegularFile(path, under: folder) else { return nil }
            defer { Darwin.close(descriptor) }
            var st = Darwin.stat()
            guard Darwin.fstat(descriptor, &st) == 0, st.st_size >= 0, st.st_size <= maxBytes else { return nil }
            let count = Int(st.st_size)
            var buffer = Data(count: count)
            let got = buffer.withUnsafeMutableBytes { raw -> Int in
                guard let base = raw.baseAddress else { return 0 }
                return Darwin.pread(descriptor, base, count, 0)
            }
            return got == count ? buffer : nil
        }

        var magiskVariant: Variant?
        if manifestObject["root"] != nil {
            guard let parsed = RootRelease(manifest: manifest),
                regular(bootImage), regular(parsed.apkPath)
            else { return nil }
            magiskVariant = parsed.magisk
        }

        var ksuVariant: Variant?
        var ksuStat = Darwin.stat()
        let ksuDirPath = folder.appendingPathComponent("ksu").path
        if Darwin.lstat(ksuDirPath, &ksuStat) == 0 {
            guard (ksuStat.st_mode & S_IFMT) == S_IFDIR,
                let ksuData = readRegular(ksuManifest),
                let parsedKsu = parseKsuManifest(ksuData),
                parsedKsu.files.allSatisfy(regular)
            else { return nil }
            ksuVariant = parsedKsu.variant
        }

        return RootRelease(magisk: magiskVariant, kernelsu: ksuVariant)
    }

    public func openApk(for provider: RootProvider, in folder: URL, capacity: Int) throws -> FileChunkReader {
        guard let selected = variant(for: provider) else {
            throw CocoaError(.fileNoSuchFile)
        }
        return try FileChunkReader(regularFileAt: selected.apkPath, under: folder, capacity: capacity)
    }

    public func openApk(in folder: URL, capacity: Int) throws -> FileChunkReader {
        try FileChunkReader(regularFileAt: apkPath, under: folder, capacity: capacity)
    }

    public func apkURL(for provider: RootProvider, in folder: URL) -> URL? {
        variant(for: provider).map { folder.appendingPathComponent($0.apkPath) }
    }

    public func apkURL(in folder: URL) -> URL { folder.appendingPathComponent(apkPath) }
}

/// The guest's root: the person's switch, and what the application keeps so
/// that a start that cannot boot with Magisk does not trap the person
/// (`RootFallbackRule`) and the Magisk app is put in once and not forced back
/// (`RootInstallRule`). It belongs to the guest: erasing the guest returns it
/// to off.
public struct RootState: Equatable, Codable, Sendable {
    /// What Home says of a root the application changed or paused itself.
    public enum Attention: String, Codable, Sendable {
        /// A start with root ended before Android booted: starts are without
        /// root until the person decides.
        case failedStart
        /// The same, and the switch was turned off with it.
        case turnedOffAfterFailure
        /// The person stopped a start with root before Android booted.
        case stoppedStart
    }

    /// Selected root provider; nil when root is off.
    public var provider: RootProvider?

    /// The person's switch. Off for a new guest and for one stored before the
    /// switch existed; legacy `on: true` migrates to `.magisk`.
    public var on: Bool {
        get { provider != nil }
        set {
            if newValue {
                if provider == nil { provider = .magisk }
            } else {
                provider = nil
            }
        }
    }

    /// Selected provider for the start being handed to the runtime. Never saved.
    public var startProvider: RootProvider?

    /// Whether the start being handed to the runtime asks for a root ramdisk.
    /// Never saved.
    public var startRooted: Bool {
        get { startProvider != nil }
        set {
            if newValue {
                if startProvider == nil { startProvider = provider ?? .magisk }
            } else {
                startProvider = nil
            }
        }
    }

    /// The start that is being handed to the runtime is the person's "Start in
    /// safe mode": a start with root that asks the runtime for the one-shot
    /// safe-mode argument. Never saved, like `startRooted`, so that no later
    /// start repeats it.
    public var startSafe = false
    /// What Home owes the person, if anything.
    public var attention: Attention?
    /// Magisk app version code put in during this period of Magisk being on.
    public var appVersionCode: Int?
    /// The application has put the Magisk app in this guest at some time.
    public var appEverHandled = false
    /// KernelSU app version code put in during this period of KernelSU being on.
    public var ksuAppVersionCode: Int?
    /// The application has put the KernelSU app in this guest at some time.
    public var ksuAppEverHandled = false
    /// The identity the KernelSU install records describe. Earlier records describe the official APK.
    private var ksuManager: RootRelease.KsuManager = .official

    /// The last install of the Magisk app the application ran, and why, for
    /// the bug report.
    public struct AppInstall: Equatable, Codable, Sendable {
        public enum Reason: String, Codable, Sendable {
            /// The guest said there was no app, or could not be asked.
            case absent
            /// The app there was older than the release's.
            case older
            /// An app of that package name was there and the state did not
            /// say the application put it in for this release.
            case notRecorded
        }

        public var reason: Reason
        /// The install ended well; false for one that failed or ran out of time.
        public var installed: Bool
        /// Whether the app was on Android's screen after that install
        /// (`MagiskAppOpening`); nil when no open was tried, as for an install
        /// that failed or one an older application recorded.
        public var opened: Bool?

        public init(reason: Reason, installed: Bool, opened: Bool? = nil) {
            self.reason = reason
            self.installed = installed
            self.opened = opened
        }
    }

    public var appInstall: AppInstall?
    public var ksuAppInstall: AppInstall?

    /// The last start with root found the Magisk app absent and
    /// `RootInstallRule` kept it out.
    public var appAbsentKept = false
    public var ksuAppAbsentKept = false

    /// The release the person closed the rooted update notice for (Home's
    /// "Root is on" card under "System image updated"): the card stays away
    /// for that update, a restored copy of it included.
    public var updateNoticeClosed: String?

    public init() {}

    /// Starts are without root while a failed start waits for the person.
    public var paused: Bool { attention == .failedStart }

    public func versionCode(for provider: RootProvider) -> Int? {
        provider == .kernelsu ? ksuAppVersionCode : appVersionCode
    }

    public mutating func setVersionCode(_ code: Int?, for provider: RootProvider) {
        if provider == .kernelsu { ksuAppVersionCode = code } else { appVersionCode = code }
    }

    public func everHandled(for provider: RootProvider) -> Bool {
        provider == .kernelsu ? ksuAppEverHandled : appEverHandled
    }

    public mutating func setEverHandled(_ handled: Bool, for provider: RootProvider) {
        if provider == .kernelsu { ksuAppEverHandled = handled } else { appEverHandled = handled }
    }

    public func installRecord(for provider: RootProvider) -> AppInstall? {
        provider == .kernelsu ? ksuAppInstall : appInstall
    }

    public mutating func setInstallRecord(_ record: AppInstall?, for provider: RootProvider) {
        if provider == .kernelsu { ksuAppInstall = record } else { appInstall = record }
    }

    public func absentKept(for provider: RootProvider) -> Bool {
        provider == .kernelsu ? ksuAppAbsentKept : appAbsentKept
    }

    public mutating func setAbsentKept(_ kept: Bool, for provider: RootProvider) {
        if provider == .kernelsu { ksuAppAbsentKept = kept } else { appAbsentKept = kept }
    }

    public mutating func setProvider(_ next: RootProvider?) {
        let previous = provider
        provider = next
        attention = nil
        appAbsentKept = false
        ksuAppAbsentKept = false
        if next == nil {
            appVersionCode = nil
            appInstall = nil
            ksuAppVersionCode = nil
            ksuAppInstall = nil
        } else if previous != nil, previous != next {
            if previous == .magisk {
                appVersionCode = nil
                appInstall = nil
            } else {
                ksuAppVersionCode = nil
                ksuAppInstall = nil
            }
        }
    }

    /// The switch changed by the person. Off ends the period (and what waited
    /// for a decision); on, with nothing pending, begins a new one.
    public mutating func setOn(_ on: Bool) {
        setProvider(on ? (provider ?? .magisk) : nil)
    }

    /// The data disk was replaced by another (a snapshot restored).
    public mutating func dataDiskReplaced() {
        appVersionCode = nil
        appEverHandled = false
        appInstall = nil
        appAbsentKept = false
        resetKsuApp(for: .official)
    }

    private mutating func resetKsuApp(for manager: RootRelease.KsuManager) {
        ksuManager = manager
        ksuAppEverHandled = false
        forgetApp(for: .kernelsu)
    }

    /// A changed identity gets its own first installation even at the same version.
    public func forManager(_ variant: RootRelease.Variant) -> Self {
        guard let manager = variant.ksuManager, manager != ksuManager else { return self }
        var state = self
        state.resetKsuApp(for: manager)
        return state
    }

    public mutating func forgetApp(for target: RootProvider) {
        setVersionCode(nil, for: target)
        setInstallRecord(nil, for: target)
        setAbsentKept(false, for: target)
    }

    public mutating func forgetApp() {
        forgetApp(for: provider ?? .magisk)
    }

    public mutating func adoptApp(from learned: RootState, for target: RootProvider) {
        guard provider == target else { return }
        if target == .kernelsu, ksuManager != learned.ksuManager {
            resetKsuApp(for: learned.ksuManager)
        }
        setEverHandled(everHandled(for: target) || learned.everHandled(for: target), for: target)
        if let code = learned.versionCode(for: target) {
            setVersionCode(max(versionCode(for: target) ?? 0, code), for: target)
        }
        if let install = learned.installRecord(for: target) {
            setInstallRecord(install, for: target)
        }
    }

    public mutating func adoptApp(from learned: RootState) {
        guard let active = provider else { return }
        adoptApp(from: learned, for: active)
    }

    /// "Try with root again": the pause ends and the start that follows boots
    /// the selected root provider.
    public mutating func tryAgain() {
        if provider == nil { provider = .magisk }
        attention = nil
    }

    private enum CodingKeys: String, CodingKey {
        case on, provider, attention, appVersionCode, appEverHandled, appInstall, appAbsentKept
        case ksuManager, ksuAppVersionCode, ksuAppEverHandled, ksuAppInstall, ksuAppAbsentKept, updateNoticeClosed
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        let explicitProvider = try? values.decodeIfPresent(RootProvider.self, forKey: .provider)
        let legacyOn = try values.decodeIfPresent(Bool.self, forKey: .on) ?? false
        if let explicitProvider {
            provider = explicitProvider
        } else {
            provider = legacyOn ? .magisk : nil
        }
        attention = try? values.decodeIfPresent(Attention.self, forKey: .attention)
        appVersionCode = try values.decodeIfPresent(Int.self, forKey: .appVersionCode)
        appEverHandled = try values.decodeIfPresent(Bool.self, forKey: .appEverHandled) ?? false
        appInstall = try? values.decodeIfPresent(AppInstall.self, forKey: .appInstall)
        appAbsentKept = (try? values.decodeIfPresent(Bool.self, forKey: .appAbsentKept)) ?? false
        ksuManager = try values.decodeIfPresent(RootRelease.KsuManager.self, forKey: .ksuManager) ?? .official
        ksuAppVersionCode = try? values.decodeIfPresent(Int.self, forKey: .ksuAppVersionCode)
        ksuAppEverHandled = (try? values.decodeIfPresent(Bool.self, forKey: .ksuAppEverHandled)) ?? false
        ksuAppInstall = try? values.decodeIfPresent(AppInstall.self, forKey: .ksuAppInstall)
        ksuAppAbsentKept = (try? values.decodeIfPresent(Bool.self, forKey: .ksuAppAbsentKept)) ?? false
        updateNoticeClosed = try? values.decodeIfPresent(String.self, forKey: .updateNoticeClosed)
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(on, forKey: .on)
        if let provider {
            try container.encode(provider, forKey: .provider)
        }
        try container.encodeIfPresent(attention, forKey: .attention)
        try container.encodeIfPresent(appVersionCode, forKey: .appVersionCode)
        try container.encode(appEverHandled, forKey: .appEverHandled)
        try container.encodeIfPresent(appInstall, forKey: .appInstall)
        try container.encode(appAbsentKept, forKey: .appAbsentKept)
        if ksuManager != .official { try container.encode(ksuManager, forKey: .ksuManager) }
        try container.encodeIfPresent(ksuAppVersionCode, forKey: .ksuAppVersionCode)
        if ksuAppEverHandled {
            try container.encode(ksuAppEverHandled, forKey: .ksuAppEverHandled)
        }
        try container.encodeIfPresent(ksuAppInstall, forKey: .ksuAppInstall)
        if ksuAppAbsentKept {
            try container.encode(ksuAppAbsentKept, forKey: .ksuAppAbsentKept)
        }
        try container.encodeIfPresent(updateNoticeClosed, forKey: .updateNoticeClosed)
    }
}

extension Guest {
    /// Which root provider a start in `mode` boots, or nil for the stock ramdisk.
    public func bootRootProvider(
        mode: StartMode, availableProviders: [RootProvider], withoutRootOnce: Bool = false
    ) -> RootProvider? {
        guard mode == .normal, let chosen = root.provider, availableProviders.contains(chosen),
            !root.paused, !withoutRootOnce
        else { return nil }
        return chosen
    }

    /// Whether a start in `mode` boots a root ramdisk.
    public func bootsRooted(mode: StartMode, releaseCarriesRoot: Bool, withoutRootOnce: Bool = false) -> Bool {
        mode == .normal && root.on && releaseCarriesRoot && !root.paused && !withoutRootOnce
    }
}

/// How the guest is asked about a root manager app.
public enum MagiskApp {
    public static let package = "com.topjohnwu.magisk"

    static func probeCommand(package: String) -> String {
        "pm list packages --show-versioncode \(package)"
    }

    /// One line per package whose name contains the filter:
    /// `package:com.topjohnwu.magisk versionCode:31100`.
    static let probeCommand = probeCommand(package: package)
    /// What the guest says of the app.
    public enum Presence: Equatable, Sendable {
        case absent
        case installed(versionCode: Int)
        /// The guest could not be asked, or its answer was not the line.
        case unknown
    }

    /// The presence an answer states. Only the exact package counts, and a
    /// line that is not `package:<name> versionCode:<digits>` is no answer.
    static func presence(of output: GuestShellOutput, package: String = package) -> Presence {
        guard output.exitCode == 0 else { return .unknown }
        var found: Presence = .absent
        for line in output.text.split(whereSeparator: \.isNewline) {
            let words = line.split(separator: " ")
            guard words.count >= 2, words[0].hasPrefix("package:") else { return .unknown }
            guard words[0].dropFirst("package:".count) == package else { continue }
            guard words[1].hasPrefix("versionCode:"),
                let code = Int(words[1].dropFirst("versionCode:".count)), code >= 0
            else { return .unknown }
            found = .installed(versionCode: code)
        }
        return found
    }

    public static func presence(
        shell: any GuestShell, package: String = package, limit: Duration
    ) async -> Presence {
        guard let output = try? await shell.run(probeCommand(package: package), limit: limit) else {
            return .unknown
        }
        return presence(of: output, package: package)
    }

    static func uninstallCommand(package: String) -> String {
        "pm uninstall --user 0 \(package)"
    }

    static let uninstallCommand = uninstallCommand(package: package)

    /// Removes the app; whether the guest says it did.
    public static func uninstall(
        shell: any GuestShell, package: String = package, limit: Duration
    ) async -> Bool {
        guard let output = try? await shell.run(uninstallCommand(package: package), limit: limit) else {
            return false
        }
        return output.exitCode == 0
    }
}
