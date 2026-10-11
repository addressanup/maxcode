import Foundation

public enum SearchURL {
    /// A search URL such as https://api.example.com/search?q=swift&page=2.
    public static func make(query: String, page: Int) -> URL? {
        URL(string: "https://api.example.com/search?q=\(query)&page=\(page)")
    }
}
