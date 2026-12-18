// SPDX-License-Identifier: GPL-2.0-or-later

import XCTest

/// The first boot and feedback sheet show the notice only on an image without
/// GApps. The UI test bundle records which image the tested application embeds.
/// The first start uses its own guest and the Simulator's Android runtime.
@MainActor
final class NoGoogleNoticeUITests: XCTestCase {
    private let reason = "Google licenses them only to makers of certified devices."

    private func carriesGapps() throws -> Bool {
        let url = try XCTUnwrap(Bundle(for: Self.self).url(forResource: "AndroidImage", withExtension: "txt"))
        return try String(contentsOf: url, encoding: .utf8) == "gapps"
    }

    /// The elements whose label holds `text`, of any kind: SwiftUI combines a panel into one.
    private func labelled(_ text: String, in app: XCUIApplication) -> XCUIElement {
        app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", text)).firstMatch
    }

    func testFirstStartNoticeMatchesTheImageAndDisappearsAfterBoot() throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["ANDARIUM_GUEST_INSTANCE"] = "no-google-notice-\(UUID().uuidString.prefix(8))"
        // The guest's sound would play on the Mac that hosts the Simulator.
        app.launchEnvironment["KERNARIUM_AUDIO_OUTPUT"] = "null"
        app.launch()

        // No virtual machine yet: set one up, and start it.
        let setUp = app.buttons["Set up virtual machine"]
        XCTAssertTrue(setUp.waitForExistence(timeout: 120), "there is no Welcome screen")
        setUp.tap()
        let create = app.buttons["Create"]
        XCTAssertTrue(create.waitForExistence(timeout: 30), "the create sheet did not open")
        create.tap()
        // Home's button says "Start and set up" until the first start has happened.
        let start = app.buttons["Start and set up"]
        XCTAssertTrue(start.waitForExistence(timeout: 600), "the virtual machine was not created")
        start.tap()

        let note = labelled("The first-run setup may take a few minutes.", in: app)
        XCTAssertTrue(note.waitForExistence(timeout: 120), "the first boot screen did not appear")
        let status = labelled("First start", in: app)
        XCTAssertTrue(status.exists, "the first boot status is missing")
        let panel = labelled("No Google apps", in: app)
        if try carriesGapps() {
            XCTAssertFalse(panel.exists)
        } else {
            XCTAssertTrue(panel.waitForExistence(timeout: 10), "the first start has no panel")
            XCTAssertTrue(panel.label.contains(reason), "the panel says \(panel.label)")
        }
        XCTAssertTrue(app.buttons["Side keys"].waitForExistence(timeout: 1500), "Android did not reach the session")
        XCTAssertFalse(panel.exists)
        XCTAssertFalse(note.exists)
        XCTAssertFalse(status.exists)
    }

    #if FEEDBACK_MAIL

    func testFeedbackNoticeMatchesTheImageAndAnswersInPlace() throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["ANDARIUM_INPUT_PROBE"] = "1"
        app.launch()
        let keys = app.buttons["Side keys"]
        XCTAssertTrue(keys.waitForExistence(timeout: 90), "the session did not open")
        keys.tap()
        let settings = app.buttons["Settings"]
        XCTAssertTrue(settings.waitForExistence(timeout: 20), "the side keys did not open")
        settings.tap()
        XCTAssertTrue(app.navigationBars["Settings"].waitForExistence(timeout: 30), "Settings did not open")

        // Settings opens at its medium detent on an iPhone, and a list makes no row it does not show.
        let row = app.buttons["settings-send-feedback"]
        for _ in 0..<5 where !(row.waitForExistence(timeout: 3) && row.isHittable) {
            app.collectionViews.firstMatch.swipeUp()
        }
        XCTAssertTrue(row.isHittable, "Settings has no Send feedback row")
        row.tap()

        // The line is at the top of the mail, collapsed: the question and the way to the answer.
        let line = app.buttons["no-google-feedback-open"]
        let problem = app.descendants(matching: .any)["feedback-problem"]
        XCTAssertTrue(problem.waitForExistence(timeout: 30), "the feedback sheet did not open")
        if try carriesGapps() {
            XCTAssertFalse(line.exists)
            return
        }
        XCTAssertTrue(line.waitForExistence(timeout: 30), "Send feedback has no line about Google apps")
        XCTAssertTrue(line.label.contains("Missing Google apps?"), "the line says \(line.label)")
        XCTAssertTrue(line.label.contains("That\u{2019}s on purpose."), "the line says \(line.label)")
        let answer = labelled(reason, in: app)
        XCTAssertFalse(answer.exists, "the answer was open before the tap")

        // The answer opens in place, with the reason, and the mail is still there.
        line.tap()
        XCTAssertTrue(answer.waitForExistence(timeout: 10), "the answer did not open")
        XCTAssertTrue(app.buttons["Send feedback"].exists, "the mail lost its Send")

        // Closing takes the line away. The button is a 44 pt target with its own VoiceOver name (the bug-report card's
        // is "Dismiss"), and a tap 18 pt from the glyph's centre on each axis, past where a bare glyph reaches, closes it.
        let close = app.buttons["no-google-feedback-close"]
        XCTAssertTrue(close.exists, "the line has no close button")
        XCTAssertEqual(close.label, "Dismiss Google apps note")
        XCTAssertGreaterThanOrEqual(close.frame.width, 44, "the close button is narrower than 44 pt")
        XCTAssertGreaterThanOrEqual(close.frame.height, 44, "the close button is lower than 44 pt")
        close.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5)).withOffset(CGVector(dx: 18, dy: 18)).tap()
        XCTAssertTrue(answer.waitForNonExistence(timeout: 10), "the line stayed after it was closed")
        XCTAssertFalse(app.buttons["no-google-feedback-open"].exists)
    }

    #endif
}
