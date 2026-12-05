"""Dispatch policies (stage 2). Selected by the DISPATCH_POLICY environment variable (engine.py).

`reference` is the stage-2 starting policy ("A starting policy" in stage-2.md), implemented as
the team agreed to read it (shared contract I8). It is the zero mark of the stage-2 score and
the stage-2 fallback, so it must stay runnable beside any improved policy
(DISPATCH_POLICY=reference). The stage-1 experiment policies are not carried into stage 2 (I9);
`idle-takes-over` is the stage-2 experiment S2-E1, stage 1's E3 re-implemented for plans.

A policy object is attached to one Engine and has this interface:

    place(order, at) -> bool        decide on a new order; when it returns True it has recorded the
                                    order in its own state. When it returns False it changed nothing.
    dispatch(at, reporter) -> (dispatches, routes)
                                    after a successful mutation: dispatches [(courier_id, order_id)]
                                    the engine applies in order (each courier holding fewer orders
                                    than its capacity, each order accepted and undispatched, no
                                    order twice), then routes {courier_id: [(order_id, action)]}
                                    replacing those couriers' routes. A courier on its way keeps its
                                    next stop; `reporter` (the courier whose report this response
                                    answers, or None) has not left yet and may be reordered freely.
    reported(courier_id, order_id, action)
                                    the courier made this stop (called before dispatch).
    forget(order_id)                the engine's rule-4 net dispatched this order outside the policy.
    net_assigned(courier_id, order_id)
                                    ... to this idle courier, with the route [pickup, dropoff].
    unplanned() -> [order_id]       accepted, undispatched orders in no plan.
    adopt(order, at) -> bool        place an already accepted order without the acceptance test
                                    (the stage-1 upgrade, R4); False leaves it to the rule-4 net.
    to_state() -> dict              JSON-serialisable policy state: {"plans": {courier_id: [[order_id,
                                    action], ...]}}. Engine._from_stage1_state builds the same shape.
    load_state(d)                   restore from to_state(), after the engine's own state is loaded.

Determinism: no clock, no randomness, no iteration over sets; couriers are always visited in
courier_id order (Python string order, character by character).
"""

from .rules import LATE_LIMIT, SECONDS_PER_BLOCK, late_value

PICKUP = 0
DROPOFF = 1


def _never(rise, price):
    return False


