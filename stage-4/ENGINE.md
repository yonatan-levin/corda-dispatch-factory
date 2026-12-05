# Dispatch stage 4 — engine and policy notes

`app/engine.py` (domain rules), `app/rules.py` (arithmetic and traffic) and `app/policy.py`
(dispatch policy) are pure and deterministic: no I/O, no clock, no randomness, no iteration over
sets (J10). The HTTP side (`DESIGN.md`) replays journalled calls through them, so the same calls
always give the same responses and state. Ids compare as strings, character by character (`c10`
< `c2`, R7). Stage 2's and stage 3's rules (J1-J10, K1-K7, G1-G6) carry over except where this file
says otherwise; the stage-4 rules follow the shared contract L1-L12.

**T**, the highest accepted `at` after a request: the request's `at`, except for a late stop
report (a `picked_up`, `second_picked_up` or `delivered` report whose `at` is below the highest
accepted `at`, J5), where it is the unchanged earlier maximum. A cancel, an `offline` report and
an `undo` are never late: an `at` below the highest accepted `at` is `stale_time` (L1, L3, L4).
Dispatches are made at T (`dispatched_at = T`).

**Eligible (K1, L7):** a courier may be dispatched to in a response only if it is not offline and
on shift at both the request's `at` r and T: `start <= r` and `T < end`
(`engine.eligible(courier_id, r, T)`). The policy and the rule-4 net both use it, and the engine
raises on a dispatch that breaks it, or that names an order that is not `placed` (invariant 1).

## Interface for the HTTP side (stage 4)

- `place_order(customer_id, restaurant_id, dropoff, price, at, scheduled_for=None,
  second_restaurant_id=None)`: 201, or 409 `stale_time` / `no_capacity`. The engine repeats the
  body checks as guards (422 before `stale_time`).
- `cancel_order(order_id, at)`: 200 `{"order", "dispatches", "routes"}`, or 409 `stale_time` /
  `too_late`. The server checks the owner (404) first; the engine's 404 is a guard.
- `report(courier_id, event, order_id, at)`, event `picked_up`, `second_picked_up`, `delivered`,
  `offline` (order_id None) or `undo`: 200 `{"courier", "dispatches", "routes"}` or 409. An
  `offline` with an order_id, or any other event without one, is a 422 guard.
- The order object: the stage-3 fields, then `cancelled_at`, `second_restaurant_id`,
  `second_ready_at`, `second_picked_up_at`, then `eta`. The courier record ends with `offline`.
  The summary is `at, accepted, delivered, cancelled, value, restaurant_total, courier_total,
  platform_total`. A ledger entry ends with `second_restaurant_id` and `second_restaurant`.
- `to_state()` writes version 4; `from_state()` takes 1-4.

## Traffic (J1, J2)

As in stage 3. `rate(t)` is the `seconds_per_block` of the last entry with `from <= t`; a leg that
leaves at t takes `rate(t) × blocks`. Pay counts blocks, whatever the rate.

## Orders

- **Statuses:** `placed`, `dispatched`, `picked_up`, `delivered`, `cancelled`. The status follows
  the fields: cancelled if `cancelled_at` is set; delivered if `delivered_at`; `picked_up` once
  every pickup is reported (both, for two restaurants); `dispatched` while it is held (or one
  pickup is reported); else `placed`.
- **Cancel (L1, L2):** only a `placed` order; `status = cancelled`, `cancelled_at = at`; it leaves
  its plan, then the usual dispatch step runs at T = at. A cancelled order is worth 0 at once, even
  after it had counted −floor(price/2); it is never dispatched and the net skips it; `eta` is null.
  `accepted` still counts it; `cancelled` in the summary counts it.
- **Two restaurants (L6):** `second_ready_at = placed_at + prep(second)`, or `scheduled_for`. With
  `ready = max(ready_at, second_ready_at)`, `promised_by = ready + rate(ready) × (blocks(R1, R2) +
  blocks(R2, D)) + 900`. Stops `pickup` (R1), `second_pickup` (R2), `dropoff`; a dispatch appends
  them in that order and a route may hold the two pickups in either order, the dropoff after both.
  `picked_up` needs `at >= ready_at`, `second_picked_up` needs `at >= second_ready_at`; each has
  the stage-2 refusals and the stage-3 late rules (K3's rule 2 uses the order's `dispatched_at`
  for both). The order is on board from its first pickup until its delivery and counts once
  toward the capacity. Money: `restaurants = floor(price × 70 / 100)`, `second_restaurant =
  floor(restaurants / 2)`, `restaurant = restaurants − second_restaurant`, `courier = min(600 +
  pay, price − restaurants)`, `platform` the rest (`rules.split_price2`). `restaurant_total` sums
  both restaurants' parts. An order from one restaurant has stage 2's split and a second part of 0.

## Couriers, routes and reports

- Capacity, routes, the on-its-way rule (I3), the `routes` array (I2), shifts (J3), the departure
  state, late stop reports (J5, K3, K7) and G1-G6 are stage 3's.
