/// Pads `text` with trailing spaces to at least `width` characters.
public func padded(_ text: String, to width: Int) -> String {
    text.count >= width ? text : text + String(repeating: " ", count: width - text.count)
}
