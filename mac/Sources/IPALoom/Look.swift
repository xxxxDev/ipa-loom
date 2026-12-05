import AppKit
import SwiftUI

/// In recent SDKs `@State` is a macro whose plugin ships only with Xcode. The Command Line
/// Tools are enough to build this app, so the views use the property wrapper by this name.
typealias ViewState = SwiftUI.State

// Liquid Glass on macOS 26 and later, the closest older look before it. The build script
// records the current SDK in the binary, so the window and plain controls take the system's
// glass by themselves; these cover the cards and the main buttons.
enum GlassLook {
    /// Set once, before any window, by the layout pictures a debug build draws: they are
    /// drawn outside the window server, which is what renders glass.
    nonisolated(unsafe) static var plain = false
}

extension View {
    /// A rounded glass panel around a group of content.
    @ViewBuilder func glassCard(cornerRadius: CGFloat = 20, padding: CGFloat = 22) -> some View {
        let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        if #available(macOS 26, *), !GlassLook.plain {
            self.padding(padding).glassEffect(.regular, in: shape)
        } else {
            self.padding(padding).background(.regularMaterial, in: shape)
        }
    }

    /// A glass capsule, for the link field.
    @ViewBuilder func glassCapsule() -> some View {
        if #available(macOS 26, *), !GlassLook.plain {
            self.glassEffect(.regular.interactive(), in: Capsule())
        } else {
            self.background(.regularMaterial, in: Capsule())
        }
    }

    /// The page's main action: blue-tinted glass.
    /// The green button that begins first setup.
    func startButtonStyle() -> some View { buttonStyle(StartButtonStyle()) }

    @ViewBuilder func primaryButtonStyle() -> some View {
        if #available(macOS 26, *), !GlassLook.plain {
            self.buttonStyle(.glass(.regular.tint(Palette.blue.opacity(0.6)).interactive())).foregroundStyle(.white)
        } else {
            self.buttonStyle(.borderedProminent)
        }
    }

    /// Clear glass, untinted.
    @ViewBuilder func secondaryButtonStyle() -> some View {
        if #available(macOS 26, *), !GlassLook.plain {
            self.buttonStyle(.glass(.regular.interactive())).tint(nil)
        } else {
            self.buttonStyle(.bordered)
        }
    }
}

/// The app's type sizes, a step larger than the system's small defaults for a window that is
/// read at arm's length.
extension Font {
    static let tiny = Font.system(size: 12)
    static let small = Font.system(size: 13)
    static let note = Font.system(size: 14)
    static let text = Font.system(size: 15)
    static let heading = Font.system(size: 15, weight: .semibold)
    static let section = Font.system(size: 18)
    static let pageTitle = Font.system(size: 24)
    static let hero = Font.system(size: 30)
}

/// The app's colours: the logo's blue on dark paper. The app has one look, dark.
enum Palette {
    static let blue = Color(red: 0x08 / 255, green: 0x66 / 255, blue: 0xFF / 255)
    static let green = rgb(0x5FE389)
    static let amber = rgb(0xFFB84D)
    static let red = rgb(0xFF7B72)
    static let paper = rgb(0x15181D)
    static let ink = rgb(0xF2F4F7)
    static let muted = rgb(0x9AA6B6)
    static let line = rgb(0x2B323D)

    private static func rgb(_ value: UInt32) -> Color {
        Color(.sRGB, red: Double(value >> 16 & 0xFF) / 255, green: Double(value >> 8 & 0xFF) / 255,
              blue: Double(value & 0xFF) / 255)
    }
}

/// Paper with a faint grid and a blue glow behind the window's content, so the glass above
/// it has something to show.
struct WindowBackdrop: View {
    var body: some View {
        ZStack {
            Palette.paper
            Canvas { context, size in
                var grid = Path()
                let step: CGFloat = 28
                for x in stride(from: 0, through: size.width, by: step) { grid.addRect(CGRect(x: x, y: 0, width: 1, height: size.height)) }
                for y in stride(from: 0, through: size.height, by: step) { grid.addRect(CGRect(x: 0, y: y, width: size.width, height: 1)) }
                context.fill(grid, with: .color(Palette.line.opacity(0.55)))
            }
            .mask(RadialGradient(colors: [.black, .clear], center: .topLeading, startRadius: 0, endRadius: 760))
            RadialGradient(colors: [Palette.blue.opacity(0.28), .clear], center: .topLeading, startRadius: 0, endRadius: 560)
            RadialGradient(colors: [Palette.blue.opacity(0.12), .clear], center: .bottomTrailing, startRadius: 0, endRadius: 460)
        }
        .ignoresSafeArea()
    }
}

