public enum TextTruncation {
    /// Shortens `text` to at most `limit` characters, ending with "…" when shortened.
    public static func truncate(_ text: String, limit: Int) -> String {
        let units = Array(text.utf16)
        guard units.count > limit else { return text }
        return String(decoding: units.prefix(limit - 1), as: UTF16.self) + "…"
    }
}
