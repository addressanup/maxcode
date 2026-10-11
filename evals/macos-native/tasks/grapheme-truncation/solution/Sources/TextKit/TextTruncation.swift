public enum TextTruncation {
    /// Shortens `text` to at most `limit` characters, ending with "…" when shortened.
    public static func truncate(_ text: String, limit: Int) -> String {
        guard limit > 0 else { return "" }
        guard text.count > limit else { return text }
        return String(text.prefix(limit - 1)) + "…"
    }
}
