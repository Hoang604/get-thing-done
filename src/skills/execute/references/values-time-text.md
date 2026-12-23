# Values, Time & Text

Goal: every computed value is exact where the domain demands exactness, means the same instant or quantity wherever it travels, and stays correct for every value its type admits.

- **Exact quantities use exact representations.** Money and other quantities whose domain demands exact results use integer minor units or a decimal type with fixed scale; rounding happens once, at the point and with the mode the contract states, and binary floating point holds only measurements that tolerate approximation.
- **Fixed-width arithmetic stays in range.** **When** an integer computation can exceed its type's range on admitted inputs, widen the type or check before the operation.
- **Instants carry their time zone.** Timestamps are stored, compared, and transmitted as zone-aware instants in UTC; conversion to a local zone happens only where a human reads or enters the value, and calendar arithmetic runs in the zone whose calendar the contract names, through the platform's time-zone database.
- **Elapsed time uses a monotonic clock.** Every measurement of elapsed time reads a monotonic clock; wall-clock time measures only calendar instants.
- **Text operates on characters a user perceives.** Length limits, truncation, and reversal of user-visible text count grapheme clusters, and byte limits are checked on the encoded form; comparison, search, and uniqueness of user-supplied text apply Unicode normalization, plus case folding only when the contract treats case as equal.
- **Parsing and formatting state their locale.** Numbers and dates exchanged between machines use a locale-independent format; locale-specific formatting applies only to human-facing output.