class ReferencePolicy:
    """The stage-2 starting policy (contract I8).

    - A courier's plan is the stops of its route followed by a pickup and a dropoff for every
      order planned for it and not yet dispatched, in one list in the order the courier is to make
      them. A plan's held stops, in plan order, are always the courier's route. A courier on its
      way always has its route's first stop as the first stop of its plan.
    - Start: an idle courier starts at (at, its location). A courier on its way makes its first
      stop at departed_at + travel(location, stop), at a pickup no earlier than ready_at, and no
      earlier than `at` (it has not reported it yet); then the stops in turn: a stop is made
      travel(previous stop, stop) after the previous one, a pickup no earlier than ready_at.
    - Impossible if more orders are on board than the capacity at any point, if it leaves for a
      pickup after the order's promised_by (the on-its-way first leg has already left and is not
      re-checked), or if any order would arrive more than 1,800 s late.
    - Value: the sum of the §9 values of the plan's orders at their dropoff times.
    - Placement: the new pickup at position i and dropoff at j > i of the new plan, both after
      the fixed first stop of a courier on its way, on every courier; rise = new value - old
      value; the highest rise wins; ties go to the lowest courier_id, then the earliest pickup
      position, then the earliest dropoff position. Accept iff 4 * rise >= 3 * price. A courier
      whose plan is impossible takes no order: every insertion into it is impossible too.
    - Dispatch, after every successful mutation: each courier with room (holding fewer orders
      than its capacity), in courier_id order, is dispatched its planned orders with the earliest
      pickups, up to its room, in pickup order. The route of a courier dispatched to, and of the
      reporter, becomes the plan's stops of the orders it holds, in plan order.
    - A reporter with no room may be left with a plan whose first stop is an undispatched order's
      pickup. It is on its way to its route's first stop, so that stop moves to the front of the
      plan (team reading: the plan follows what the courier does next).
    """

    name = "reference"

    def __init__(self, engine):
        self.engine = engine
        self.plans = {cid: [] for cid in engine.courier_ids}    # [(order_id, action), ...]
        self._info = {}       # order_id -> (rx, ry, dx, dy, ready, promised_by, price)
        self._owner = {}      # order_id -> courier_id whose plan holds it
        self._planned = {cid: 0 for cid in engine.courier_ids}  # undispatched orders per plan
        self._comp = {}       # courier_id -> compiled plan, or missing when stale

    # ----------------------------------------------------------------- helpers

    def _order_info(self, order):
        r = self.engine.restaurants[order["restaurant_id"]]["location"]
        d = order["dropoff"]
        return (r["x"], r["y"], d["x"], d["y"], order["ready_at"], order["promised_by"], order["price"])

    def _compiled(self, cid):
        """The plan as (x, y, kind, ready_at, promised_by, price) per stop."""
        comp = self._comp.get(cid)
        if comp is None:
            info = self._info
            comp = []
            for oid, action in self.plans[cid]:
                rx, ry, dx, dy, ready, prom, price = info[oid]
                if action == "pickup":
                    comp.append((rx, ry, PICKUP, ready, prom, price))
                else:
                    comp.append((dx, dy, DROPOFF, ready, prom, price))
            self._comp[cid] = comp
        return comp

    def _start(self, cid, at):
        """(s, t, x, y, on_board, ok): the state after the fixed part of the plan. s is the number
        of fixed stops (1 for a courier on its way, else 0); ok is False when the fixed first
        stop already makes the plan impossible."""
        engine = self.engine
        c = engine.couriers[cid]
        loc = c["location"]
        on = 0
        orders = engine.orders
        for oid in c["order_ids"]:
            if orders[oid]["status"] == "picked_up":
                on += 1
        dep = c["departed_at"]
        if dep is None:
            return 0, at, loc["x"], loc["y"], on, on <= c["capacity"]
        sx, sy, kind, ready, prom, price = self._compiled(cid)[0]
        t = dep + SECONDS_PER_BLOCK * (abs(loc["x"] - sx) + abs(loc["y"] - sy))
        if kind == PICKUP:
            if t < ready:
                t = ready
            if t < at:
                t = at
            on += 1
            return 1, t, sx, sy, on, on <= c["capacity"]
        if t < at:
            t = at
        return 1, t, sx, sy, on - 1, t - prom <= LATE_LIMIT

    @staticmethod
    def _cannot_accept(rise, price):
        """The acceptance test, as its negation: refuse unless 4 * rise >= 3 * price. It must be
        monotone in rise (a larger rise never turns an acceptable placement into a refused one);
        that keeps the pruning in place() exact."""
        return 4 * rise < 3 * price

    def _drop_comp(self, cid):
        self._comp.pop(cid, None)

    # ----------------------------------------------------------------- interface

    def adopt(self, order, at):
        """R4: put an order that is already accepted (an undispatched stage-1 order in no queue)
        where the I8 search puts it, without the acceptance test. False when no plan can take
        it: it is left to the engine's rule-4 net."""
        return self.place(order, at, threshold=False)

    def unplanned(self):
        """Accepted, undispatched orders in no plan, in (placed_at, order_id) order."""
        engine = self.engine
        return [oid for oid in engine._order_seq
                if oid in engine._undispatched and oid not in self._owner]

    def place(self, order, at, threshold=True):
        """Choose the I8 placement, or refuse. With threshold=False the acceptance test is off
        (adopt).

        The search is pruned without changing its result:
        - Inserting stops never makes a later stop earlier (travel obeys the triangle inequality
          and waits only grow) and the §9 value never rises with lateness, so every other order's
          change in value is <= 0: a candidate's rise is at most the new order's own value plus
          the (non-positive) changes found so far, and only falls as the walk goes on.
        - For a fixed pickup position, a later dropoff position never makes the new order arrive
          earlier, and adds orders delayed by the pickup alone, so that bound only falls with the
          dropoff position.
        - The earliest the new pickup can be made by a courier is from its start state (any later
          position is further along a path, by the triangle inequality), which bounds the new
          order's value on that courier before its plan is walked.
        A candidate is dropped as soon as it can neither strictly beat the best rise so far (ties
        keep the earlier courier and positions) nor be accepted. A rise equal to the price cannot
        be beaten, so the search stops there. test_engine.py checks the pruned search against an
        unpruned one.
        """
        engine = self.engine
        new = self._order_info(order)
        nrx, nry, ndx, ndy, nready, nprom, nprice = new
        nride = SECONDS_PER_BLOCK * (abs(nrx - ndx) + abs(nry - ndy))
        cannot_accept = self._cannot_accept if threshold else _never
        best = None         # (rise, courier_id, pickup position, dropoff position before old stop)
        best_rise = None

        for cid in engine.courier_ids:
            cap = engine.couriers[cid]["capacity"]
            s, t0, x0, y0, on0, ok = self._start(cid, at)
            if not ok:
                continue
            # Bound from the start state: the earliest the new order can arrive on this courier.
            tp = t0 + SECONDS_PER_BLOCK * (abs(x0 - nrx) + abs(y0 - nry))
            if tp < nready:
                tp = nready
            late = tp + nride - nprom
            if late > LATE_LIMIT:
                continue
            bound = late_value(nprice, late)
            if cannot_accept(bound, nprice) or (best is not None and bound <= best_rise):
                continue

            # Walk the old plan from the start state: the state after each stop and each value.
            comp = self._compiled(cid)
            n = len(comp)
            T = [0] * n
            X = [0] * n
            Y = [0] * n
            ON = [0] * n
            V = [0] * n
            t, x, y, on = t0, x0, y0, on0
            if s:
                T[0], X[0], Y[0], ON[0] = t, x, y, on
            feasible = True
            for k in range(s, n):
                sx, sy, kind, ready, prom, price = comp[k]
                if kind == PICKUP:
                    if t > prom:
                        feasible = False
                        break
                    t += SECONDS_PER_BLOCK * (abs(x - sx) + abs(y - sy))
                    if t < ready:
                        t = ready
                    on += 1
                    if on > cap:
                        feasible = False
                        break
                else:
                    t += SECONDS_PER_BLOCK * (abs(x - sx) + abs(y - sy))
                    late = t - prom
                    if late > LATE_LIMIT:
                        feasible = False
                        break
                    V[k] = late_value(price, late)
                    on -= 1
                x, y = sx, sy
                T[k], X[k], Y[k], ON[k] = t, x, y, on
            if not feasible:
                continue

            for i in range(s, n + 1):
                # State before old stop i.
                if i == s:
                    t, x, y, on = t0, x0, y0, on0
                else:
                    t, x, y, on = T[i - 1], X[i - 1], Y[i - 1], ON[i - 1]
                if t > nprom:
                    break       # it would leave for the new pickup after promised_by; times only grow
                if on >= cap:
                    continue
                mt = t + SECONDS_PER_BLOCK * (abs(x - nrx) + abs(y - nry))
                if mt < nready:
                    mt = nready
                mx, my, mon = nrx, nry, on + 1
                mid = 0         # value change of the old stops between the new pickup and dropoff
                for j in range(i, n + 1):
                    # The new dropoff before old stop j.
                    td = mt + SECONDS_PER_BLOCK * (abs(mx - ndx) + abs(my - ndy))
                    late = td - nprom
                    if late > LATE_LIMIT:
                        break
                    rise = late_value(nprice, late) + mid
                    if cannot_accept(rise, nprice) or (best is not None and rise <= best_rise):
                        break
                    ok = True
                    t2, x2, y2 = td, ndx, ndy
                    for k in range(j, n):
                        if k > 0 and t2 == T[k - 1] and x2 == X[k - 1] and y2 == Y[k - 1]:
                            break   # same state as before: the rest of the plan is unchanged
                        sx, sy, kind, ready, prom, price = comp[k]
                        if kind == PICKUP:
                            if t2 > prom:
                                ok = False
                                break
                            t2 += SECONDS_PER_BLOCK * (abs(x2 - sx) + abs(y2 - sy))
                            if t2 < ready:
                                t2 = ready
                        else:
                            t2 += SECONDS_PER_BLOCK * (abs(x2 - sx) + abs(y2 - sy))
                            late = t2 - prom
                            if late > LATE_LIMIT:
                                ok = False
                                break
                            rise += late_value(price, late) - V[k]
                            if cannot_accept(rise, nprice) or (best is not None and rise <= best_rise):
                                ok = False
                                break
                        x2, y2 = sx, sy
                    if ok:
                        best = (rise, cid, i, j)
                        best_rise = rise
                        if rise >= nprice:
                            break
                    if j == n:
                        break
                    # Old stop j stays between the new pickup and dropoff for every later j.
                    sx, sy, kind, ready, prom, price = comp[j]
                    if kind == PICKUP:
                        if mt > prom:
                            break
                        mt += SECONDS_PER_BLOCK * (abs(mx - sx) + abs(my - sy))
                        if mt < ready:
                            mt = ready
                        mon += 1
                        if mon > cap:
                            break
                    else:
                        mt += SECONDS_PER_BLOCK * (abs(mx - sx) + abs(my - sy))
                        late = mt - prom
                        if late > LATE_LIMIT:
                            break
                        mid += late_value(price, late) - V[j]
                        mon -= 1
                    mx, my = sx, sy
                if best_rise is not None and best_rise >= nprice:
                    break
            if best_rise is not None and best_rise >= nprice:
                break

        if best is None:    # no possible placement passes the acceptance test
            return False
        _, cid, i, j = best
        self._record(order, new, cid, i, j + 1)
        return True

    def _record(self, order, info, cid, pickup_pos, dropoff_pos):
        """Put an accepted order in cid's plan: its pickup at pickup_pos and its dropoff at
        dropoff_pos of the new plan (dropoff_pos > pickup_pos)."""
        oid = order["order_id"]
        plan = self.plans[cid]
        plan.insert(pickup_pos, (oid, "pickup"))
        plan.insert(dropoff_pos, (oid, "dropoff"))
        self._info[oid] = info
        self._owner[oid] = cid
        self._planned[cid] += 1
        self._drop_comp(cid)

    def dispatch(self, at, reporter):
        engine = self.engine
        couriers = engine.couriers
        orders = engine.orders
        out = []
        routes = {}
        for cid in engine.courier_ids:
            c = couriers[cid]
            room = c["capacity"] - len(c["order_ids"])
            take = []
            if room > 0 and self._planned[cid]:
                for oid, action in self.plans[cid]:
                    if action == "pickup" and orders[oid]["status"] == "placed":
                        take.append(oid)
                        if len(take) == room:
                            break
            if not take and cid != reporter:
                continue
            for oid in take:
                out.append((cid, oid))
            self._planned[cid] -= len(take)
            held = {}
            for oid in c["order_ids"]:
                held[oid] = True
            for oid in take:
                held[oid] = True
            plan = self.plans[cid]
            route = [stop for stop in plan if stop[0] in held]
            if route and plan[0] != route[0]:
                # A reporter with no room: it is on its way to its route's first stop.
                plan.remove(route[0])
                plan.insert(0, route[0])
                self._drop_comp(cid)
            routes[cid] = route
        return out, routes

    def reported(self, courier_id, order_id, action):
        plan = self.plans[courier_id]
        plan.remove((order_id, action))
        self._drop_comp(courier_id)
        if action == "dropoff":
            self._info.pop(order_id, None)
            self._owner.pop(order_id, None)

    def forget(self, order_id):
        cid = self._owner.pop(order_id, None)
        if cid is None:
            return
        plan = self.plans[cid]
        plan.remove((order_id, "pickup"))
        plan.remove((order_id, "dropoff"))
        self._planned[cid] -= 1
        self._info.pop(order_id, None)
        self._drop_comp(cid)

    def net_assigned(self, courier_id, order_id):
        self.plans[courier_id][0:0] = [(order_id, "pickup"), (order_id, "dropoff")]
        self._info[order_id] = self._order_info(self.engine.orders[order_id])
        self._owner[order_id] = courier_id
        self._drop_comp(courier_id)

    def to_state(self):
        return {"plans": {cid: [[oid, action] for oid, action in self.plans[cid]]
                          for cid in self.engine.courier_ids}}

    def load_state(self, state):
        engine = self.engine
        plans = state["plans"]
        if sorted(plans) != engine.courier_ids:
            raise ValueError("policy plans do not match the couriers")
        self.plans = {}
        self._info = {}
        self._owner = {}
        self._planned = {}
        self._comp = {}
        for cid in engine.courier_ids:
            c = engine.couriers[cid]
            plan = [(str(oid), str(action)) for oid, action in plans[cid]]
            planned = 0
            seen = {}
            for oid, action in plan:
                order = engine.orders.get(oid)
                if order is None or action not in ("pickup", "dropoff") or (oid, action) in seen:
                    raise ValueError("policy plan names a stop that cannot be planned")
                if self._owner.get(oid, cid) != cid:
                    raise ValueError("policy plans name an order twice")
                seen[(oid, action)] = True
                if order["status"] == "placed":
                    if action == "pickup":
                        planned += 1
                    elif (oid, "pickup") not in seen:
                        raise ValueError("policy plan has a dropoff before its pickup")
                elif order["courier_id"] != cid or order["status"] == "delivered":
                    raise ValueError("policy plan names an order the courier does not hold")
                self._owner[oid] = cid
                self._info[oid] = self._order_info(order)
            for oid, action in plan:
                if engine.orders[oid]["status"] == "placed" and (oid, "dropoff" if action == "pickup" else "pickup") not in seen:
                    raise ValueError("policy plan misses a stop of a planned order")
            held = {}
            for oid in c["order_ids"]:
                held[oid] = True
            route = [stop for stop in plan if stop[0] in held]
            if route != c["route"] or (route and plan[0] != route[0]):
                raise ValueError("policy plan does not follow the courier's route")
            self.plans[cid] = plan
            self._planned[cid] = planned
        # An undispatched order may be in no plan (R4: an upgraded order no plan could take);
        # the engine's rule-4 net takes it once it is past its promised_by.


