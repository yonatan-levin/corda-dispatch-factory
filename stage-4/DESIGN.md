# Dispatch stage 4 — service design notes

The service is split in two: a deterministic engine (`app/engine.py`, `app/policy.py`,
`app/rules.py`: orders, couriers with capacity, shifts and routes, traffic, the dispatch
policy, shared travel pay, late reports, delivery estimates, cancellations, couriers going
offline, undone reports, two-restaurant orders, the summary and reading the past) and the
HTTP service around it (`app/server.py`, `app/contract.py`, `app/store.py`,
`app/console.html`). This note covers the HTTP service; stages 4, 3 and 2 changed it in the
places listed first. The engine and the policy are described in [`ENGINE.md`](ENGINE.md).

## What stage 4 changed in the HTTP service

- `POST /orders/{order_id}/cancel` (customer only; ops and courier tokens are `403`). Checks,
  in order (L1): token (401), permission (403), the path id — unknown, or another customer's
  order — (404, before the body and the `Idempotency-Key`), the body: exactly `{"at"}` and the
  `Idempotency-Key` (422), the repeated key (§10), then `stale_time` and `too_late`, which the
  engine decides. The call is journalled as the op `cancel`.
- Reports accept `second_picked_up`, `offline` and `undo`. The body is checked by event: a
  stop event or `undo` needs an `order_id` string, an `offline` report must not carry the key
  at all (422). Everything after the repeated key (`stale_time`, `wrong_state`,
  `wrong_order`, `not_ready`, in the order L3/L4 fix) is the engine's.
- `POST /orders` accepts an optional `second_restaurant_id`: a string naming a known
  restaurant other than `restaurant_id`; anything else (unknown, equal, `null`, not a
  string) is `422`, checked with the rest of the body, so before the repeated key (L6). The
  `scheduled_for` bound still uses the first restaurant's `prep_seconds`.
- `GET /orders?status=cancelled`. The order objects carry `cancelled_at`,
  `second_restaurant_id`, `second_ready_at` and `second_picked_up_at`, the courier records
  `offline`, the summary `cancelled`, the ledger entries `second_restaurant_id` and
  `second_restaurant`; the engine produces them and the server passes them through.
- `POST /_test/import` also accepts the frozen stage-3 service's export (see State transfer);
  the export is in the stage-4 format, `dispatch-state-export/stage-4/v1`, with its own key.
- The console shows cancellations, couriers that went offline and second pickups (see
  Console).
- The default policy is `replan-scheduled` (S4-E1, kept by the stage-4 measure);
  `DISPATCH_POLICY=reference` selects the stage-4 starting policy, the fallback (L12).

## What stage 3 changed in the HTTP service

- Reset: an optional `traffic` table (a non-empty list of exactly `{"from",
  "seconds_per_block"}`, integers, the first `from` 0, `from` strictly rising,
  `seconds_per_block` 5..120) and an optional courier `shift` (exactly `{"start", "end"}`,
  integers, `0 <= start < end`). Anything else is `422` and changes nothing. The clean seed
  always carries `traffic` (`[{"from": 0, "seconds_per_block": 20}]` when absent) and every
  courier's `shift` (`null` when absent).
- `POST /orders` accepts an optional `scheduled_for`: an integer (bool, float and `null` are
  not) no lower than `at` plus the restaurant's `prep_seconds`. It is checked with the rest
  of the body (`422`), so before the repeated key and before `stale_time`; it travels to the
  engine and into the journal with the call.
- The order objects carry `scheduled_for` and `eta`, the courier records `shift`; the
  engine produces them and the server passes them through. `eta` is worked out by the
  engine at read time from the current routes, so reads are never cached; only the export
  is (see State transfer).
- Late reports: `stale_time` for a report follows the courier's previous report and the
  order's `dispatched_at` rather than the highest accepted `at`. The engine decides it, in
  the same place of the check order as before (after the repeated key).
- `POST /_test/import` accepts the exports of the stage-1, stage-2 and stage-3 services
  (see State transfer).
- The console shows each courier's shift (see Console).
- Stage 3's default dispatch policy was `replan-scheduled` (S3-E1, kept by the stage-3
  measure); stage 4 starts again from its own `reference` (L12).

