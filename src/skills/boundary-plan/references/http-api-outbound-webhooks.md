# HTTP API Contracts, Outbound Resilience, SSRF & Webhooks Reference

> **Reference Notice**: This document is a domain reference, not a blind checklist. Before applying any contract or rule below, inspect the target system's API topology, caller expectations, network boundaries, and actual user jobs to judge whether the mechanism fits the system under design or modification.

## 1. Closed Contracts

### 1.1. HTTP `Idempotency-Key` Protocol Contract

*(Grounded in IETF `draft-ietf-httpapi-idempotency-key-header-09` §2 and AWS Builders' Library.)*

| Scenario | Mandatory Server Response & Behavior |
| :--- | :--- |
| **First-time request (unseen key)** | Persist `(caller_scope, idempotency_key, payload_fingerprint)` atomically with initial local state in ACID storage, execute operation, persist final outcome, return response. |
| **Completed duplicate retry (matching key & fingerprint)** | Return the saved or semantically equivalent response without re-executing side effects. |
| **Missing required `Idempotency-Key`** | Reject with `400 Bad Request` (`application/problem+json`). |
| **Key reused with a different payload fingerprint** | Reject with `422 Unprocessable Content` (`application/problem+json`); never return the original request's result. |
| **Concurrent retry while original is still in-flight** | Reject with `409 Conflict` (`application/problem+json`) so the caller backs off and retries without changing the request. |

### 1.2. RFC 9457 Problem Details Error Contract

*(Grounded in RFC 9457 §3.)*

| Element | Contract |
| :--- | :--- |
| **Media type** | `application/problem+json` |
| **`type`** | URI identifying the problem type (primary machine identifier; defaults to `"about:blank"`; absolute URI recommended). |
| **`status`** | Advisory JSON number; **must** equal the actual HTTP status code of the response. |
| **`title`** | Short human-readable summary stable across occurrences of the same `type` (except localization). |
| **`detail`** | Occurrence-specific explanation to help the caller correct the problem; consumers must not parse it programmatically. |
| **`instance`** | URI identifying this specific problem occurrence (absolute or full-path URI recommended). |
| **Extension members** | Structured domain fields for machine consumers; clients **must** ignore unrecognized extension members. |

### 1.3. Standard Webhooks Wire, Signature & Delivery Status Contract

*(Grounded in Standard Webhooks v1.0.0.)*

| Component | Contract |
| :--- | :--- |
| **Headers** | `webhook-id` (stable per event across all retries), `webhook-timestamp` (integer Unix seconds of this delivery attempt, updated on each retry), `webhook-signature` (space-delimited list supporting zero-downtime key rotation). |
| **Symmetric signature (`v1`)** | `v1,<base64(HMAC-SHA256(secret, "msg_id.timestamp.payload"))>`; random 24–64 byte secret (`whsec_`), unique per endpoint. |
| **Asymmetric signature (`v2a`)** | `v2a,<base64(ed25519(priv, SHA-256("endpoint_id.msg_id.timestamp.payload")))>`; `whsk_`/`whpk_` key pair shareable per environment because producer-assigned `endpoint_id` (shared out-of-band, omitted from wire) binds destination. |
| **Delivery response status** | `2xx` = success; `3xx` = failure (do not follow redirects); `410 Gone` = permanently disable endpoint; `429` / `502` / `504` = failure + throttle; honor `Retry-After` when present; all other non-`2xx`, timeouts, and resets = failure. |

---

## 2. Generative Rules for Inbound APIs, Idempotency, Outbound Resilience, SSRF & Webhooks

### Pre-Contract Site Derivation

Before emitting `Literal Contracts`, HTTP route specifications, error payloads, idempotency stores, outbound HTTP clients, load-shedding queues, or webhook handlers for a milestone governed by this reference, identify every concrete inbound endpoint, non-idempotent mutation, outbound remote call, internal queue/admission boundary, user-influenced destination fetch, and webhook producer/consumer site in scope (`file:line` or target milestone), emit an individual ruling for each site while holding the other sites fixed under the rules below (grouping multiple sites into a shared ruling is invalid), and construct the milestone's contracts strictly from those individual rulings.

### Rules

- **When** exposing inbound HTTP API endpoints, enforce HTTP method semantics by prohibiting requested state mutations on safe methods (`GET`, `HEAD`, `OPTIONS`, `TRACE`) and rejecting unsupported methods; declare an accurate `Content-Type` (with charset where applicable) on every response body, restrict automatic HTTP-to-HTTPS redirects to browser-facing endpoints, and consume proxy-injected headers only when the trusted intermediary boundary prevents end-user override; and report API errors using Section 1.2 RFC 9457 `application/problem+json` matching the HTTP status code with structured extension members rather than prose clients must parse.
- **When** a mutating API operation is not naturally idempotent (or coordinates local state with external calls), accept a caller-supplied unique `Idempotency-Key` scoped to the caller, persist the key and request payload fingerprint atomically in ACID storage alongside initial local mutations, enforce Section 1.1 status codes and semantically equivalent retry responses, and publish a bounded key-retention window; and when the operation invokes foreign external systems, commit each local ACID atomic phase and its persisted recovery point before initiating the foreign call so retries resume cleanly from the last committed checkpoint while offloading deferrable foreign side effects to background queues. Never deduplicate distinct creation requests solely by hashing request parameters, store idempotency locks only in volatile caches without ACID durability, or invoke a foreign mutation before committing the idempotency record.
- **When** a service makes an outbound network or cross-process remote call, configure explicit connection and end-to-end request timeouts covering DNS resolution and TLS handshakes (calibrated from downstream latency distribution and network headroom) and propagate remaining caller deadlines across downstream hops; restrict automated retries strictly to transient failures on idempotent operations (or calls carrying an idempotency key), execute retries at a single designated layer in a multi-hop stack, apply capped exponential backoff with random jitter (using deterministic per-host jitter for periodic scheduled traffic), and bound retries by both a maximum attempt limit and a local token-bucket retry budget that stops retrying when the dependency is unhealthy. Never automatically retry a non-idempotent request without an idempotency contract, stack independent retry loops across multiple service layers, or retry without jitter and a retry budget.
- **When** designing an API service boundary that processes concurrent requests or queues work ahead of worker pools, enforce bounded per-request work (paginating list responses and avoiding unbounded synchronous multi-page dependency loops), shed excess load cheaply and early to keep accepted latency within client timeouts, prioritize health-check probes and completion or continuation calls ahead of new-work intake, and record shed-request latency separately from successful-request latency; and bound every internal and proxy queue by both capacity and maximum wait time, discarding queued requests that exceed their wait limit or propagated caller deadline (favoring fast-fail spillover over unbounded surge queues).
- **When** server-side code initiates an outbound request to a destination influenced by untrusted or tenant-supplied input, if the permitted targets are a known set of trusted services, validate only an exact lowercase ASCII hostname or IP against an explicit allowlist and construct the outbound request from the matched entry with application-fixed scheme, port, and path; otherwise (when arbitrary external destinations must be reached), restrict schemes to `https`/`http`, reject URLs with parser ambiguity, disable automatic HTTP redirects, resolve `A` and `AAAA` records, canonicalize IPv4-mapped IPv6 (`::ffff:0:0/96`) and NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`) addresses before rejecting all loopback, RFC 1918 private, link-local and cloud-metadata (`169.254.0.0/16`, `fe80::/10`, `fd00:ec2::254`), unique-local (`fc00::/7`), and multicast (`224.0.0.0/4`, `ff00::/8`) ranges, pin the client connection directly to the validated IP while preserving `Host`, TLS SNI, and certificate verification (including across retries), and route egress through an isolated filtering proxy or subnet. Never validate a URL via a separate pre-request DNS lookup without pinning the connected IP, follow unvalidated HTTP redirects, or compare raw IP strings without canonicalizing IPv4-mapped and NAT64 forms.
- **When** a service produces and delivers outbound webhooks to external endpoints, keep payloads compact (`< 20 KB`, preferring thin identifier payloads where access requires auditing or heavy lookups) under stable schemas per dotted event type, sign the exact transmitted body bytes using Section 1.3 headers (keeping `webhook-id` constant across retries while updating `webhook-timestamp` per attempt) with either a unique symmetric secret per endpoint or a per-environment asymmetric key binding a unique producer-assigned `endpoint_id`, and emit space-delimited dual signatures during secret rotation; and deliver over HTTPS with 15–30 second timeouts and SSRF enforcement, applying Section 1.3 status handling (refusing `3xx` redirects, honoring `Retry-After`, and permanently disabling endpoints on `410 Gone`), retrying failures with exponential backoff and random jitter, disabling consistently failing endpoints with out-of-band consumer notification, and exposing failure inspection and manual replay.
- **When** a service receives inbound webhooks from external producers, verify the signature against the exact unparsed raw request body bytes (supporting space-delimited rotated signatures) using constant-time comparison for symmetric secrets or a pre-configured trusted public-key list paired with the out-of-band assigned `endpoint_id` for asymmetric signatures; reject messages whose signed timestamp falls outside the replay tolerance window, and deduplicate processing using the stable webhook event ID as a durable idempotency key before executing side effects. Never verify signatures over re-serialized parsed JSON or trust a signing public key or `endpoint_id` supplied inside the incoming request.

---

## 3. Completion Criterion & Verification Anchor

A design, implementation plan, or codebase modification governed by this reference is complete only when every concrete site identified by `Pre-Contract Site Derivation` has an individual ruling reflected in the plan's contracts, and is accompanied by a 4-column verification table proving every applicable rule holds on the target system:
1. **Inbound HTTP Semantics & Error Contract**: Safe HTTP methods perform no requested mutations, unsupported methods are rejected, every response body carries an accurate `Content-Type`, non-browser APIs do not silently redirect HTTP→HTTPS, proxy-injected headers cannot be spoofed by callers, and errors conform to Section 1.2 RFC 9457 `application/problem+json`.
2. **Durable Idempotency & Atomic Phases**: Non-idempotent mutations persist caller-scoped `Idempotency-Key` and payload fingerprint in ACID storage with Section 1.1 responses (`400`/`409`/`422`/equivalent replay) and a bounded retention window, committing local atomic phases and recovery points before invoking foreign external calls.
3. **Outbound Timeouts, Retries & Budgets**: Remote calls enforce connection and end-to-end timeouts (covering DNS/TLS) and propagate deadlines; retries run at a single stack layer only on transient failures of idempotent/idempotency-keyed operations with capped exponential backoff, jitter, max attempts, and a local token-bucket retry budget.
4. **Load Shedding & Queue Bounds**: Per-request work is bounded, overload sheds low-priority intake cheaply while preserving health checks and completion calls (and keeping shed latency separate in metrics), and internal/proxy queues enforce both depth and maximum wait/deadline limits.
5. **SSRF & DNS Rebinding Protection**: Known trusted targets use exact lowercase allowlists with fixed URL reconstruction; arbitrary external targets enforce `https`/`http`, parser agreement, disabled redirects, `A`/`AAAA` resolution with IPv4-mapped/NAT64 canonicalization blocking non-public/IMDS/multicast ranges, connection-time IP pinning preserving `Host`/SNI/TLS, and isolated egress.
6. **Outbound & Inbound Webhooks**: Producers emit compact signed payloads with per-endpoint symmetric or env-wide asymmetric (`endpoint_id`) keys, rotation-safe dual signatures, HTTPS + 15–30s timeout + SSRF guard, Section 1.3 status handling (no `3xx`, disable on `410`/sustained failure + notify + replay); consumers verify unparsed raw bytes against trusted keys/out-of-band `endpoint_id`, enforce timestamp replay tolerance, and deduplicate durably on `webhook-id`.

**Verification Table Shape Anchor** (illustrated in a domain-free parcel courier receipt check):

| Verification Item | Governing Rule | Observable State in Target System | Verdict |
| :--- | :--- | :--- | :--- |
| Duplicate courier parcel waybill scan | Single-delivery waybill rule | Warehouse scanner logs the waybill ID in the delivery ledger on first scan and returns the existing receipt without releasing a second parcel on rescan | Passed |
