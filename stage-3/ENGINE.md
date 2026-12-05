# Dispatch stage 3 — engine and policy notes

`app/engine.py` (domain rules), `app/rules.py` (arithmetic and traffic) and `app/policy.py`
(dispatch policy) are pure and deterministic: no I/O, no clock, no randomness, no iteration over
sets (J10). The HTTP side (`DESIGN.md`) replays journalled calls through them, so the same calls
always give the same responses and state. Ids compare as strings, character by character (`c10`
< `c2`, R7). Stage 2's rules carry over except where this file says otherwise.

**T**, the highest accepted `at` after a request: the request's `at`, except for a late report
(a report whose `at` is below the highest accepted `at`, J5), where it is the unchanged earlier
maximum. Dispatches are made at T (`dispatched_at = T`).

**Eligible (K1):** a courier may be dispatched to in a response only if it is on shift at both
the request's `at` r and T: `start <= r` and `T < end` (`engine.eligible(courier_id, r, T)`).
Only a late report has r < T; for every other request this is "on shift at the request's `at`".
The policy and the rule-4 net both use it, and the engine raises on a dispatch that breaks it.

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
  no shift means on shift all day. The courier record ends with `shift`. A dispatch names only an
  eligible courier (K1, above). A courier whose shift has ended keeps its orders and its route,
  and reports as before. The policy may reorder the held stops of a courier off shift; that is a
  route change, not a dispatch, and the on-its-way rule still holds (G6).
- **The departure state:** `departed_at` is the T of the response that set the courier out for its
  current first stop, from its `location`. A location changes only on a report and every report
  resets the departure, so the departure location is always the courier's location. After a late
  report the courier leaves its stop at T, whether or not the response dispatches to it (K7).
- **Late reports (J5, K3):** `stale_time` is checked where §4 puts it, before `wrong_order`. It is
  given iff (1) the courier has an accepted report and `at` is below that report's `at`, or (2)
  for `picked_up`, the named order exists, has a `dispatched_at`, and `at` is below it, whoever
  holds the order. An unknown or undispatched order skips rule 2 and gets `wrong_order`; a courier
  with no accepted report gets only rule 2. Ticks and POST /orders with `at < max_at` stay
  `stale_time` (G4). A late report takes effect at its own `at` (`picked_up_at`/`delivered_at`,
  the location), `not_ready` still applies, the ledger appends in acceptance order (G3), `max_at`
  does not fall, and the leg pay is stage 2's. The courier's previous report is derived from its
  orders' `picked_up_at` and `delivered_at` on load, so older states need no new field.

## Scheduled orders (J4)

`place_order(..., scheduled_for=None)`: an int `>= at + prep_seconds` (the server's 422, before
`stale_time`; the engine repeats the check as a guard). `ready_at = scheduled_for`; the promise
follows J1. The order object gains `scheduled_for` (int or null) and `eta`.

## Delivery estimates (J6)

`eta` is worked out at read time (K6): each courier's route is replayed from its departure state;
the first leg uses `rate(departed_at)`, which can be earlier than `max_at`; arrive = depart +
`rate(depart) × blocks`; made = max(arrive, `max_at`, and `ready_at` at a pickup), the `max_at`
floor on every stop because none is reported yet; it leaves at once. `eta` is the dropoff's made
time; null unless the order is `dispatched` or `picked_up`, and null in `as_of` reads. Every
current order object carries it (`get_order`, `list_orders`, the POST /orders response, worked
out after that response's own dispatches); `to_state()` leaves it out. A list read replays each
courier at most once.

## Shared travel pay (I1), reading the past (I4, R2)

As in stage 2. `summary(as_of)` counts the ledger entries delivered by `as_of`, whatever their
place in the ledger (late reports put it out of `delivered_at` order).
- **G1:** `as_of` reads use event times (`picked_up_at`, `delivered_at`), so a late report changes
  what an `as_of` in [r, T) shows afterwards. Nothing freezes history.
- **G2:** a late delivery's value follows from its `delivered_at`, even if the order had been
  counted at minus half its price; this overrides §9's "does not change" only for late reports. A
  delivered report that is not late and comes after `promised_by + 1800` still has lateness over
  1800, so it counts −floor(price/2) as in §9.
- **G3:** the ledger split counts blocks only, so traffic and a late `delivered_at` do not change
  it. The ledger is in acceptance order.

## Rule-4 net (I7, J3, K1)

After the policy, every accepted order undispatched with `promised_by < T`, oldest promise first,
goes to the nearest courier that holds no order and is eligible (on shift at both the request's
`at` and T, K1) (blocks, ties by courier_id), with the route `[pickup, dropoff]`, and leaves the
policy's plans. Overdue stays `promised_by < T`. The net is not bound by the 1,800 s dispatch
window (K7); an overdue order is past its `ready_at` anyway.

## State and upgrades (J7)

`to_state()` writes version 3. `from_state()` takes versions 1, 2 and 3. A stage-2 state (version
2) keeps its plans and its on-its-way state; a stage-1 state goes through the stage-2 conversion
(I5, R4) first. For both, no order is scheduled, no courier has a shift and a block takes 20 s all
day (any `traffic` or `shift` in the stored seed is dropped). G5: every imported courier gets a
departure state for `eta` (a stage-2 `departed_at` with its current location; a stage-1 courier
through the I5 conversion); capacity carries over (stage 1 gives 1); `max_at` is kept. Stored
responses stay byte-exact (no `eta`, `scheduled_for` or `shift`); they and the export document
are the server's.

## The starting policy, `reference` (J9)

The stage-2 reference (I8 with D1, R4, R6) with the spec's three changes. It is the zero mark of
the stage-3 score and the fallback (`DISPATCH_POLICY=reference`, the default). Nothing is carried
from stage 2's experiments (J10).

- **Travel:** every leg of a plan walk takes `rate(depart) × blocks`.
- **Start:** an idle courier starts at (max(T, `shift.start`), its location). A courier on its way
  makes its first stop at `departed_at + rate(departed_at) × blocks`, at a pickup no earlier than
  `ready_at`, and no earlier than T.
- **Impossible** as in stage 2, and also if it would leave for any pickup in the plan, held or
  not, at or after `shift.end` (K2, the literal reading). Dropoffs after the end are fine; the
  on-its-way first leg has left already and is not re-checked.
- **Placement, value, threshold and R6** are stage 2's (`4 × rise ≥ 3 × price`; a courier whose plan
  is impossible takes no order). Under R6 an impossible plan only blocks insertions on that
  courier; its route still runs, so a courier past its shift end finishes its held orders.
- **Dispatch:** each courier with room that is eligible (K1), in courier_id order, is dispatched
  its planned orders in plan order, passing over any with `T < ready_at − 1800` (K7), up to its
  room. A courier that is not eligible is dispatched nothing; its planned orders wait.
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
