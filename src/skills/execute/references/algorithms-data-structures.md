# Algorithms & Data Structures

Goal: every computation over a collection produces the same result on every run for every size and content the input admits, and runs at the cost of the cheapest algorithm its problem admits when that size is unbounded.

- **Lookups go through an index built once.** **When** a loop searches, matches, joins, or deduplicates against another collection, build a hash map or set keyed by the match key before the loop; use a sorted structure with binary search or an ordered map when the query asks for a range or nearest value.
- **The container follows the operation mix.** Choose each container by the operations the code performs on it most often, so that each costs constant or logarithmic time: keyed access and membership in a hash, removal at both ends in a deque, repeated minimum, maximum, or top-k in a heap. Membership tests on arrays and removal from an array's front or middle inside a loop are quadratic.
- **Overlapping subproblems are solved once.** **When** recursion or nested iteration computes a result for a subproblem state it has already computed, memoize keyed by that state or tabulate in dependency order, so cost becomes the number of states times the cost per transition; keep only the table entries later states still read when memory grows with the state space.
- **Order-based comparisons sort once.** **When** the problem compares elements pairwise by an ordering, sort once and sweep with pointers or a running state instead of comparing every pair.
- **Running state replaces recomputation.** Aggregates over windows or prefixes update incrementally as elements enter and leave; repeated range queries over a fixed sequence read prefix aggregates computed once.
- **Accumulation is amortized.** Build strings and sequences with the language's builder, join, or in-place append; concatenating immutable values or copying the accumulator on each iteration is quadratic.
- **Orderings are total and deterministic.** Comparators define a consistent ordering over every pair of admitted values, and **when** output order is observable, ties break on a stable key instead of on hash iteration order or an unstable sort.
- **Recursion depth fits the stack.** **When** recursion depth grows with an unbounded input and the runtime has a fixed stack limit, iterate with an explicit stack.