/// A coloured tile with the app's initial, standing in for its icon.
struct LetterTile: View {
    var name: String
    var size: CGFloat = 40

    private static let gradients: [[Color]] = [
        [Color(red: 1.0, green: 0.62, blue: 0.26), Color(red: 1.0, green: 0.37, blue: 0.38)],
        [Color(red: 0.37, green: 0.91, blue: 0.87), Color(red: 0.18, green: 0.5, blue: 0.93)],
        [Color(red: 0.69, green: 0.42, blue: 0.7), Color(red: 0.27, green: 0.41, blue: 0.86)],
        [Color(red: 0.66, green: 0.88, blue: 0.39), Color(red: 0.23, green: 0.66, blue: 0.34)],
        [Color(red: 1.0, green: 0.81, blue: 0.36), Color(red: 1.0, green: 0.62, blue: 0.04)],
    ]

    var body: some View {
        let seed = name.unicodeScalars.reduce(0) { ($0 &* 31 &+ Int($1.value)) & 0xFFFF }
        let colors = LetterTile.gradients[seed % LetterTile.gradients.count]
        RoundedRectangle(cornerRadius: size * 0.24, style: .continuous)
            .fill(LinearGradient(colors: colors, startPoint: .topLeading, endPoint: .bottomTrailing))
            .frame(width: size, height: size)
            .overlay(Text(String(name.prefix(1)).uppercased()).font(.system(size: size * 0.44, weight: .bold)).foregroundStyle(.white))
            .accessibilityHidden(true)
    }
}

/// A small rounded label: "Verified", "Failed".
struct Tag: View {
    var text: String
    var color: Color
    var body: some View {
        Text(text).font(.small.weight(.semibold)).foregroundStyle(color)
            .padding(.horizontal, 9).padding(.vertical, 3)
            .background(color.opacity(0.16), in: Capsule())
            .overlay(Capsule().strokeBorder(color.opacity(0.35), lineWidth: 1))
    }
}

/// Shows a file in Finder: a folder for a decrypted file, a locked document for a kept
/// encrypted original. The words are in the tooltip and for VoiceOver.
struct RevealButton: View {
    @EnvironmentObject var model: AppModel
    var file: StoredFile
    var encrypted = false

    var body: some View {
        let title = encrypted ? "Show the encrypted original in Finder" : "Show in Finder"
        Button { model.reveal(file) } label: {
            Image(systemName: encrypted ? "lock.doc" : "folder").font(.text)
                .foregroundStyle(encrypted ? Palette.amber : Palette.blue)
                .frame(width: 30, height: 26).contentShape(Rectangle())
        }
        .buttonStyle(.plain).help(title).accessibilityLabel(title)
    }
}

/// Deletes one decrypted version, after the model asks.
struct DeleteButton: View {
    @EnvironmentObject var model: AppModel
    var action: () -> Void

    var body: some View {
        let busy = model.session?.isRunning == true || model.setup?.isRunning == true
        Button(action: action) {
            Image(systemName: "trash").font(.text).foregroundStyle(Palette.muted)
                .frame(width: 30, height: 26).contentShape(Rectangle())
        }
        .buttonStyle(.plain).disabled(busy)
        .help(busy ? "Available when no run is in progress" : "Delete this version").accessibilityLabel("Delete this version")
    }
}

