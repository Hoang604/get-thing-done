# Async Jobs, Transactional Outbox & Message Delivery Reference

## Reference Notice

This document is a domain reference consulted by `boundary-plan` when the system under design or modification introduces or modifies background jobs, transactional outboxes, event or message brokers, async workers, consumer deduplication, or dead-letter handling. Apply every contract below whose trigger condition matches the target system.

## Closed Contracts

### Outbox Message Relay Patterns

Choose from the closed set of two relay patterns when transferring committed outbox records to a message broker or queue:

| Pattern | Mechanism |
|---|---|
| `Transaction log tailing` | Tail the database transaction log to extract committed outbox writes in commit order and publish them to the broker. |
| `Polling publisher` | Poll committed rows from the outbox or staging table in bounded ordered batches, transmit them to the broker, and delete or checkpoint them after transmission succeeds. |

### Idempotent Receiver Mechanisms

Achieve consumer idempotency (`f(x) = f(f(x))`) under at-least-once delivery using one of the two closed primary mechanisms:

| Mechanism | Contract |
|---|---|
| `Explicit deduplication` | Track processed message IDs durably and discard duplicate deliveries without re-executing side effects. |
| `Naturally idempotent message semantics` | Define message payloads and state transitions so applying the same message repeatedly produces the exact same target state. |

## Pre-Contract Site Derivation

Before emitting any design contract or architecture section covering asynchronous messaging or background jobs, identify every concrete site in the target system that stages outbound jobs or events, relays outbox records, dispatches work to competing consumers, processes at-least-once deliveries, acknowledges leased messages, or quarantines failed messages. For each site individually while holding all other sites fixed, cite where it sits in the design or codebase, state the governing contract ruling (including closed-set selection where applicable), and construct every resulting contract strictly from those individual rulings. Never group multiple sites into a single shared ruling or apply these rules only as a post-hoc review.

## Core Contracts

### Atomic State Mutation & Outbound Staging

**When** a command mutates persisted state and must emit an asynchronous job or broker message, persist the outbound job or message record inside the exact same local atomic database commit boundary as the entity mutation and hand publication off to a separate relay process so uncommitted records stay invisible and rolled-back mutations discard their outbound records automatically. Never publish directly to an external queue or broker inside an open transaction, in a post-commit hook, via cross-store 2PC, or by relying on consumer retries to absorb uncommitted-read failures.

### Outbox Relay Extraction, Ordering & Durability

**When** designing the relay that transfers committed outbox or staged-job records to a message broker or queue, select either Transaction log tailing or Polling publisher, publish records in committed emission order so per-aggregate ordering holds across concurrent service instances, and delete staged rows or advance the relay checkpoint only after broker transmission succeeds so relay crashes preserve at-least-once delivery without losing records. Never remove or mark outbox records processed before broker acceptance or allow concurrent writers to publish aggregate events out of commit order.

### Polling Relay Snapshot Isolation & Idle Load

**When** implementing a Polling publisher or staged-job drain over a relational table, serialize active pollers over the staging table, fetch records in bounded ordered batches, execute select-transmit-delete in at least REPEATABLE READ isolation whenever deleting by key range so the post-transmission delete observes the exact same snapshot of rows that were selected and enqueued, and apply backoff whenever a poll returns no rows to avoid continuous no-op database queries. Never run key-range deletion under READ COMMITTED, run uncoordinated overlapping pollers over the same table, or tight-loop empty polls without backoff.

### In-Database Worker Locking vs. Bulk-Drained Dedicated Queue

**When** deciding whether background workers dequeue jobs directly from a relational database or through a dedicated queue or broker, decouple transactional staging from worker dispatch by draining primed rows in bulk into a dedicated queue or broker whenever competing-worker row locking or concurrent long-running transactions contend with OLTP database throughput or job-claim latency. Never scale competing workers locking rows directly inside a relational database that runs concurrent long-running transactions or exhibits rising job-claim lock contention.

### At-Least-Once Consumer Idempotency

**When** designing any consumer or worker receiving messages from an outbox relay, job drain, or message broker, treat delivery as at-least-once and guarantee the same resulting state whether a message is received once or multiple times by implementing receiver idempotency via either Explicit deduplication (recording processed message IDs to discard duplicates) or Naturally idempotent message semantics. Never assume exactly-once delivery from a relay or broker or leave non-idempotent side effects without explicit deduplication.

### In-Flight Visibility & Post-Processing Acknowledgment

**When** a competing consumer fetches a message or job from a queue for processing, keep the message retained on the queue and hidden from other consumers during execution, explicitly acknowledge or delete it only after processing completes, and expire unacknowledged leases after a visibility timeout so abandoned messages become visible again with an incremented receive count. Never acknowledge or delete a message upon receipt before processing completes or leave an in-flight message visible to competing consumers.

### Dead Letter Channel Quarantine, Provenance & Error-Tolerance Mode

**When** a messaging queue or stream consumer can encounter undeliverable or persistently failing messages, bound delivery attempts with a configured receive-count limit, route undeliverable messages to a designated Dead Letter Channel using local handoff without avoidable network hops where supported, preserve failure provenance metadata recording the original intended channel and the node where delivery failed, and explicitly specify on sequential stream or sink consumers whether per-message error tolerance is enabled to activate dead-letter routing or whether the consumer aborts fail-stop on error. Never allow unbounded redelivery, silently discard exhausted messages, strip original-channel provenance on quarantine, or assume dead-letter routing is active when error tolerance is disabled.

## Completion Criterion

This reference is satisfied only when every async-job, outbox, relay, worker, consumer, and dead-letter site in the target system has an individual per-site ruling covering all applicable contracts above, every closed-set choice (`Transaction log tailing` vs. `Polling publisher`, `Explicit deduplication` vs. `Naturally idempotent message semantics`) is explicitly recorded, and every resulting plan contract directly reflects those rulings.

### Verification Table Shape Anchor

| Site | Applicable Contract | Individual Ruling | Target Plan Contract |
|---|---|---|---|
| Front-counter pastry ticket rack | Single-step order receipt & kitchen handoff | Write the paid receipt and pin the kitchen slip together in one register action before passing the slip to the runner | Runner collects only paid slips; canceled checkouts leave no orphan slip |
| Oven-station spoiled order tray | Undeliverable ticket quarantine | Move tickets burned after two bake attempts to the manager's tray with original counter lane and oven number noted | Manager inspects spoiled tray without blocking active bake queue |