- **Status:** `to_pickup` when the first stop is either kind of pickup.
- **Offline (L3):** `stale_time` if `at < max_at`; `wrong_state` if already offline. The courier is
  offline for the day (`offline: true`); every held order with no pickup reported goes back to
  `placed` (courier_id and dispatched_at null, its stops leave the route, it leaves `order_ids`);
  orders with a pickup reported stay, and the courier finishes them. It leaves its location at T;
  its remaining stops may be reordered in this response. It is never dispatched to again, and
  the net skips it. The server does not check "idle or right after a stop" (the app's duty).
- **Undo (L4):** `stale_time` if `at < max_at`; `wrong_state` if the courier has no undo record
  (no stop report yet, or its last accepted report was `offline` or `undo`); `wrong_order` if
  `order_id` is not that report's order. The undo record is kept per courier for its last
  accepted stop report: the location and departure before it, the pay it added to each order on
  board, whether that pickup put the order on board, a delivered order's index in `order_ids` and
  its pay before the split, and the orders dispatched to the courier in that report's response or
  since. An undo puts it all back: the stop is the first stop of the route again; its timestamp
  is null and the status follows; a delivered order is held again at its old index, its ledger
  entry is removed (later entries move up) and `delivered_count` goes down; the pay is taken off;
  the location is restored; the orders dispatched since go back to `placed`. The courier is on its
  way to the stop from the undo's `at`, from the restored location, so a new route keeps that
  stop first. The record is part of the state (version 4).
- **Previous report (J5) and undo after an import:** a version-4 state stores each courier's
  `last_report_at`; an older state's is derived from its orders' report times. An older state has
  no undo record, so an undo of a report made before the import is `wrong_state` (L4, decided
  here: the record cannot be rebuilt from an older state).

## Dispatch history and reading the past (L5)

Each order keeps its dispatch intervals `[courier_id, dispatched_at, returned_at]` (returned_at
null while it is held). An `as_of` read shows the interval with `dispatched_at <= as_of <
returned_at`, else null courier and dispatched_at; every event field later than `as_of` is null
(an undone stop's timestamp is gone, so the stop "was never made"); the status follows those
fields. An order cancelled after `as_of` shows `cancelled_at` null and the status and value it had
then. `summary(as_of)` counts `cancelled` with `cancelled_at <= as_of`, values a cancelled order
at 0 only from its `cancelled_at`, and counts the ledger entries delivered by then.

## Delivery estimates (J6)

As in stage 3, and the replay waits at each pickup for that restaurant's ready time. Null unless
the order is `dispatched` or `picked_up`.

## Rule-4 net (I7, K1, L8)

After the policy, every `placed` order with `promised_by < T`, oldest promise first (then
order_id), goes to the idle courier (holding no order) that is eligible (not offline, on shift at
the request's `at` and T) with the lowest courier_id (R7), with the order's stops as its route,
and leaves the policy's plans. The net is not bound by the dispatch window (K7). This replaces
stage 3's "nearest courier".

## State and upgrades (J7, L9)

`to_state()` writes version 4: the stage-3 state plus each order's stage-4 fields, the dispatch
history, and each courier's `offline`, `last_report_at` and undo record. `from_state()` takes
versions 1-4. A version-1, 2 or 3 state converts with nothing cancelled, no second restaurant, no
courier offline, no undo record and a dispatch history of the current dispatch only; ledger
entries gain `second_restaurant_id: null` and `second_restaurant: 0`. A stage-3 state stores the
policy it ran under; a converted state whose stored policy is not in stage 4 (stage 3's default
`replan-scheduled`, L12) loads its plans under the stage-4 default, `reference` (its state is
the reference's plans plus a list the reference does not use). A version-4 state keeps its
stored policy name strictly. Stored responses and the export document are the server's.

## The starting policy, `reference` (L11)

The stage-3 reference (J9 with K1, K2, K7) with exactly the spec's changes. It is the zero mark of
the stage-4 score and the fallback, and the default (L12: stage 3's `replan-scheduled` is not in
stage 4's fallback).

- **Two restaurants:** the new order's two pickups go next to each other, at positions i and
  i + 1, in either order, with the dropoff at j > i + 1. Ties: lowest courier_id, then earliest
  pickup position, then earliest dropoff position, then the first restaurant's pickup first. The
  walk waits at each pickup for its own ready time; the order is on board (and counts toward the
  capacity once) from its first pickup; K2 and "leaves for a pickup after promised_by" apply to
  both pickups.
- **Cancelled:** the order leaves its plan.
- **Offline:** the plan keeps only the orders the courier still holds. Each order that left it is
  tried in the other couriers' plans as a newly placed order is (search and 3/4 test), earliest
  `promised_by` first (then order_id); a refused one stays unplanned and waits for the net. An
  offline courier's plan takes no new order and it is never dispatched to.
- **Undo:** the plan starts with the stop taken back and loses the orders that went back to
  `placed`; each is tried in every plan (the undoing courier's included), earliest `promised_by`
  first; a refused one stays unplanned.
- **Dispatch:** as in stage 3 (eligible couriers with room, plan order, the 1,800 s window,
  D1), an order taken at its first pickup stop in the plan; offline couriers are skipped.
- **The search is pruned, not changed (D4):** as in stage 3; for two restaurants the two pickup
  orders are walked side by side so the candidates are visited in tie order, and the bound from a
  courier's start state takes the lower of the two orders. A literal, unpruned reading in
  `tests/test_engine.py` gives identical logs on stage-4 days with two-restaurant orders,
  cancellations, couriers going offline, undos, shifts and rising, falling and no traffic.
