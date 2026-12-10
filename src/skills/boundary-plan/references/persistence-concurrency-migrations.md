# Persistence, Concurrency & Live Schema Migrations Reference

> **Reference Notice**: This document is a domain reference, not a blind checklist. Before applying any contract or rule below, inspect the target system's database engine, concurrency profile, deployment topology, and actual user jobs to judge whether the mechanism fits the system under design or modification.

## 1. Closed Contracts

### 1.1. SQL / MVCC Isolation-Level Anomaly Matrix

*(Grounded in Berenson et al. 1995 Table 4 and PostgreSQL 13.2 Table 13.1.)*

| Isolation Level | `P0` Dirty Write | `P1` Dirty Read | `P4` Lost Update | `P2` Fuzzy / Nonrepeatable Read | `A5A` Read Skew | `P3` Phantom | `A5B` Write Skew / Serialization Anomaly |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Read Uncommitted** *(in PostgreSQL behaves as Read Committed)* | Not possible | Possible *(not in PG)* | Possible | Possible | Possible | Possible | Possible |
| **Read Committed** | Not possible | Not possible | Possible | Possible | Possible | Possible | Possible |
| **Snapshot Isolation** *(PostgreSQL `Repeatable Read`)* | Not possible | Not possible | Not possible *(First-Committer-Wins)* | Not possible | Not possible | Sometimes possible *(not in PG)* | **Possible** |
| **Serializable** *(SSI / Locking Degree 3)* | Not possible | Not possible | Not possible | Not possible | Not possible | Not possible | Not possible |

### 1.2. PostgreSQL Live-Table DDL Lock-Conflict Classes

*(Grounded in PostgreSQL 13.3 Table 13.2.)*

| Table Lock Mode | Blocks Concurrent `SELECT` (`ACCESS SHARE`) | Blocks Concurrent DML (`ROW EXCLUSIVE`: `INSERT`/`UPDATE`/`DELETE`/`MERGE`) | Operations |
| :--- | :--- | :--- | :--- |
| `SHARE UPDATE EXCLUSIVE` | No | No | `CREATE INDEX CONCURRENTLY`, `REINDEX CONCURRENTLY`, `VACUUM` (without `FULL`), `ANALYZE`, `CREATE STATISTICS`, `COMMENT ON`, selected non-rewriting `ALTER TABLE` forms |
| `SHARE` | No | **Yes** | `CREATE INDEX` (without `CONCURRENTLY`) |
| `ACCESS EXCLUSIVE` | **Yes** | **Yes** | `DROP TABLE`, `TRUNCATE`, `REINDEX` (without `CONCURRENTLY`), `CLUSTER`, `VACUUM FULL`, `REFRESH MATERIALIZED VIEW` (without `CONCURRENTLY`), table-rewriting `ALTER TABLE` forms |

---

## 2. Generative Rules for Concurrency Control, Locking, Pagination & Migrations

### Pre-Contract Site Derivation

Before emitting `Literal Contracts`, query specifications, lock designs, or schema migration steps for a milestone governed by this reference, identify every concrete transaction boundary, multi-object lock site, distributed lock, paginated query, and live schema or index DDL operation in scope (`file:line` or target milestone), emit an individual ruling for each site while holding the other sites fixed under the rules below (grouping multiple sites into a shared ruling is invalid), and construct the milestone's contracts and migration steps strictly from those individual rulings.

### Rules

