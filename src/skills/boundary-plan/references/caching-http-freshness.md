# Caching & HTTP Freshness Reference

## Reference Notice

This document is a domain reference consulted by `boundary-plan` when the system under design or modification introduces or modifies HTTP caching or freshness headers, CDN or reverse-proxy caching, conditional validation, in-process or external application caches, or multi-region cache invalidation. Apply every contract below whose trigger condition matches the target system.

## Closed Contracts

### Shared-Cache Reuse of `Authorization` Responses (RFC 9111 §3.5)

A shared cache MUST NOT reuse a cached response to a request containing an `Authorization` header unless the response carries and conforms to one of the following closed set of response directives:

| Directive | Effect on Shared Cache |
|---|---|
| `must-revalidate` | Permits shared-cache reuse while fresh; once stale, forbids reuse without origin validation (even if disconnected). |
| `public` | Explicitly marks the response cacheable by shared caches. |
| `s-maxage` | Permits shared-cache reuse up to `s-maxage` seconds and implies `proxy-revalidate`. |

### HTTP `Cache-Control` Response Directive Semantics (RFC 9111 §5.2.2)

| Directive | Contract |
|---|---|
| `no-store` | Neither private nor shared caches may store any part of the request or response. |
| `no-cache` | May store, but MUST NOT reuse for any subsequent request without origin validation. |
| `private` | Single-user private cache may store; shared cache MUST NOT store. |
| `public` | Explicitly permits storage, including by shared caches on authenticated requests. |
| `max-age=N` | Explicit freshness lifetime in seconds (unquoted token syntax only). |
| `s-maxage=N` | Shared-cache freshness override in seconds (unquoted token syntax only); implies `proxy-revalidate`. |
| `must-revalidate` | Once stale, MUST NOT serve stale even when disconnected (MUST return an error; `504` SHOULD). |
| `proxy-revalidate` | Same as `must-revalidate` for shared caches only. |

### HTTP Freshness Lifetime Precedence (RFC 9111 §4.2.1 — First Match Wins)

1. Shared cache with `s-maxage` -> use `s-maxage`.
2. `max-age` -> use `max-age`.
3. `Expires` -> use `Expires - Date` (using receipt time if `Date` is absent).
4. Otherwise -> heuristic freshness only on heuristically cacheable status codes or explicitly cacheable (`public`) responses (forbidden when explicit expiration exists). Conflicting directives honor the most restrictive; invalid freshness treats the response as stale.

## Pre-Contract Site Derivation

Before emitting any design contract or architecture section covering HTTP caching, CDN/proxy routing, or application/distributed caches, identify every concrete site in the target system that sets cacheability or freshness headers, negotiates variants, executes unsafe HTTP mutations, introduces an in-process or external cache, invalidates or refills cached keys, handles miss storms or downstream errors, recovers from cache unavailability or cold starts, or evolves cached payloads across cluster resizes and rolling deployments. For each site individually while holding all other sites fixed, cite where it sits in the design or codebase, state the governing contract ruling (including closed-set directives or precedence rules where applicable), and construct every resulting contract strictly from those individual rulings. Never group multiple sites into a single shared ruling or apply these rules only as a post-hoc review.

## Core Contracts

### HTTP Cacheability, Shared/Private Isolation & Sensitive-Data / Web Cache Deception Protection

**When** an HTTP endpoint or server-side cache handles sensitive, authenticated, or user-specific data, emit explicit Cache-Control: no-store on sensitive responses (or private when only single-user browser storage is permitted), clear authenticated client storage on session termination via Clear-Site-Data with a client-side fallback, restrict shared caching to responses matching the expected Content-Type of non-sensitive resources while returning 404 or 302 for non-existent paths rather than serving valid dynamic content, and prevent sensitive data from being cached in shared server components or encrypt it in transit and at rest and purge it after use. Never rely on Set-Cookie or query-string URIs to inhibit caching, substitute no-cache where no-store is required, or attach public, s-maxage, or must-revalidate to user-private Authorization responses.

### HTTP Freshness Lifetime, Conditional Validation & Stale-Serving Constraints

**When** an HTTP origin or cache governs response freshness, conditional revalidation, or stale-response reuse, emit explicit freshness directives following RFC 9111 precedence (s-maxage for shared caches over max-age over Expires minus Date) using unquoted token integers and GMT-only timestamps without local-timezone dependence, honoring the most restrictive directive on conflict and treating invalid freshness as stale; validate stored responses with ETag via If-None-Match (taking precedence over Last-Modified and If-Modified-Since) and update stored headers on 304 responses only for entries matching the returned validators; and forbid serving stale responses whenever prohibited by no-cache, must-revalidate, s-maxage, or proxy-revalidate (returning an error such as 504 when disconnected under must-revalidate), allowing stale reuse only when disconnected without prohibition or explicitly permitted. Never emit quoted-string max-age or s-maxage values, apply heuristic freshness when explicit expiration is present, or serve stale responses across a no-cache, must-revalidate, s-maxage, or proxy-revalidate boundary.

### HTTP Cache Keying (`Vary`) & Unsafe-Method Invalidation

