# Async & Concurrency

Goal: an operation's latency equals its longest chain of dependent waits rather than the sum of independent ones, and no task stalls the others sharing its executor.

- **Independent waits overlap, within a bound.** **When** awaited calls in a sequence or loop do not consume each other's results, issue them concurrently with a limit sized to the downstream's capacity (semaphore, pool size, task-group limit); a single batched call replaces them whenever the downstream offers one.
- **Shared executors run only non-blocking work.** Synchronous I/O, CPU-heavy computation, and blocking library calls reached from an event loop or UI thread move to a worker thread or process, or use the library's non-blocking variant.
- **Locks cover only the critical section.** Hold a lock exactly across the read-check-write it protects, with awaits, I/O, and callbacks outside it; acquire multiple locks in one fixed global order.
- **A check and its action share one atomic step.** **When** code checks shared state and then acts on the result, either no await or yield separates them, or a lock or atomic operation spans both.
- **Every wait has a deadline and a cancellation path.** Awaits on external work carry a timeout; cancelling a parent cancels its children; held resources release in `finally` blocks or scoped acquisition on every exit path.
- **Every spawned task has an owner.** Each task is awaited by, or held and supervised by, a scope that observes its failure; the failure policy (one failure cancels siblings, or each result is isolated) follows the declared contract.
