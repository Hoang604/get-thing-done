# Authentication, Session Lifecycle, Browser CSRF & OAuth 2.0 / OIDC Reference

> **Reference Notice**: This document is a domain reference, not a blind checklist. Before applying any contract or rule below, inspect the target system's authentication architecture, client types (browser/BFF, SPA, native, service-to-service), assurance level, and actual user jobs to judge whether the mechanism fits the system under design or modification.

## 1. Closed Contracts

### 1.1. Browser Cookie Prefix & Attribute Contract

*(Grounded in RFC 6265bis draft-22 §4.1.2–4.1.3 and OWASP ASVS 5.0 V3.3.)*

| Cookie Requirement | Mandatory Attribute / Constraint | Applicability |
| :--- | :--- | :--- |
| **Host-scoped cookie (default)** | Name prefixed with `__Host-`, `Secure`, `Path=/`, and **no** `Domain` attribute | Every cookie not explicitly designed to be shared across hosts (`ASVS 3.3.3`) |
| **Subdomain-shared cookie** | Name prefixed with `__Secure-` and `Secure` attribute set | Only when cross-host sharing prevents `__Host-` (`ASVS 3.3.1`) |
| **Non-script-accessible secret** | `HttpOnly` set, and value transferred to the client exclusively via `Set-Cookie` | Session tokens and every cookie value not meant for client-side scripts (`ASVS 3.3.4`) |
| **Cross-site delivery scope** | `SameSite=Strict` (same-site only), `SameSite=Lax` (same-site + top-level cross-site navigation), or `SameSite=None` (cross-site; requires `Secure`) | Set explicitly per cookie purpose (`ASVS 3.3.2`, `RFC 6265bis §4.1.2.7`) |
| **Size ceiling** | Combined cookie name and value `<= 4096` bytes | Every cookie written by the application (`ASVS 3.3.5`) |

### 1.2. OAuth 2.0 / OIDC Grant Eligibility & Token-Consumer Contract

*(Grounded in RFC 9700 §2.1.2, §2.4 and OWASP ASVS 5.0 V10.)*

| Protocol Element | Contract |
| :--- | :--- |
| **Authorization Code (`response_type=code`) + PKCE (`S256`)** | Standard interactive grant for both public and confidential clients (`RFC 9700 §2.1.1`, `ASVS 10.4.6`). |
| **Implicit (`token`) & Resource Owner Password Credentials (`password`)** | **Prohibited** (`RFC 9700 §2.1.2, §2.4`, `ASVS 10.4.4, 10.6.1`). |
| **Access Token** | Consumed **exclusively** by the Resource Server (API) for delegated authorization (`ASVS V10`, `9.2.2`). |
| **Refresh Token** | Consumed **exclusively** by the Authorization Server that issued it (`ASVS V10`). |
| **OIDC ID Token** | Consumed **exclusively** by the Relying Party (Client) that initiated authentication; never accepted as a Resource Server access token (`ASVS V10`, `9.2.2`). |

---

## 2. Generative Rules for Passwords, Sessions, CSRF, Tokens & OAuth / OIDC

### Pre-Contract Site Derivation

Before emitting `Literal Contracts`, authentication/recovery routes, cookie or session schemas, token verifiers, or OAuth/OIDC handlers for a milestone governed by this reference, identify every concrete authentication endpoint, session/cookie contract, browser mutation route, self-contained token verifier, and OAuth/OIDC redirect or token endpoint in scope (`file:line` or target milestone), emit an individual ruling for each site while holding the other sites fixed under the rules below (grouping multiple sites into a shared ruling is invalid), and construct the milestone's contracts strictly from those individual rulings.

### Rules

