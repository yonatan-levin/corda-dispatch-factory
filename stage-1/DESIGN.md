# Dispatch stage 1 — service design notes

The service is split in two: a deterministic engine (`app/engine.py`, `app/policy.py`:
order and courier rules, dispatch policy, money, summary) and the HTTP service around it
(`app/server.py`, `app/contract.py`, `app/store.py`). This note covers the HTTP service.

## Request pipeline

`App.handle(method, path_with_query, headers, body) -> (status, headers, body)` is the
whole pipeline; the socket server only moves bytes. `App(data_dir=None)` builds an
instance without persistence for in-process use (tests, measurement).

Each request is checked in the order of §4, and the first failure is the response:

1. token — `Authorization: Bearer <token>`; missing or unknown is `401 unauthenticated`;
2. permission — the caller kind may make this call (a courier only on its own id), else
   `403 forbidden`;
3. path ids — unknown order or courier is `404 not_found`; another customer's order is
   `404` to a customer;
4. body — `Idempotency-Key` (1..200 characters) on the three POSTs, strict JSON (UTF-8,
   no NaN, no duplicate keys), exact field sets at every level, integer types (bool and
   float are not integers), ranges, a known `restaurant_id`; query parameters of the list
   endpoints; all `422 validation_failed`;
5. repeated key — see Idempotency;
6. `stale_time` and 7. the state — decided by the engine; a refusal changes nothing.

Unknown paths are `404 not_found`; a known path with a method it does not support is
`405 method_not_allowed` after the token check.

## Concurrency

One lock serialises every request that reads or changes state: idempotency lookup →
engine call → journal append + fdatasync → store the response → reply. Up to 50
requests in flight queue on the lock; each holds it for a few milliseconds.
`ThreadingHTTPServer` speaks HTTP/1.1 with keep-alive, `TCP_NODELAY`, and a listen
backlog of 512 so bursts of new connections are not dropped.

## Idempotency

Keys are scoped to the caller (`customer:<id>`, `courier:<id>`, `ops`). Every response
produced after the repeated-key check is stored — successes and refusals alike
(`stale_time`, `wrong_order`, `wrong_state`, `not_ready`, `no_capacity`) — with the path
and the SHA-256 of the canonical JSON of the body (parsed JSON, sorted keys). The same key
with the same path and body returns the stored status and the stored body bytes; a
different body or path is `409 idempotency_key_reuse` (not stored). The table is
journalled, exported, imported and cleared by a reset.

## Durability (kill -9)

`/data/CURRENT` names the live epoch directory. A reset or an import writes a new epoch
(`base.json` = seed, engine state for imports, idempotency records) and then replaces
`CURRENT` atomically, so a crash leaves either the old or the new state, never a mix.

Within an epoch, every completed mutating request (its validated call, its response and
its idempotency record) is appended as one JSON line to `journal.log` and fdatasync'ed
before the response is sent. Every 250 successful mutations the engine state is
serialised under the lock and written to `snap.json` in the background (temp file +
rename). Recovery: base → latest snapshot → replay of the journal entries after it through
the engine (successful ones only; refusals change nothing). Replay relies on the engine
being deterministic; each replayed response is compared with the journalled one and a
mismatch is logged. A torn last line (process killed mid-write, never acknowledged) is
truncated. The server listens immediately and answers `503` until recovery is done.

Measured over HTTP (container limited to 2 CPUs, 3 GiB) with a synthetic full day of the
reference policy (300 restaurants, 200 couriers, 5000 orders, ~12k requests, one request
at a time): p50 1.7 ms, max 23 ms per request; kill -9 restart to healthy 0.6 s; export
5 MB in ~50 ms; import ~0.2 s.

## State transfer

`GET /_test/export` returns `{"format", "mac", "payload"}`. The payload holds the reset
seed (restaurants, couriers, customers, tokens), the engine state (`Engine.to_state()`:
orders, couriers, ledger, highest accepted `at`, policy queues) and the idempotency
records. `mac` is HMAC-SHA256 under a constant service key over the canonical JSON of the
payload (sorted keys, compact), so the document survives a client's JSON round trip.
`POST /_test/import` checks the marker, the signature and the structure, rebuilds the
engine with `Engine.from_state`, and only then replaces the state (as a new epoch); any
failure is `422 validation_failed` and changes nothing.
