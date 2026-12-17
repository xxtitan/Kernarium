// SPDX-License-Identifier: GPL-2.0-or-later

import AndariumCore
import SwiftUI

// MARK: Root

/// Root access (Magisk) for the guest: one row with a switch and a note under
/// it, in a section of its own after Capabilities. Under the switch, a row for
/// the Magisk app appears when the last start with root found it absent
/// (`RootState.appAbsentKept`), with Reinstall. It is shown only while the
/// release this copy carries has root (`AppModel.rootAvailable`), so a copy
/// without it has no trace of the feature. The switch applies at the next
/// start; Home is only shown while Android is stopped.
struct RootSection: View {
    @Environment(AppModel.self) private var model

    var body: some View {
        if model.guest != nil, model.rootAvailable {
            let provider = model.displayedRootProvider
            HomeSection(title: RootWords.sectionTitle) {
                RootRow()
                if model.rootAppReinstallOffered {
                    RowDivider()
                    SystemRow(
                        symbol: "arrow.down.app.fill",
                        title: RootWords.stepTitle(for: provider),
                        subtitle: RootWords.appAbsent,
                        button: SystemRowButton(
                            title: RootWords.reinstall, identifier: "home-root-reinstall",
                            accessibilityName: RootWords.reinstallName(for: provider),
                            accessibilityHint: RootWords.reinstallHint(for: provider),
                            isEnabled: !model.jitCoordinator.startWaitsForStikDebug,
                            action: { model.reinstallRootApp() }))
                }
            } footer: {
                SectionNote(model.usesRootMenu ? RootWords.menuNote : RootWords.note)
            }
            .id("root")
        }
    }
}

struct RootRow: View {
    @Environment(AppModel.self) private var model

    /// A key, which is what the person holds to Android as root.
    static let symbol = "key.fill"

    var body: some View {
        if model.usesRootMenu {
            Menu {
                Toggle(isOn: Binding(
                    get: { model.rootProvider == nil },
                    set: { if $0 { model.selectRootProvider(nil) } })
                ) {
                    Text(RootWords.offChoice)
                }
                ForEach(model.availableRootProviders, id: \.self) { provider in
                    Toggle(isOn: Binding(
                        get: { model.rootProvider == provider },
                        set: { if $0 { model.selectRootProvider(provider) } })
                    ) {
                        Text(verbatim: provider.displayName)
                    }
                }
            } label: {
                HStack(spacing: 12) {
                    IconTile(symbol: Self.symbol)
                    VStack(alignment: .leading, spacing: 1) {
                        Text(RootWords.rowTitle)
                            .foregroundStyle(.primary)
                        Text(RootWords.choiceTitle(model.rootProvider))
                            .font(.footnote)
                            .foregroundStyle(Color.accentColor)
                        if model.rootAttention == .failedStart {
                            Text(RootWords.paused)
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 8)
                    Image(systemName: "chevron.up.chevron.down")
                        .font(.footnote.weight(.semibold))
                        .foregroundStyle(.secondary)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 6)
                .frame(minHeight: 54)
                .contentShape(.rect)
            }
            .tint(Color.primary)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(Text(RootWords.rowTitle))
            .accessibilityValue(Text(RootWords.choiceTitle(model.rootProvider)))
            .accessibilityIdentifier("home-root-menu")
        } else {
            OptionRow(
                title: RootWords.rowTitle, symbol: Self.symbol,
                detail: model.rootAttention == .failedStart ? RootWords.paused : nil
            ) {
                Toggle(RootWords.rowTitle, isOn: Binding(
                    get: { model.rootOn },
                    set: { model.setRoot($0) }
                ))
                .labelsHidden()
                .accessibilityIdentifier("home-root-switch")
            }
        }
    }
}

/// The alert that asks before root is turned on: what a granted app can do.
struct RootWarningAlert: ViewModifier {
    @Environment(AppModel.self) private var model