- **When** a system authenticates users with passwords or exposes account recovery flows, enforce minimum length (`>= 15` characters for single-factor, `>= 8` when MFA is mandatory) with maximum length `>= 64` characters across arbitrary printable ASCII and Unicode (NFC-normalized), verify the entire password without truncation or case transformation, permit paste and password managers, and reject full passwords matching breached, common, or context-specific blocklists; store passwords using a salted slow password-hashing scheme with at least a 32-bit unique random salt and persisted algorithm and cost-factor metadata; and preserve any enabled multi-factor authentication during password reset and keep failure messages, HTTP status codes, and response timing indistinguishable across login, registration, and recovery. Never impose character-class composition rules, periodic forced password rotation, password hints, or knowledge-based security questions.
- **When** a system issues or validates user sessions (whether via stateful reference tokens or self-contained tokens), generate reference session tokens from a CSPRNG with at least 128 bits of entropy, and rotate to a new session token while invalidating the prior token on every authentication and reauthentication; enforce both an inactivity timeout and an absolute maximum session lifetime, and require full reauthentication before modifying authentication or account-recovery attributes; and enforce immediate server-side session invalidation upon logout, expiration, and account disablement or deletion (plus an option to terminate all other active sessions after any authentication-factor change) by deleting backend session state for reference tokens or checking a server-side revocation mechanism (terminated-token list, per-user invalidation timestamp, or per-user signing-key rotation) for self-contained tokens. Never treat client-side token deletion as session termination or reuse a pre-authentication session identifier after login.
- **When** browser clients invoke state-changing or sensitive HTTP endpoints (including authentication forms and authenticated mutations), expose those operations exclusively on non-safe HTTP methods (`POST`, `PUT`, `PATCH`, or `DELETE`) rather than safe methods (`GET`, `HEAD`, or `OPTIONS`), combine Section 1.1 cookie attributes with an explicit server-side origin defense—validating anti-forgery tokens, requiring a non-CORS-safelisted request header or preflight-triggering `Content-Type` verified with `Origin`, or strictly validating `Sec-Fetch-*` headers—and emit `Access-Control-Allow-Origin` solely as a fixed origin or an `Origin` matched against an explicit allowlist of trusted origins (never `*` on responses containing sensitive data). Never rely on `SameSite` cookies alone for CSRF protection or reflect an unvalidated `Origin` header in CORS responses.
- **When** a service accepts a self-contained token or federated authentication assertion, verify its cryptographic signature or MAC before reading any claim, constraining verification to an explicit algorithm allowlist that excludes `none` and prevents symmetric/asymmetric key confusion, using key material solely from pre-configured trusted issuer sources (validating any `jku`, `x5u`, or `jwk` header against a trusted allowlist); validate temporal bounds (`nbf` and `exp`), intended audience (`aud` matching this service's allowlist or the client's `client_id` for ID Tokens), and exact token type and purpose (including requiring `logout+jwt`, `event`, and no `nonce` on OIDC back-channel logout); and identify federated users solely by an immutable issuer-namespaced pair (`iss` + `sub`) while validating authentication strength and recency claims (`acr`, `amr`, `auth_time`) whenever an operation requires step-up assurance (assuming minimum assurance if omitted). Never accept an OIDC ID Token as a Resource Server access token or map federated accounts by mutable email or un-namespaced `sub` across multiple IdPs.
- **When** a system implements an OAuth 2.0 or OIDC authorization-code redirect flow, validate redirect URIs by exact string comparison against pre-registered HTTPS URIs (permitting dynamic port numbers solely on native loopback redirects) and eliminate open redirectors on both client and authorization server; require PKCE with method `S256` (rejecting `plain`), bind unguessable transaction-specific `code_verifier`, `state`, and OIDC `nonce` secrets to the initiating user-agent session, enforce single-use short-lived authorization codes (revoking issued tokens on code replay), and reject PKCE downgrade requests carrying `code_verifier` without a matching authorization-request `code_challenge`; and defend multi-issuer clients against mix-up attacks by validating `iss` in authorization and token responses (or isolating per-issuer redirect URIs) alongside exact matching of authorization server metadata `issuer`, keep access and refresh tokens confined to a server-side Backend-For-Frontend whenever one exists rather than exposing them to browser scripts, and disable CORS on the authorization endpoint.
- **When** a system issues or consumes OAuth refresh tokens or protects high-assurance resource endpoints against stolen-token replay, protect public-client refresh tokens with sender-constraining (`DPoP` or `mTLS`) or single-use rotation that invalidates each refresh token on use and revokes the entire authorization's refresh-token family upon replay of any already-used token, and enforce an absolute expiration ceiling on every refresh token even when sliding expiration is used; authenticate confidential clients on every backchannel endpoint (token, PAR, and revocation—preferring asymmetric `mTLS` or `private_key_jwt`), and bind access tokens via `DPoP` or `mTLS` wherever stolen bearer-token replay must be prevented. Never issue reusable unconstrained refresh tokens to public clients or allow sliding expiration without an absolute lifetime cap.

---

## 3. Completion Criterion & Verification Anchor

A design, implementation plan, or codebase modification governed by this reference is complete only when every concrete site identified by `Pre-Contract Site Derivation` has an individual ruling reflected in the plan's contracts, and is accompanied by a 4-column verification table proving every applicable rule holds on the target system:
1. **Cookie & Browser CSRF Separation**: Every sensitive cookie obeys Section 1.1 (`__Host-`/`__Secure-`, `Secure`, `HttpOnly`, `SameSite`, `<= 4096` bytes), state-changing routes exclude safe HTTP methods, server-side origin validation backs `SameSite`, and CORS uses fixed or allowlist-validated origins.
2. **Password & Recovery Integrity**: Password entry enforces length (`>= 15` single-factor / `>= 8` MFA, `>= 64` max), full-input verification, paste support, and breached/common/context blocklists without composition rules or periodic rotation; storage uses salted slow hashing (`>= 32-bit` salt + algorithm/cost metadata); recovery preserves MFA and anti-enumeration parity without hints or secret questions.
3. **Session Lifecycle & Authoritative Termination**: Reference tokens have `>= 128` bits CSPRNG entropy, rotate with old-token invalidation on auth/reauth, enforce both idle and absolute timeouts, require full reauthentication for auth/recovery edits, and terminate authoritatively on the server across logout, expiration, account disablement/deletion, and factor changes.
4. **Self-Contained Token & Federated Identity Validation**: Verifiers validate signature/MAC under a pinned algorithm allowlist (no `none`, no key confusion) and pre-configured trusted keys, check `nbf`/`exp`/`aud` and exact token type, and key federated accounts on immutable `(iss, sub)` with step-up claim checks (`acr`/`amr`/`auth_time`) when required.
5. **OAuth / OIDC Redirect & Token Replay Controls**: Only Section 1.2 permitted grants are enabled, `redirect_uri` uses exact HTTPS matching with zero open redirectors, PKCE `S256` and session-bound `code_verifier`/`state`/`nonce` are enforced with single-use codes and downgrade protection, multi-issuer clients defend against mix-up via `iss`, BFFs hold tokens off browser scripts, authorization endpoints disable CORS, and public-client refresh tokens enforce sender-constraining or single-use rotation with family-wide replay revocation and absolute expiration.

**Verification Table Shape Anchor** (illustrated in a domain-free building keycard check):

| Verification Item | Governing Rule | Observable State in Target System | Verdict |
| :--- | :--- | :--- | :--- |
| Revoked visitor badge at lobby turnstile | Immediate badge deactivation rule | Turnstile controller queries the central revocation ledger and denies entry within one second of checkout | Passed |
