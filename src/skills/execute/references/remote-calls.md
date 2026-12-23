# Remote Calls

Goal: each operation makes a constant number of remote calls, each bounded in time and in response size, and every retry is safe to repeat.

- **Batch forms replace per-item calls.** **When** the remote service offers a batch, bulk, or multi-get form, per-item calls collapse into it; otherwise apply `references/async-concurrency.md` to overlap them within a bound.
- **Connections are reused.** One client or connection pool per remote target lives for the process lifetime; creating a client per call or per item pays connection and TLS setup on every call.
- **Every call has a deadline.** Connect and total timeouts are set on every call and fit inside the caller's own remaining deadline.
- **Retries repeat only safe calls.** Retry only failures whose cause can clear without the request changing, with bounded attempts, exponential backoff with jitter, and any server-supplied retry delay honoured; a non-idempotent write is retried only when it carries an idempotency key the remote honours.
- **Responses are bounded.** Paginated responses are followed only as far as the consumer reads, with a page cap; bodies whose size the remote controls are streamed or rejected above a size limit.