- **When** a transaction writes persisted state that depends on values it read or must preserve an invariant across concurrent writers, for a single-row read-modify-write enforce atomicity through a single-statement update, a row-level write lock acquired on read, or an isolation level that prevents Lost Update (`P4`); for an invariant spanning multiple rows or a query predicate, run all conflicting writers under `Serializable` isolation or serialize them through an explicit lock on a shared lock target; and enforce key uniqueness through database unique constraints paired with explicit conflict handling rather than pre-insert existence checks alone. Never rely on plain `Read Committed` read-then-write for shared mutations or on `Snapshot Isolation` / `Repeatable Read` alone to enforce cross-row invariants.
- **When** a transaction runs at `Repeatable Read` or `Serializable` isolation, wrap every transaction capable of serialization failure (updating `Repeatable Read` transactions and all non-deferrable `Serializable` transactions) in a bounded full-transaction retry loop triggered by serialization-failure errors (`SQLSTATE 40001`), and under `Serializable` isolation treat read results as valid—and trigger external side effects or responses from them—only after `COMMIT` succeeds unless the transaction is declared `SERIALIZABLE READ ONLY DEFERRABLE`. Never retry only a single failed statement inside an aborted snapshot transaction or expose uncommitted `Serializable` reads as final state.
- **When** a database transaction locks multiple rows or objects or operates adjacent to external I/O or waits, acquire locks on multiple objects in one deterministic global order across all code paths (retrying the whole transaction on deadlock abort whenever a static global order cannot be guaranteed), request the most restrictive lock mode needed for each object on its first lock acquisition, and bound the open transaction strictly to database integrity statements so no non-database wait or external I/O executes while the transaction is open.
- **When** multiple distributed nodes coordinate exclusive access to a shared operation or storage resource, first classify whether lock failure causes only redundant non-critical work (`efficiency`) or state corruption and invariant violation (`correctness`); for `efficiency` locks, use a single-node best-effort lease with atomic acquire-if-absent and atomic owner-verified release rather than multi-node timing-based lock quorums; for `correctness` locks, acquire the lock from a consensus-backed or transactional authority that emits a strictly monotonically increasing fencing token on every grant, attach that token to every write, and reject any write with a regressing token inside the storage boundary itself. Never rely on wall-clock TTL leases, Redlock, or client-side pre-write expiry checks to guarantee correctness.
- **When** a query paginates ordered results across pages, define a strictly deterministic `ORDER BY` ending in a unique tie-breaker column backed by a matching composite index, and default to keyset (seek) pagination filtering from the previous page's boundary values through an index-accessible range predicate (using a tuple row-value comparison when the database indexes it, or a leading single-column range access predicate paired with a tie-breaker filter when it does not). Reserve count-based skipping (`OFFSET`, two-argument `LIMIT`, or row-number lower bounds) strictly for user jobs that explicitly require jumping to arbitrary page numbers under bounded depth and accepted mutation drift.
- **When** a database schema change is backward-incompatible with code versions or consumers that will run concurrently against the same database, sequence it across three independently releasable phases: **expand** to add the new structure alongside the old while keeping both valid, **migrate** all readers, writers, and persisted data to the new structure, and **contract** to remove the old structure once zero legacy usages remain. Never apply destructive in-place column drops, renames, or incompatible type changes in one release alongside active legacy readers, and never omit the **contract** phase once migration completes.
- **When** executing index creation, index rebuilds, or schema DDL against a table serving live traffic, select DDL forms whose table lock mode does not conflict with concurrent reads or DML (using concurrent index operations rather than `SHARE`- or `ACCESS EXCLUSIVE`-locking equivalents) and keep unavoidable `ACCESS EXCLUSIVE` operations out of long-running table rewrites on active tables.

---

## 3. Completion Criterion & Verification Anchor

A design, implementation plan, or codebase modification governed by this reference is complete only when every concrete site identified by `Pre-Contract Site Derivation` has an individual ruling reflected in the plan's contracts and migrations, and is accompanied by a 4-column verification table proving every applicable rule holds on the target system:
1. **Isolation & Invariant Enforcement**: Every single-row read-modify-write prevents `P4` Lost Update, every multi-row/predicate invariant prevents `A5B` Write Skew via `Serializable` or a shared explicit lock, and every uniqueness invariant is backed by a database unique constraint with explicit conflict handling.
2. **Optimistic/SSI Retry & Read Validity**: Every updating `Repeatable Read` and non-deferrable `Serializable` transaction has a bounded full-transaction retry loop on `SQLSTATE 40001`, and `Serializable` read results are acted on only after `COMMIT` (or under `SERIALIZABLE READ ONLY DEFERRABLE`).
3. **Deadlock Avoidance & Transaction Hold Time**: Multi-object locks follow one deterministic global order (with deadlock-abort retry where static ordering is impossible), acquire the strongest needed lock mode first, and execute zero non-database waits or external I/O inside open transactions.
4. **Distributed Lock Classification & Storage Fencing**: Distributed locks are classified as `efficiency` (single-node atomic acquire + owner-checked release) or `correctness` (consensus/transactional authority issuing monotonic fencing tokens validated and rejected on regression inside the storage boundary).
5. **Deterministic Keyset Pagination**: Paginated queries use a deterministic `ORDER BY` ending in a unique tie-breaker with a matching composite index and an index-accessible keyset range predicate, reserving `OFFSET`/row-number skipping solely for explicitly required arbitrary page jumps with bounded depth and accepted drift.
6. **Parallel Change & Non-Blocking Live DDL**: Backward-incompatible live schema changes are sequenced across `expand`, `migrate`, and `contract` phases, and live-table DDL avoids blocking `SHARE` or long-held `ACCESS EXCLUSIVE` locks.

**Verification Table Shape Anchor** (illustrated in a domain-free meeting-room booking check):

| Verification Item | Governing Rule | Observable State in Target System | Verdict |
| :--- | :--- | :--- | :--- |
| Conference room double-booking guard | Room schedule overlap rule | Booking ledger rejects overlapping time intervals for the same room identifier before confirmation is issued | Passed |