class IdleTakesOver:
    """Experiment S2-E1 `idle-takes-over` (checks/measure/ledger.md, stage 2): stage 1's E3
    carried to plans. A mixin placed before a ReferencePolicy subclass; it adds one step at the
    end of dispatch(at, reporter), after the reference dispatches.

    Each courier c that holds no order and has an empty plan (courier_id order) considers every
    planned, undispatched order o in another courier k's plan:
        arr_c(o) = max(at + travel(c, R_o), ready_o) + travel(R_o, D_o)   (c goes straight)
        arr_k(o) = o's dropoff time in k's plan, walked from k's start state as in placement;
                   the walk has no impossibility tests, so an impossible plan (R6/D3) is
                   walked the same way.
    o is a candidate iff arr_c(o) < arr_k(o). The chosen candidate has the largest value gain
    value(arr_c) - value(arr_k) (§9 value at late = arrival - promised_by), then the largest time
    saved arr_k - arr_c, then the lowest order_id. Its two stops leave k's plan, c's plan becomes
    [pickup, dropoff], and o is dispatched to c in the same response with that route. Removing
    stops never delays k's other stops, so only k's arrivals are walked again. A courier or an
    order is never named twice. Placement, the threshold, the reference dispatch step, D1 and the
    rule-4 net are unchanged.

    The engine applies this response's dispatches after dispatch() returns, so a courier
    dispatched to here still shows its old state: an idle one starts at (at, its location),
    which is where and when it leaves.

    gains_only (S2-E3): a candidate also needs a positive value gain.
    """

    gains_only = False

    def _arrivals(self, cid, at, taken):
        """[(dropoff time, order_id)] for the planned orders of cid that are still undispatched
        after this response's dispatches so far (`taken`)."""
        s, t, x, y, _on, _ok = self._start(cid, at)
        comp = self._compiled(cid)
        plan = self.plans[cid]
        orders = self.engine.orders
        out = []
        for k in range(s, len(comp)):
            sx, sy, kind, ready, prom, price = comp[k]
            t += SECONDS_PER_BLOCK * (abs(x - sx) + abs(y - sy))
            if kind == PICKUP:
                if t < ready:
                    t = ready
            else:
                oid = plan[k][0]
                if orders[oid]["status"] == "placed" and oid not in taken:
                    out.append((t, oid))
            x, y = sx, sy
        return out

    def dispatch(self, at, reporter):
        out, routes = super().dispatch(at, reporter)
        engine = self.engine
        couriers = engine.couriers
        plans = self.plans
        takers = [cid for cid in engine.courier_ids
                  if not plans[cid] and not couriers[cid]["order_ids"]]
        if not takers:
            return out, routes
        taken = {}
        for _, oid in out:
            taken[oid] = True
        arrivals = {}
        for k in engine.courier_ids:
            if self._planned[k]:
                arr = self._arrivals(k, at, taken)
                if arr:
                    arrivals[k] = arr
        if not arrivals:
            return out, routes
        info = self._info
        gains_only = self.gains_only
        for c in takers:
            loc = couriers[c]["location"]
            cx, cy = loc["x"], loc["y"]
            best = None     # (gain, saved, order_id, k)
            for k, arr in arrivals.items():
                for arr_k, oid in arr:
                    rx, ry, dx, dy, ready, prom, price = info[oid]
                    pick = at + SECONDS_PER_BLOCK * (abs(cx - rx) + abs(cy - ry))
                    if pick < ready:
                        pick = ready
                    arr_c = pick + SECONDS_PER_BLOCK * (abs(rx - dx) + abs(ry - dy))
                    if arr_c >= arr_k:
                        continue
                    gain = late_value(price, arr_c - prom) - late_value(price, arr_k - prom)
                    if gains_only and gain <= 0:
                        continue
                    saved = arr_k - arr_c
                    if (best is None or gain > best[0] or (gain == best[0] and (
                            saved > best[1] or (saved == best[1] and oid < best[2])))):
                        best = (gain, saved, oid, k)
            if best is None:
                continue
            _, _, oid, k = best
            plan = plans[k]
            plan.remove((oid, "pickup"))
            plan.remove((oid, "dropoff"))
            self._planned[k] -= 1
            self._drop_comp(k)
            stops = [(oid, "pickup"), (oid, "dropoff")]
            plans[c] = list(stops)
            self._owner[oid] = c
            self._drop_comp(c)
            out.append((c, oid))
            routes[c] = stops
            taken[oid] = True
            arr = self._arrivals(k, at, taken) if self._planned[k] else None
            if arr:
                arrivals[k] = arr
            else:
                del arrivals[k]
                if not arrivals:
                    break
        return out, routes