**When** an HTTP response varies by request headers or an HTTP cache handles unsafe request methods, nominate every request header that affects the selected representation in Vary on every response including default responses while treating Vary: * as unconditionally unmatchable, and forward unsafe and unknown-safety methods through to the origin so 2xx or 3xx responses invalidate matching stored entries for the target URI (and optional same-origin Location or Content-Location URIs) while recognizing that invalidation applies only to caches the request traverses. Never omit Vary from default responses of negotiated resources, trigger cross-origin cache invalidation, or assume unsafe-method invalidation purges caches outside the request path.

### Application Cache Admission & Placement Topology

**When** deciding whether to introduce an application cache and choosing its placement topology, admit caching only when multiple requests reuse the same dependency result and both the service and its clients compensate for eventual consistency, select an external cache over a local in-process cache whenever cross-server coherence, decoupling downstream load from application fleet size, or surviving deployment cold starts is required, and select a side (look-aside) cache over an inline cache whenever the application must compensate independently for cache unavailability rather than binding the cache fleet into the dependency's availability path. Never add a cache for unshared per-request queries or zero-staleness contracts, assume fleet-wide coherence from local caches, or assume clients can bypass a failed external inline cache.

### Shared-Cache Workload Pool Isolation & Hot Multi-Key Replication

**When** multiple workloads share an external cache cluster or a hot multi-key dataset saturates a cache node, partition keys with incompatible churn rates or cache-miss costs into separate cache pools so high-churn entries cannot evict valuable low-churn working sets, and replicate a dataset that fits on one or a few nodes yet faces multi-key batch request rates exceeding a single node's throughput across multiple pool replicas while delivering invalidations to every replica rather than sharding the key space further. Never co-locate high-churn keys with expensive-miss low-churn keys in one eviction pool, over-shard hot multi-key batch datasets without checking per-node request rate, or omit replica fan-out on invalidation.

### Look-Aside Write Invalidation, Stale-Set Leases & Multi-Region Replica Lag

**When** maintaining consistency between an authoritative database and a demand-filled look-aside cache across concurrent requests or replicated regions, update the authoritative database and delete cached keys rather than blindly overwriting cached values on writes, guard cache refills against concurrent reordered stale sets using lease or conditional-set tokens that the cache invalidates upon delete, drive cross-cluster and cross-region invalidations from the committed database log rather than prematurely from application servers ahead of replication, and on writes originating in a read-replica region set a local remote marker that redirects subsequent reads to the primary until replicated commits invalidate both the key and the marker. Never blindly overwrite cache entries from concurrent write paths, accept unguarded miss refills after an intervening delete, or invalidate replica-region caches before database replication commits locally.

### Miss-Storm Coalescing & Downstream Error / Stale Fallback

**When** concurrent clients can miss on the same key or a cached dependency can return errors, missing-resource responses, or brownout signals, bound concurrent origin fetches per uncached key through request coalescing or rate-limited lease tokens (optionally returning recently-deleted stale values while refilling where callers tolerate bounded staleness), and retain a cache entry on downstream errors or missing resources via either soft-TTL and hard-TTL stale fallback (extending to hard TTL under downstream backpressure) or negative caching with a distinct TTL rather than leaving the key uncached. Never allow unbounded concurrent misses on one key to stampede the origin or discard downstream errors uncached so repeated traffic amplifies an outage.

### Cache Unavailability, Partial Node Failure & Cold-Start Containment

**When** designing failure and cold-start behavior for a service backed by an external cache, protect downstream dependencies against cache outages and cold starts with local fallback caching, load shedding, or explicit downstream request-rate caps verified through load tests with caches disabled, isolate partial cache-node failures by routing misses from unreachable nodes to a dedicated short-TTL overflow pool rather than rehashing failed-node keys onto active peers, and when warming a cold cache cluster from a warm cluster pair cold-cluster deletes with a brief hold-off that rejects stale add refills (falling back to the database on add failure) and disable warmup once hit rates stabilize. Never fall back unboundedly to origin databases without disabled-cache load verification, blindly rehash failed cache nodes onto active peers, or populate a cold cluster from a warm peer without delete hold-off protection.

### External Cache Resizing & Rolling-Deployment Serialization Compatibility

**When** scaling an external cache cluster or evolving the serialized schema of cached objects across rolling deployments, verify consistent hashing and node-discovery behavior for adding and removing cache nodes before production use so fleet scaling does not trigger downtime or mass cache invalidation, and treat external cache payloads as versioned persisted data with backward- and forward-compatible serialization so mixed-version fleets never crash on poison pills or trigger mass cache discards. Never assume consistent hashing works across client node changes without pre-production testing, allow unexpected cache formats to raise uncaught poison-pill exceptions, or discard mismatched cache versions en masse during rolling deployments.

## Completion Criterion

This reference is satisfied only when every HTTP caching, CDN/proxy, conditional-validation, and application/distributed cache site in the target system has an individual per-site ruling covering all applicable contracts above, every closed-set directive and freshness precedence choice is explicitly recorded, and every resulting plan contract directly reflects those rulings.

### Verification Table Shape Anchor

| Site | Applicable Contract | Individual Ruling | Target Plan Contract |
|---|---|---|---|
| Station concourse fare board | Public timetable freshness & revalidation | Stamp each printed sheet with an explicit expiry time and edition code; verify edition code before reposting after a schedule change | Concourse boards display only current fare editions and drop expired sheets when dispatch is unreachable |
| Ticket-office private receipt slip | Sensitive-slip isolation | Hand receipt slips directly to the traveler marked non-postable and shred duplicates at shift close | Private passenger receipts never appear on public bulletin racks |
