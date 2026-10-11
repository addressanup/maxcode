import Foundation

public enum SearchURL {
    /// A search URL such as https://api.example.com/search?q=swift&page=2.
    public static func make(query: String, page: Int) -> URL? {
        var allowed = CharacterSet.urlQueryAllowed
        allowed.remove(charactersIn: "&=+#")
        guard let encoded = query.addingPercentEncoding(withAllowedCharacters: allowed) else { return nil }
        var components = URLComponents()
        components.scheme = "https"
        components.host = "api.example.com"
        components.path = "/search"
        components.percentEncodedQuery = "q=\(encoded)&page=\(page)"
        return components.url
    }
}