class IdleTakesOverPolicy(IdleTakesOver, ReferencePolicy):
    """Experiment S2-E1 on `reference` (rejected: S2-R1 in the ledger)."""

    name = "idle-takes-over"


class IdleTakesOverLatePolicy(IdleTakesOver, ReferencePolicy):
    """Experiment S2-E3, the rework of S2-E1: a take-over needs a positive value gain,
    late_value(price, arr_c - promised_by) > late_value(price, arr_k - promised_by), so the idle
    courier is spent only on an order it makes less late. Everything else is S2-E1."""

    name = "idle-takes-over-late"
    gains_only = True


POLICIES = {
    ReferencePolicy.name: ReferencePolicy,
    IdleTakesOverPolicy.name: IdleTakesOverPolicy,
    IdleTakesOverLatePolicy.name: IdleTakesOverLatePolicy,
}

# `reference` (the starting policy, contract I8) and `idle-takes-over` (S2-E1, rejected) stay
# selectable with DISPATCH_POLICY; the default is S2-E3 `idle-takes-over-late`.
DEFAULT_POLICY = IdleTakesOverLatePolicy.name


def make_policy(name, engine):
    cls = POLICIES.get(name)
    if cls is None:
        raise ValueError(f"unknown dispatch policy {name!r}; known: {sorted(POLICIES)}")
    return cls(engine)
