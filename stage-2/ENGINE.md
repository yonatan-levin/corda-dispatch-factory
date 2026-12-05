# Dispatch stage 2 — engine and policy notes

`app/engine.py` (domain rules), `app/rules.py` (arithmetic) and `app/policy.py` (dispatch policy)
are pure and deterministic: no I/O, no clock, no randomness, no iteration over sets. The HTTP
side (`DESIGN.md`) replays journalled calls through them, so the same calls always give the same
responses and state. Ids compare as strings, character by character (`c10` < `c2`, R7).

## Couriers, routes and reports

- A courier holds an order from its dispatch to its delivery, at most `capacity` (1..4, default
  1) at a time. Room is counted in order inside one response: the orders held after the report's
  own delivery plus the earlier dispatches of the same response (R5). `order_ids` follow the
  dispatch order.
- A dispatch appends the order's pickup and dropoff to the route; the policy's route items are
  applied after the dispatches and checked: exactly the stops the held orders still need, each
  pickup before its dropoff, no duplicates (G7). An invalid dispatch or route raises instead of
  being answered.
- On its way (I3): a courier is on its way from any response that leaves it with a non-empty
  route until it reports the route's first stop. `departed_at` (internal, kept in the state)
  records when its current leg left, from its `location`. A new route for a courier on its way
  keeps its first stop; the response to its own report may reorder all its remaining stops.
- `routes` in every 200/201 response (I2): one item per courier whose route the response
  changed (dispatched to, reordered, or the reporter, always, even when its route is now empty),
  each with the full route, in courier_id order.
- Reports (G6), refusals in this order: the courier does not hold the order (another courier's,
  delivered, unknown) `wrong_order`; it holds it but the stop is not the route's first stop
  `wrong_state`; `picked_up` before `ready_at` `not_ready`.
- The courier record takes `status` and `order_id` from `route[0]`.

## Shared travel pay (I1)

At each reported stop, the leg runs from the courier's location (its last report, its seeded
location, or where it waited idle) to the stop. Each order on board when the leg started (picked
up, not yet delivered) gets `floor(10 × blocks / n)`; the floor is per leg and per order, and the
shares are summed per order. A leg with nobody on board pays nothing. At delivery
`courier = min(600 + pay, price − restaurant)`. With capacity 1 this is stage 1's `10 × blocks`.
The pay so far of each order on board is part of the engine state (`pay`), so a restart or an
export/import in the middle of a leg changes nothing (G8).

## Reading the past (I4, R2)

Everything is derived from the four order timestamps and the ledger (an order is dispatched at
most once). `get_order(id, as_of)`: `None` when placed after `as_of`; later timestamps are null,
`courier_id` is null when not dispatched by then, `status` follows. `summary(as_of)`: `at =
as_of`, accepted = placed by then, delivered and the totals = delivered by then; an undelivered
order counts `−floor(price / 2)` iff `as_of > promised_by + 1800`, an order delivered after
`as_of` (and not past that point) counts 0. With `as_of` equal to the highest accepted `at` the
result is byte-identical to the summary without it. Parsing and the range are the server's.

## Rule-4 net (I7)

After the policy, every accepted order undispatched past its `promised_by` (`at > promised_by`),
oldest promise first, goes to the nearest courier holding no order (ties by courier_id) with the
route `[pickup, dropoff]`, and leaves the policy's plans. `stats()["net_dispatches"]` counts it.

## State and the stage-1 upgrade (I5, R4)

`to_state()` writes version 2 (orders, couriers with `order_ids`, `route` and `departed_at`, `pay`,
ledger, policy plans). `from_state()` also takes a stage-1 engine state (version 1): every
courier gets capacity 1; a `to_pickup` courier holds its order with `[pickup, dropoff]`, on its
way since `dispatched_at`; a `to_dropoff` courier holds it with `[dropoff]`, on its way since
`picked_up_at` from the restaurant; the ledger is kept. Each stage-1 queue becomes the tail of
that courier's plan, in queue order. **R4:** every accepted stage-1 order never dispatched is
kept: one in no queue is placed by the stage-2 search without the acceptance test (it is
accepted already); if no plan can take it, it stays undispatched and the rule-4 net takes it once
it is past its promise. Nothing is dropped. The stage-2 policy is the one DISPATCH_POLICY names
(default `reference`).

## The starting policy, `reference` (I8)

It is the zero mark of the stage-2 score and the stage-2 fallback; it stays runnable as
`DISPATCH_POLICY=reference`. The stage-1 experiment policies are not carried (I9).

- **Plan:** per courier, one list of stops in the order it is to make them: its route's stops plus
  a pickup and a dropoff for every order planned for it and not yet dispatched. The held stops,
  in plan order, are always its route.
- **Start:** an idle courier starts at (`at`, its location). A courier on its way makes its first
  stop at `departed_at + travel(location, stop)`, at a pickup no earlier than `ready_at`, and no
  earlier than `at` (it has not reported it). Then the stops in turn, each `travel` after the
  previous one, a pickup no earlier than its `ready_at`.
- **Impossible** if more orders are on board than the capacity at any point, if it would leave
  for a pickup after that order's `promised_by` (the on-its-way first leg has left already and
  is not re-checked), or if any order would arrive more than 1800 s late.
- **Value:** the sum of the §9 values of all the plan's orders at their dropoff times.
- **Placement:** the new pickup at position i and dropoff at j > i of the new plan, both after the
  fixed first stop of a courier on its way, on every courier; rise = new value − old value; the
  highest rise wins; ties: lowest courier_id, then earliest pickup position, then earliest
  dropoff position. Accept iff `4 × rise ≥ 3 × price`, else `409 no_capacity`.
- **R6 / D3, an impossible plan:** a courier whose plan is already impossible (for example a held
  order will now be more than 1800 s late, or after a rule-4 dispatch) is skipped by placement,
  as in stage 1: every insertion into an impossible plan is impossible too. Its held orders go
  on; its planned orders are still dispatched when it has room. The zero mark depends on this.
- **Dispatch,** after every successful request: each courier with room, in courier_id order, is
  dispatched its planned orders with the earliest pickups, up to its room, in pickup order. The
  route of a courier dispatched to, and of the reporter, becomes the plan's stops of the orders
  it holds, in plan order.
- **D1, the plan follows the courier:** a reporter with no room can be left with a plan whose
  first stop is an undispatched order's pickup. It is on its way to its route's first stop, so
  that stop moves to the front of the plan. Hence a courier on its way always has
  `route[0] == plan[0]`.
- **D2, a property of the policy as specified (kept as is):** the plan's capacity test counts
  orders on board, but a dispatch needs room among the orders held. So the plan can put a pickup
  between the held stops of a full courier, which it cannot follow until a delivery frees room;
  such an order can pass its `promised_by` undispatched, and then the rule-4 net takes it. With
  capacity 1 this cannot happen (the net never fires on a followed capacity-1 day).
- **D4, the search is pruned, not changed:** other orders only lose value from an insertion, a
  later dropoff position never brings the new order earlier, and the start state bounds the new
  order's value on a courier; candidates that can neither beat the best rise strictly nor pass
  the acceptance test are dropped, and a rise equal to the price ends the search. A literal,
  unpruned reading in `tests/test_engine.py` gives identical logs on varied days.