Readings the team agreed for stage 3 (checks/stage-3/review/step1-interpretations.md):
- `"traffic": null`, an empty list or a bool is 422; so is a courier `shift` that is null,
  a bool or not an object (K5). Clients omit the keys they do not use.
- The `scheduled_for` bound is body validation (K4). The `prep_seconds` it uses come from
  the restaurants of the current seed, the same data the engine was built from.
- Reading the past uses event times (G1): `as_of` shows an order as its recorded times
  say, so a late report changes what an `as_of` in [the report's `at`, T) shows afterwards.
- A late `delivered` report sets the order's value from its `delivered_at`, even after it
  was counted as undelivered past `promised_by + 1800` (G2). A report that is not late and
  comes after that point still has its lateness above 1,800 s, so it counts
  `-floor(price/2)`, as before.
- The ledger split counts blocks, so traffic and late reports do not change it; the ledger
  lists deliveries in the order their reports were accepted (G3).
- Ticks and orders with an `at` lower than the highest accepted one stay `stale_time`
  (G4); only reports follow the late-report rule.

## What stage 2 changed in the HTTP service

- `GET /couriers` (ops only) returns the engine's `{"couriers": [...]}` in `courier_id`
  order. The courier record now carries `capacity`, `order_ids` and `route`.
- `routes` arrives next to `dispatches` in the bodies the engine produces for orders,
  reports and ticks; the server passes the bodies through unchanged.
- `as_of` on `GET /orders/{id}` and `GET /summary`. Checks, in order: token (401),
  permission (403), the path id — unknown, or another customer's order — (404), then
  `as_of` (422 unless a decimal integer from 0 to the highest accepted `at`; a repeated
  `as_of` is 422 too), then an order placed after `as_of` (404, also for its owner).
- The reset body accepts an optional courier `capacity` (an integer 1..4; bool and float
  are not integers). The clean seed always carries it, 1 when absent.
- The export is cached (see State transfer) and the import also accepts stage-1 exports.
- `GET /console` serves the operations page (see Console).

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

Stage-1 measurement, over HTTP (container limited to 2 CPUs, 3 GiB), a synthetic full day
of the stage-1 reference policy (300 restaurants, 200 couriers, 5000 orders, ~12k
requests, one at a time): p50 1.7 ms, max 23 ms per request; kill -9 restart to healthy
0.6 s; export 5 MB in ~50 ms; import ~0.2 s. Stage-2 figures: see the stage-2 evidence.

## State transfer

`GET /_test/export` returns `{"format", "mac", "payload"}`. The payload holds the reset
seed (restaurants, couriers with capacity and shift, customers, tokens, traffic), the
engine state (`Engine.to_state()`, version 4) and the idempotency records. `mac` is
HMAC-SHA256 under a constant key over the canonical JSON of the payload (sorted keys,
compact), so the document survives a client's JSON round trip. The stage-4 marker is
`dispatch-state-export/stage-4/v1` with its own key.

**Upgrade from stage 3 (stage 4).** `POST /_test/import` accepts the documents of all four
stages, each marker only under its own key: `dispatch-state-export/stage-1/v1`, `/stage-2/v1`,
`/stage-3/v1` (the frozen services' keys) and stage 4's own (L9). The engine converts the
engine state (`Engine.from_state` reads versions 1 to 4 and writes 4): nothing is cancelled,
no order has a second restaurant, no courier is offline and an order's dispatch history is
its current dispatch. A converted state whose stored policy name is not a stage-4 policy (the
frozen stage-3 service's default, `replan-scheduled`) continues under the stage-4 default with
its plans (the L9 amendment); a version-4 state keeps its policy name strictly. Stored
responses repeat byte-exact, without the stage-4 fields. `test_upgrade_from_a_stage3_export`
plays a day on the frozen `../stage-3` (with its own test model and its own default policy)
in a subprocess, imports its export, repeats every stored response, checks the day as stage 3
left it, plays the rest in stage 4 with cancellations, offline couriers, undone reports and
two-restaurant orders, then exports, re-imports and restarts.

**Upgrade from stage 2 (stage 3).** `POST /_test/import` accepts the documents of all three
stages, each marker only under its own key: `dispatch-state-export/stage-1/v1`,
`dispatch-state-export/stage-2/v1` (the frozen services' keys) and stage 3's own. The seed
of an earlier stage is brought to the stage-3 shape by the reset validation itself
(`validate_stored_seed`): 20 s per block all day, no shifts, capacity 1 where a stage-1
seed has none. The engine converts the engine state (`Engine.from_state` reads versions 1,
2 and 3 and writes 3; stage-2 plans and couriers on their way are carried). The
idempotency records are kept byte-exact with the comparison every stage computes the same
way (raw path, SHA-256 of the canonical body), so a stored stage-1 or stage-2 response
repeats exactly, without `eta`, `scheduled_for` or `shift`, and the same key with another
body or path is `409 idempotency_key_reuse`. `test_upgrade_from_a_stage2_export` plays a
day on the frozen `../stage-2` (with stage 2's own test model) in a subprocess, imports its
export, repeats every stored response, checks the day as stage 2 left it, plays the rest in
stage 3, then exports, re-imports and restarts.

**Export cache.** In stage 1 every export rebuilt the document under the global lock, so
10 exports in flight on a 5,000-order day queued behind each other (Reviwer measured up to
0.999 s). Now `App.version` rises on every change of the exported state — reset, import,
recovery, the reload after a failed mutation, and every mutation that passes the
repeated-key check (a stored refusal is a new idempotency record) — and the export bytes
are kept with the version they were built at. An export at an unchanged version returns
those bytes; only the first export after a change builds the document. Reads, repeats of
a stored response and requests refused before the repeated-key check (401, 403, 404, 405,
422, `idempotency_key_reuse`) change nothing and keep the cache.
`test_export_follows_every_change` checks after every kind of change that the export
equals a fresh build and that a separate service importing it shows the same day.

**Upgrade from stage 1.** `POST /_test/import` also accepts a document exported by the
frozen stage-1 service: its marker `dispatch-state-export/stage-1/v1` checked under the
stage-1 key (a document is only accepted under its own marker's key). The engine converts
the version-1 engine state (`Engine.from_state`): every courier gets capacity 1, a route
from its stage-1 status, and is on its way from where and when stage 1 sent it; stage-1
policy queues become planned orders, and no accepted undispatched order is dropped
(`ENGINE.md`). The idempotency records are kept byte-exact, so a
stage-1 response repeats exactly as it was, without `routes`; they keep stage-1's
comparison (the raw path and the SHA-256 of the canonical body, computed the same way in
both stages), so a stage-1 key with another body or path is `409 idempotency_key_reuse`. The new epoch's base holds
the converted state, so recovery never converts again, and the next export is in the
stage-2 format. `test_upgrade_from_a_stage1_export` produces a real stage-1 export by
running `../stage-1` in a subprocess, imports it, repeats every stage-1 response, plays
the rest of the day in stage 2, then exports, re-imports and restarts.

`POST /_test/import` checks the marker, the signature and the structure, rebuilds the
engine with `Engine.from_state`, and only then replaces the state (as a new epoch); any
failure is `422 validation_failed` and changes nothing.

## Console

`GET /console` returns one self-contained HTML page (`app/console.html`, read once at
start) without a token: inline CSS and JavaScript, a `Content-Security-Policy` of
`default-src 'none'` that allows only inline style and script and `connect-src 'self'`, so
it loads nothing from any other host. The page renders on the client: **Open** reads
`/summary`, `/couriers` and `/orders?limit=50[&status=…]` with the typed token as a bearer
token, together. A 401 or 403 on any of them shows `console-error` and removes every part
of the day; nothing of the day exists in the page before the first successful Open.
**Refresh** and the status filter read again with the token in the field and the chosen
filter; only the latest read may render. Summary values are printed as plain decimal
integers, a load as `held/capacity`, a route as `pickup o4 > dropoff o4`, a shift as
`3600-28800` (seconds of the day, with the clock times beside it; empty, shown as a dash,
for a courier on shift all day). The orders table also shows each order's delivery
estimate (`eta`, marked when it is past `promised_by`) and marks scheduled orders. Stage 4:
the status filter has a sixth option, `cancelled`; a second pickup reads `second_pickup o4`
in a route; `summary-cancelled` shows the summary's `cancelled` (a fifth summary card); a
courier that went offline carries an `offline` badge next to its status, a cancelled order
its cancellation time, and a two-restaurant order both restaurants. On screens
narrower than 640 px the tables become compact cards. `tests/test_console.py` drives the
page in Chromium (Playwright) against the API's own answers.