/// One IPA in a card: what it is, its name and size, and a way to find it.
struct FileRow: View {
    @EnvironmentObject var model: AppModel
    var title: String
    var file: StoredFile?
    var missing: String
    var encrypted: Bool
    /// Deletes the run this file belongs to; rows that only show a file leave it out.
    var delete: (() -> Void)? = nil

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: encrypted ? "lock.doc" : "doc.zipper")
                .font(.section).foregroundStyle(encrypted ? Palette.amber : Palette.green).frame(width: 26)
            VStack(alignment: .leading, spacing: 1) {
                Text(title).font(.note)
                Text(file.map { "\($0.name) · \(ByteCountFormatter.string(fromByteCount: $0.size, countStyle: .file))" } ?? missing)
                    .font(.small).foregroundStyle(Palette.muted).lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: 8)
            if let file {
                RevealButton(file: file)
                if let delete { DeleteButton(action: delete) }
            }
        }
        .padding(.horizontal, 10).padding(.vertical, 8)
        .background(Palette.ink.opacity(0.05), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
        .opacity(file == nil ? 0.6 : 1)
    }
}

extension Date {
    /// "Today 14:02", "Yesterday 09:10", or the date.
    var shortLabel: String {
        let calendar = Calendar.current
        let time = formatted(date: .omitted, time: .shortened)
        if calendar.isDateInToday(self) { return "Today " + time }
        if calendar.isDateInYesterday(self) { return "Yesterday " + time }
        return formatted(date: .abbreviated, time: .shortened)
    }
}

/// A solid green capsule: the one action a Mac that was never set up should take.
struct StartButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View { Face(configuration: configuration) }

    /// Reads whether the button is enabled, which a style can only do from a view.
    private struct Face: View {
        let configuration: Configuration
        @Environment(\.isEnabled) private var enabled
        var body: some View {
            configuration.label
                .font(.heading).foregroundStyle(.white.opacity(enabled ? 1 : 0.55))
                .padding(.horizontal, 22).padding(.vertical, 10)
                .background(Color(red: 0.12, green: 0.64, blue: 0.33).opacity(!enabled ? 0.35 : configuration.isPressed ? 0.75 : 1), in: Capsule())
        }
    }
}

/// The button that leads to the next step: green, with an arrow, at the bottom right.
struct NextButton: View {
    var title: String
    var action: () -> Void
    var body: some View {
        Button(action: action) {
            Label(title, systemImage: "arrow.right").labelStyle(TrailingIconLabelStyle())
        }
        .startButtonStyle()
    }
}

/// A step's page: its content scrolls, and its buttons stay along the bottom, with the way
/// onward at the bottom right.
struct StepPage<Content: View, Leading: View, Trailing: View>: View {
    @ViewBuilder var content: Content
    @ViewBuilder var leading: Leading
    @ViewBuilder var trailing: Trailing

    var body: some View {
        VStack(spacing: 0) {
            ScrollView {
                content.frame(maxWidth: 860).frame(maxWidth: .infinity).padding(.horizontal, 28).padding(.vertical, 20)
            }
            Divider().opacity(0.5)
            HStack(spacing: 12) {
                leading
                Spacer()
                trailing
            }
            .controlSize(.large)
            .frame(maxWidth: 860).frame(maxWidth: .infinity)
            .padding(.horizontal, 28).padding(.vertical, 16)
        }
    }
}

/// A label whose icon follows its title, for buttons that lead onward.
struct TrailingIconLabelStyle: LabelStyle {
    func makeBody(configuration: Configuration) -> some View {
        HStack(spacing: 8) { configuration.title; configuration.icon }
    }
}

/// Tool output in its own scrolling box that follows the newest line, so the page stays put.
struct OutputBox: View {
    var lines: [String]
    var height: CGFloat = 220
    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                Text(lines.suffix(200).joined(separator: "\n"))
                    .font(.small.monospaced()).foregroundStyle(Palette.muted)
                    .frame(maxWidth: .infinity, alignment: .leading).textSelection(.enabled)
                    .padding(14).id("end")
            }
            .frame(height: height)
            .background(Color.black.opacity(0.28), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).strokeBorder(Palette.line))
            .padding(.top, 8)
            .onAppear { proxy.scrollTo("end", anchor: .bottom) }
            .onChange(of: lines) { proxy.scrollTo("end", anchor: .bottom) }
        }
    }
}