    func body(content: Content) -> some View {
        content.alert(
            RootWords.warningTitle,
            isPresented: Binding(
                get: { model.rootWarningShowing },
                set: { if !$0 { model.cancelRootWarning() } }
            )
        ) {
            Button("Turn On") { model.confirmRoot() }
                .accessibilityIdentifier("home-root-warning-turn-on")
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(RootWords.warningBody(for: model.displayedRootProvider).keepingTogether)
        }
    }
}

/// The alert that asks before a safe start: what the start changes and for how long.
struct RootSafeStartAlert: ViewModifier {
    @Environment(AppModel.self) private var model

    func body(content: Content) -> some View {
        content.alert(
            RootWords.safeStartTitle,
            isPresented: Binding(
                get: { model.rootSafeStartAlertShowing },
                set: { if !$0 { model.cancelSafeStart() } }
            )
        ) {
            Button("Start") { model.startSafely() }
                .accessibilityIdentifier("home-root-safe-start-confirm")
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(RootWords.safeStartMessage(for: model.displayedRootProvider).keepingTogether)
        }
    }
}

extension View {
    func rootSafeStartAlert() -> some View { modifier(RootSafeStartAlert()) }
    func rootWarningAlert() -> some View { modifier(RootWarningAlert()) }
}

/// What Home owes the person after a start with root that did not finish
/// (`RootFallbackRule`): paused with the two ways out, turned off, or a start
/// the person stopped. Only where the release carries root.
struct RootNoticeCard: View {
    @Environment(AppModel.self) private var model

    /// "Start in safe mode", which asks first (`RootSafeStartAlert`).
    private var safeStart: NoticeAction {
        NoticeAction(
            label: RootWords.safeStart, identifier: "root-notice-safe-start",
            disabled: model.jitCoordinator.startWaitsForStikDebug, perform: { model.askSafeStart() })
    }

    var body: some View {
        if model.rootAvailable, let attention = model.rootAttention {
            switch attention {
            case .failedStart:
                let tryAgain = NoticeAction(
                    label: RootWords.tryAgain, identifier: "root-notice-try-again",
                    disabled: model.jitCoordinator.startWaitsForStikDebug,
                    perform: { withAnimation { model.tryRootAgain() } })
                let turnOff = NoticeAction(
                    label: RootWords.turnOff, identifier: "root-notice-turn-off",
                    perform: { withAnimation { model.setRoot(false) } })
                if model.rootSafeStartOffered {
                    NoticeCard(
                        symbol: "exclamationmark.triangle.fill", color: .orange,
                        title: RootWords.pausedTitle,
                        text: RootWords.pausedTextSafe(for: model.displayedRootProvider),
                        action: safeStart, secondAction: tryAgain, thirdAction: turnOff
                    )
                    .accessibilityIdentifier("home-root-notice")
                } else {
                    NoticeCard(
                        symbol: "exclamationmark.triangle.fill", color: .orange,
                        title: RootWords.pausedTitle, text: RootWords.pausedText,
                        action: tryAgain, secondAction: turnOff
                    )
                    .accessibilityIdentifier("home-root-notice")
                }
            case .turnedOffAfterFailure:
                NoticeCard(
                    symbol: "key.fill", color: .orange,
                    title: RootWords.turnedOffTitle, text: RootWords.turnedOffText,
                    onClose: { withAnimation { model.dismissRootNotice() } }
                )
                .accessibilityIdentifier("home-root-notice")
            case .stoppedStart:
                let without = NoticeAction(
                    label: RootWords.startWithoutRoot, identifier: "root-notice-start-without",
                    disabled: model.jitCoordinator.startWaitsForStikDebug,
                    perform: { model.start(.normal, withoutRoot: true) })
                if model.rootSafeStartOffered {
                    NoticeCard(
                        symbol: "stop.circle.fill", color: .orange,
                        title: RootWords.stoppedTitle,
                        text: RootWords.stoppedTextSafe(for: model.displayedRootProvider),
                        action: safeStart, secondAction: without,
                        onClose: { withAnimation { model.dismissRootNotice() } }
                    )
                    .accessibilityIdentifier("home-root-notice")
                } else {
                    NoticeCard(
                        symbol: "stop.circle.fill", color: .orange,
                        title: RootWords.stoppedTitle, text: RootWords.stoppedText,
                        action: without,
                        onClose: { withAnimation { model.dismissRootNotice() } }
                    )
                    .accessibilityIdentifier("home-root-notice")
                }
            }
        }
    }
}
