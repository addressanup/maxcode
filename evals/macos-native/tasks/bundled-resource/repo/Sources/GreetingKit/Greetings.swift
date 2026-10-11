import Foundation

public enum Greetings {
    /// The greeting for an ISO 639-1 language code, read from the bundled table.
    public static func greeting(for languageCode: String) -> String? {
        guard let url = Bundle.module.url(forResource: "greetings", withExtension: "json"),
              let data = try? Data(contentsOf: url),
              let table = try? JSONDecoder().decode([String: String].self, from: data) else { return nil }
        return table[languageCode]
    }
}
