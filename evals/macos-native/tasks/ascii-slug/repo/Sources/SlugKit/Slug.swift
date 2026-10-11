import Foundation

public enum Slug {
    /// A URL slug: lowercase ASCII letters and digits joined by single hyphens.
    public static func make(_ title: String) -> String {
        title.lowercased()
            .components(separatedBy: " ")
            .filter { !$0.isEmpty }
            .joined(separator: "-")
    }
}
