import SwiftUI

/// Round 3 palette. Lime is for actions only.
enum Theme {
    static let base = Color(hex: 0x0B0A10)
    static let lavender = Color(hex: 0xB2A1E1)
    static let purple = Color(hex: 0x6B58B0)
    static let deepPurple = Color(hex: 0x2A2342)
    static let lime = Color(hex: 0xC6F432)
    static let textPrimary = Color(hex: 0xEEEAF6)
    static let textSecondary = Color(hex: 0xA9A3BC)
    static let textTertiary = Color(hex: 0x6F6A80)

    static let ledAmber = Color(hex: 0xF5A524)
    static let ledGreen = Color(hex: 0x3FD17A)
    static let ledUnlit = Color(hex: 0x3A3648)
    static let ledWhite = Color(hex: 0xFFFFFF)
    static let ledRed = Color(hex: 0xFF6B6B)
}

extension Color {
    init(hex: UInt32) {
        self.init(
            .sRGB,
            red: Double((hex >> 16) & 0xFF) / 255,
            green: Double((hex >> 8) & 0xFF) / 255,
            blue: Double(hex & 0xFF) / 255,
            opacity: 1
        )
    }
}
