import SwiftUI

extension Notification.Name {
    /// Asks the page to fetch fresh data (menu command / keyboard shortcut)
    static let afcRefresh = Notification.Name("afcRefresh")
}

@main
struct ForecastCollatorApp: App {
    var body: some Scene {
        WindowGroup {
            WebContainer()
                .ignoresSafeArea() // the page pads itself with env(safe-area-inset-*)
                #if targetEnvironment(macCatalyst)
                .onAppear(perform: sizeMacWindow)
                #endif
        }
        .commands {
            // Macs have no pull-to-refresh: View > Refresh, ⌘R (also works with an iPad keyboard)
            CommandGroup(after: .toolbar) {
                Button("Refresh") { NotificationCenter.default.post(name: .afcRefresh, object: nil) }
                    .keyboardShortcut("r", modifiers: .command)
            }
        }
    }

    #if targetEnvironment(macCatalyst)
    /// A first window big enough for the charts and grids; it can still be resized down to phone width
    private func sizeMacWindow() {
        for case let scene as UIWindowScene in UIApplication.shared.connectedScenes {
            scene.sizeRestrictions?.minimumSize = CGSize(width: 420, height: 500)
            scene.title = "Antarctic Forecast Collator"
        }
    }
    #endif
}
