# Dispatch stage 3 — engine and policy notes

`app/engine.py` (domain rules), `app/rules.py` (arithmetic and traffic) and `app/policy.py`
(dispatch policy) are pure and deterministic: no I/O, no clock, no randomness, no iteration over
sets (J10). The HTTP side (`DESIGN.md`) replays journalled calls through them, so the same calls
always give the same responses and state. Ids compare as strings, character by character (`c10`
< `c2`, R7). Stage 2's rules carry over except where this file says otherwise.

**T**, the highest accepted `at` after a request: the request's `at`, except for a late report
(a report whose `at` is below the highest accepted `at`, J5), where it is the unchanged earlier
maximum. Dispatches are made at T (`dispatched_at = T`). A courier is on shift for a dispatch at
the request's own `at` (for a late report, the report's `at`, J3).

## Traffic (J1, J2)

`rules.Traffic` holds the reset body's table (default `[{"from": 0, "seconds_per_block": 20}]`).
`rate(t)` is the `seconds_per_block` of the last entry with `from <= t`; a leg that leaves at t
takes `rate(t) × blocks`, the whole leg at that one rate. `promised_by = ready_at +
rate(ready_at) × blocks(restaurant, dropoff) + 900`. Pay still counts blocks: `floor(10 × blocks /
n)` per order on board, whatever the rate. The engine checks the table again (`ValueError`); the
422 is the server's.

## Couriers, routes and reports

- Capacity, routes, the on-its-way rule (I3), the `routes` array (I2) and the report refusals
  (G6) are stage 2's.
- **Shifts (J3):** `shift` is `{"start", "end"}` or null; on shift at t iff `start <= t < end`;
  no shift means on shift all day. The courier record ends with `shift`. A dispatch names only a
  courier on shift at the request's `at` (the engine raises otherwise). A courier whose shift has
  ended keeps its orders and its route, and reports as before.
- **The departure state:** `departed_at` is the T of the response that set the courier out for its
  current first stop, from its `location`. A location changes only on a report and every report
  resets the departure, so the departure location is always the courier's location; after a late
  report the courier leaves its stop at T.
- **Late reports (J5):** `stale_time` iff `at` is below the `at` of this courier's previous accepted
  report, or, for `picked_up`, below the named order's `dispatched_at` (checked where §4 puts
  `stale_time`, before `wrong_order`). Every other mutation keeps `at < max_at`. A late report
  takes effect at its own `at` (`picked_up_at`/`delivered_at`, the location), `not_ready` still
  applies, the ledger appends in acceptance order, `max_at` does not fall, and the leg pay is
  stage 2's. The courier's previous report is derived from its orders' `picked_up_at` and
  `delivered_at` on load, so older states need no new field.

## Scheduled orders (J4)

`place_order(..., scheduled_for=None)`: an int `>= at + prep_seconds` (the server's 422, before
`stale_time`; the engine repeats the check as a guard). `ready_at = scheduled_for`; the promise
follows J1. The order object gains `scheduled_for` (int or null) and `eta`.

## Delivery estimates (J6)

`eta` is worked out at read time: each courier's route is replayed from its departure state;
arrive = depart + `rate(depart) × blocks`; made = max(arrive, `max_at`, and `ready_at` at a
pickup); it leaves at once. `eta` is the dropoff's made time; null unless the order is
`dispatched` or `picked_up`, and null in `as_of` reads. Every current order object carries it
(`get_order`, `list_orders`, the POST /orders response); `to_state()` leaves it out.

## Shared travel pay (I1), reading the past (I4, R2)

As in stage 2. `summary(as_of)` counts the ledger entries delivered by `as_of`, whatever their
place in the ledger (late reports put it out of `delivered_at` order). A late delivery's value
follows from its `delivered_at`, even if the order had been counted at minus half its price.

## Rule-4 net (I7, J3)

After the policy, every accepted order undispatched with `promised_by < T`, oldest promise first,
goes to the nearest courier holding no order that is on shift at the request's `at` (blocks, ties
by courier_id), with the route `[pickup, dropoff]`, and leaves the policy's plans.

## State and upgrades (J7)

`to_state()` writes version 3. `from_state()` takes versions 1, 2 and 3. A stage-2 state (version
2) keeps its plans and its on-its-way state; a stage-1 state goes through the stage-2 conversion
(I5, R4) first. For both, no order is scheduled, no courier has a shift and a block takes 20 s all
day (any `traffic` or `shift` in the stored seed is dropped). Stored responses and the export
document are the server's.

## The starting policy, `reference` (J9)

The stage-2 reference (I8 with D1, R4, R6) with the spec's three changes. It is the zero mark of
the stage-3 score and the fallback (`DISPATCH_POLICY=reference`, the default). Nothing is carried
from stage 2's experiments (J10).

- **Travel:** every leg of a plan walk takes `rate(depart) × blocks`.
- **Start:** an idle courier starts at (max(T, `shift.start`), its location). A courier on its way
  makes its first stop at `departed_at + rate(departed_at) × blocks`, at a pickup no earlier than
  `ready_at`, and no earlier than T.
- **Impossible** as in stage 2, and also if it would leave for the pickup of an order it does not
  hold at or after `shift.end`. Stops of held orders after the end are allowed; the on-its-way
  first leg is not re-checked.
- **Placement, value, threshold and R6** are stage 2's (`4 × rise ≥ 3 × price`; a courier whose plan
  is impossible takes no order).
- **Dispatch:** each courier with room that is on shift at the request's `at`, in courier_id order,
  is dispatched its planned orders in plan order, passing over any with `T < ready_at − 1800`, up
  to its room. A courier off shift is dispatched nothing; its planned orders wait.
- **D1:** when a route's first stop is not the plan's first stop (a reporter with no room, or a
  courier whose first planned order was passed over), that stop moves to the front of the plan.
- **D2** (a planned pickup between the held stops of a full courier) is kept as specified.
- **D4, the search is pruned, not changed:** arrival bounds use `floor_rate(t)`, the lowest rate
  in force at or after t (d blocks by any legs leaving at t or later take at least
  `floor_rate(t) × d`). With a table whose rate never falls, an insertion never makes another
  stop earlier, so other orders only lose value, as in stage 2. When the rate can fall, a detour
  can be faster, so the value bound adds what the old orders still to be walked could gain
  (price − value), and the "rise equal to the price ends the search" shortcut is off. A literal,
  unpruned reading in `tests/test_engine.py` gives identical logs on days with rising, falling
  and no traffic, shifts and scheduled orders.
