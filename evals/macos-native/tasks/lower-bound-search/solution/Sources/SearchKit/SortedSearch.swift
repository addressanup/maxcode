public enum SortedSearch {
    /// The first index whose element is not less than `value` in an ascending array.
    public static func lowerBound<T: Comparable>(of value: T, in elements: [T]) -> Int {
        var low = 0
        var high = elements.count
        while low < high {
            let middle = low + (high - low) / 2
            if elements[middle] < value {
                low = middle + 1
            } else {
                high = middle
            }
        }
        return low
    }
}
