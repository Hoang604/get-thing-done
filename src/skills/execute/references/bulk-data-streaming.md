# Bulk Data & Streaming

Goal: memory stays bounded by a chunk size whatever the input size, a malformed record or a mid-run failure leaves a state the contract admits, and the data is traversed the fewest times the computation allows.

- **Readers use the source's incremental API.** Files, query results, and payloads are consumed through line iterators, streaming parsers, server-side cursors, or response streams; materialize a whole dataset only when its size is capped at `file:line` and the consumer needs random access or several passes.
- **Writes flush in chunks.** Output accumulates into batches sized by memory and the sink's limits and is flushed per batch, instead of being built whole before writing or written one record per call.
- **One pass computes every aggregate.** **When** a computation needs several aggregates over the same dataset, compute them in a single traversal instead of re-reading the source for each.
- **Each record fails on its own.** A record that fails parsing or validation takes the outcome the contract declares for invalid records (rejected with its position, or the whole run aborted) without being silently skipped or coerced.
- **An interrupted run can be re-run.** **When** a run can fail after some chunks are written, each chunk commits atomically and writes are keyed so re-running the whole input produces the same end state as one clean run.
- **Operations larger than memory run where they fit.** **When** a sort, join, or grouping over an unbounded dataset cannot fit in memory, delegate it to the database or perform an external sort-merge keyed on the grouping key.
