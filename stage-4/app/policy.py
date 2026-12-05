"""Dispatch policies (stage 3). Selected by the DISPATCH_POLICY environment variable (engine.py).

`reference` is the stage-3 starting policy ("A starting policy" in stage-3.md): the stage-2
reference (shared contract I8 with D1, R4 and R6) with exactly the spec's three changes, as the
team reads them (J9). It is the zero mark of the stage-3 score and the stage-3 fallback, so it
must stay runnable beside any improved policy (DISPATCH_POLICY=reference). Nothing is carried
from stage 2's experiments (J10). The default is `replan-scheduled` (S3-E1, below).

A policy object is attached to one Engine and has this interface:

    place(order, at) -> bool        decide on a new order at T = at; when it returns True it has
                                    recorded the order in its own state. When it returns False it
                                    changed nothing.
    dispatch(at, reporter, request_at) -> (dispatches, routes)
                                    after a successful mutation, at T = at: dispatches
                                    [(courier_id, order_id)] the engine applies in order (each
                                    courier on shift at request_at, the request's own at, holding
                                    fewer orders than its capacity, each order accepted and
                                    undispatched, no order twice), then routes {courier_id:
                                    [(order_id, action)]} replacing those couriers' routes. A
                                    courier on its way keeps its next stop; `reporter` (the courier
                                    whose report this response answers, or None) has not left yet
                                    and may be reordered freely.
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

from .rules import LATE_LIMIT, late_value

PICKUP = 0
DROPOFF = 1
# Stage 3: an order is not dispatched earlier than this many seconds before its ready_at.
DISPATCH_LEAD = 1800


def _never(rise, price):
    return False


class ReferencePolicy:
    """The stage-3 starting policy (contract I8 with D1, R4, R6, and J9's three changes).

    - A courier's plan is the stops of its route followed by a pickup and a dropoff for every
      order planned for it and not yet dispatched, in one list in the order the courier is to make
      them. A plan's held stops, in plan order, are always the courier's route. A courier on its
      way always has its route's first stop as the first stop of its plan.
    - Travel: a leg that leaves at t takes rate(t) × blocks (J1, J9 change 1).
    - Start: an idle courier starts at (max(T, shift.start), its location) (J9 change 2). A courier
      on its way makes its first stop at departed_at + rate(departed_at) × blocks(location,
      stop), at a pickup no earlier than ready_at, and no earlier than T (it has not reported it
      yet); after a late report its departure is (T, the stop). Then the stops in turn: a stop is
      made travel(previous stop, stop, the time it left) after the previous one, a pickup no
      earlier than ready_at.
    - Impossible if more orders are on board than the capacity at any point, if it leaves for a
      pickup after the order's promised_by, if it leaves for any pickup in the plan, held or not,
      at or after the end of its shift (J9 change 2, K2; dropoffs after the end are fine), or if
      any order would arrive more than 1,800 s late. The on-its-way first leg has already left
      and is not re-checked. Under R6 an impossible plan only blocks insertions on that courier;
      its route still runs.
    - Value: the sum of the §9 values of the plan's orders at their dropoff times.
    - Placement: the new pickup at position i and dropoff at j > i of the new plan, both after
      the fixed first stop of a courier on its way, on every courier; rise = new value - old
      value; the highest rise wins; ties go to the lowest courier_id, then the earliest pickup
      position, then the earliest dropoff position. Accept iff 4 * rise >= 3 * price. A courier
      whose plan is impossible takes no order (R6).
    - Dispatch, after every successful mutation at T: each courier with room (holding fewer
      orders than its capacity) that is eligible, on shift at both the request's at r and T
      (start <= r and T < end, K1), in courier_id order, is dispatched its planned orders in plan
      order, passing over any with T < ready_at - 1800, up to its room (J9 change 3, K7). A
      courier that is not eligible is dispatched nothing; its planned orders wait. The route of
      a courier dispatched to, and of the reporter, becomes the plan's stops of the orders it
      holds, in plan order.
    - D1: when a route's first stop is not the plan's first stop (a reporter with no room, or a
      courier whose first planned order was passed over), that stop moves to the front of the
      plan: the plan follows what the courier does next.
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

    def _pickup_limit(self, cid, promised_by):
        """The latest time cid may leave for the pickup of an order, held or not: not after
        promised_by, and before the end of its shift (J9, K2)."""
        shift = self.engine.couriers[cid]["shift"]
        if shift is not None and shift["end"] - 1 < promised_by:
            return shift["end"] - 1
        return promised_by

    def _compiled(self, cid):
        """The plan as (x, y, kind, ready_at, promised_by, price, limit) per stop; limit is the
        latest time to leave for a pickup, _pickup_limit for every pickup in the plan, held or not
        (K2). A dropoff's limit is promised_by and is not used as a leave limit."""
        comp = self._comp.get(cid)
        if comp is None:
            info = self._info
            comp = []
            for oid, action in self.plans[cid]:
                rx, ry, dx, dy, ready, prom, price = info[oid]
                if action == "pickup":
                    comp.append((rx, ry, PICKUP, ready, prom, price, self._pickup_limit(cid, prom)))
                else:
                    comp.append((dx, dy, DROPOFF, ready, prom, price, prom))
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
            t = at
            shift = c["shift"]
            if shift is not None and t < shift["start"]:
                t = shift["start"]
            return 0, t, loc["x"], loc["y"], on, on <= c["capacity"]
        sx, sy, kind, ready, prom, price, lim = self._compiled(cid)[0]
        t = dep + engine.traffic.rate(dep) * (abs(loc["x"] - sx) + abs(loc["y"] - sy))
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

        The search is pruned without changing its result. Bounds on arrival times use
        floor_rate(t), the lowest rate in force at or after t: d blocks covered by legs that all
        leave at t or later take at least floor_rate(t) × d seconds (the Manhattan triangle
        inequality). Bounds on value use G[k], the most the old orders from stop k on could gain.
        - When the rate never falls during the day (traffic.monotone), leaving later never arrives
          earlier and a detour is never faster, so inserting stops never makes a later stop
          earlier; the §9 value never rises with lateness, so every other order's change in value
          is <= 0 and G is 0. When the rate can fall, G[k] is the sum of price - value over the old
          dropoffs from k on.
        - A candidate's rise is at most the new order's own value (bounded by its earliest
          arrival) plus the changes found so far plus G of the stops not walked yet.
        - For a fixed pickup position, a later dropoff position never lets the new order arrive
          earlier than floor_rate-bound from the current state, so the bound at dropoff
          position j covers every later j.
        - The earliest the new pickup can be made by a courier is bounded from its start state,
          which bounds the new order's value on that courier.
        A candidate is dropped as soon as it can neither strictly beat the best rise so far (ties
        keep the earlier courier and positions) nor be accepted. With a monotone table a rise equal
        to the price cannot be beaten, so the search stops there. test_engine.py checks the pruned
        search against an unpruned one, with rising and falling traffic tables.
        """
        engine = self.engine
        traffic = engine.traffic
        rate = traffic.rate
        floor_rate = traffic.floor_rate
        mono = traffic.monotone
        new = self._order_info(order)
        nrx, nry, ndx, ndy, nready, nprom, nprice = new
        nride = abs(nrx - ndx) + abs(nry - ndy)     # blocks
        cannot_accept = self._cannot_accept if threshold else _never
        best = None         # (rise, courier_id, pickup position, dropoff position before old stop)
        best_rise = None
        stop_at = nprice if mono else None      # a rise that cannot be beaten

        for cid in engine.courier_ids:
            cap = engine.couriers[cid]["capacity"]
            nlim = self._pickup_limit(cid, nprom)
            s, t0, x0, y0, on0, ok = self._start(cid, at)
            if not ok or t0 > nlim:
                continue
            # Bound from the start state: the earliest the new order can arrive on this courier.
            tp = t0 + floor_rate(t0) * (abs(x0 - nrx) + abs(y0 - nry))
            if tp < nready:
                tp = nready
            late = tp + floor_rate(tp) * nride - nprom
            if late > LATE_LIMIT:
                continue
            bound = late_value(nprice, late)
            if mono and (cannot_accept(bound, nprice) or (best is not None and bound <= best_rise)):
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
                sx, sy, kind, ready, prom, price, lim = comp[k]
                if kind == PICKUP:
                    if t > lim:
                        feasible = False
                        break
                    t += rate(t) * (abs(x - sx) + abs(y - sy))
                    if t < ready:
                        t = ready
                    on += 1
                    if on > cap:
                        feasible = False
                        break
                else:
                    t += rate(t) * (abs(x - sx) + abs(y - sy))
                    late = t - prom
                    if late > LATE_LIMIT:
                        feasible = False
                        break
                    V[k] = late_value(price, late)
                    on -= 1
                x, y = sx, sy
                T[k], X[k], Y[k], ON[k] = t, x, y, on
            if not feasible:
                continue    # R6: a courier whose plan is impossible takes no order
            G = [0] * (n + 1)
            if not mono:
                for k in range(n - 1, s - 1, -1):
                    G[k] = G[k + 1] + (comp[k][5] - V[k] if comp[k][2] == DROPOFF else 0)
                ub = bound + G[s]
                if cannot_accept(ub, nprice) or (best is not None and ub <= best_rise):
                    continue

            for i in range(s, n + 1):
                # State before old stop i.
                if i == s:
                    t, x, y, on = t0, x0, y0, on0
                else:
                    t, x, y, on = T[i - 1], X[i - 1], Y[i - 1], ON[i - 1]
                if t > nlim:
                    break       # it would leave for the new pickup too late; times only grow
                if on >= cap:
                    continue
                mt = t + rate(t) * (abs(x - nrx) + abs(y - nry))
                if mt < nready:
                    mt = nready
                mx, my, mon = nrx, nry, on + 1
                mid = 0         # value change of the old stops between the new pickup and dropoff
                for j in range(i, n + 1):
                    # The new dropoff before old stop j.
                    dd = abs(mx - ndx) + abs(my - ndy)
                    td = mt + rate(mt) * dd
                    late = td - nprom
                    late_lb = late if mono else mt + floor_rate(mt) * dd - nprom
                    if late_lb > LATE_LIMIT:
                        break   # no later dropoff position arrives in time either
                    gj = G[j]
                    ub = late_value(nprice, late_lb) + mid + gj
                    if cannot_accept(ub, nprice) or (best is not None and ub <= best_rise):
                        break   # nor can any later dropoff position win
                    ok = False
                    if late <= LATE_LIMIT:
                        rise = late_value(nprice, late) + mid
                        ok = not (cannot_accept(rise + gj, nprice)
                                  or (best is not None and rise + gj <= best_rise))
                        if ok:
                            t2, x2, y2 = td, ndx, ndy
                            for k in range(j, n):
                                if k > 0 and t2 == T[k - 1] and x2 == X[k - 1] and y2 == Y[k - 1]:
                                    break   # same state as before: the rest of the plan is unchanged
                                sx, sy, kind, ready, prom, price, lim = comp[k]
                                if kind == PICKUP:
                                    if t2 > lim:
                                        ok = False
                                        break
                                    t2 += rate(t2) * (abs(x2 - sx) + abs(y2 - sy))
                                    if t2 < ready:
                                        t2 = ready
                                else:
                                    t2 += rate(t2) * (abs(x2 - sx) + abs(y2 - sy))
                                    late2 = t2 - prom
                                    if late2 > LATE_LIMIT:
                                        ok = False
                                        break
                                    rise += late_value(price, late2) - V[k]
                                    rest = rise + G[k + 1]
                                    if cannot_accept(rest, nprice) or (best is not None and rest <= best_rise):
                                        ok = False
                                        break
                                x2, y2 = sx, sy
                            if ok and not mono and (cannot_accept(rise, nprice)
                                                    or (best is not None and rise <= best_rise)):
                                ok = False
                        if ok:
                            best = (rise, cid, i, j)
                            best_rise = rise
                            if stop_at is not None and rise >= stop_at:
                                break
                    if j == n:
                        break
                    # Old stop j stays between the new pickup and dropoff for every later j.
                    sx, sy, kind, ready, prom, price, lim = comp[j]
                    if kind == PICKUP:
                        if mt > lim:
                            break
                        mt += rate(mt) * (abs(mx - sx) + abs(my - sy))
                        if mt < ready:
                            mt = ready
                        mon += 1
                        if mon > cap:
                            break
                    else:
                        mt += rate(mt) * (abs(mx - sx) + abs(my - sy))
                        late = mt - prom
                        if late > LATE_LIMIT:
                            break
                        mid += late_value(price, late) - V[j]
                        mon -= 1
                    mx, my = sx, sy
                if stop_at is not None and best_rise is not None and best_rise >= stop_at:
                    break
            if stop_at is not None and best_rise is not None and best_rise >= stop_at:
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

    def dispatch(self, at, reporter, request_at=None):
        engine = self.engine
        if request_at is None:
            request_at = at
        couriers = engine.couriers
        orders = engine.orders
        out = []
        routes = {}
        for cid in engine.courier_ids:
            c = couriers[cid]
            room = c["capacity"] - len(c["order_ids"])
            take = []
            if room > 0 and self._planned[cid] and engine.eligible(cid, request_at, at):
                for oid, action in self.plans[cid]:
                    if action == "pickup" and orders[oid]["status"] == "placed":
                        if at < orders[oid]["ready_at"] - DISPATCH_LEAD:
                            continue    # too early: passed over, it waits in the plan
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
                # D1: a reporter with no room, or a courier whose first planned order was passed
                # over: it is on its way to its route's first stop.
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


class ReplanScheduledPolicy(ReferencePolicy):
    """S3-E1 `replan-scheduled` (pre-registered in checks/measure/ledger.md, stage 3): the
    reference, plus one re-placement of each scheduled order when its dispatch window opens.

    A scheduled order is committed to one courier when it is placed, hours ahead; by the time
    its window opens that courier may have been pushed, delayed by late reports or be near the
    end of its shift. At the start of dispatch(T), before the reference dispatch step, each
    scheduled order that is planned, undispatched, whose window is open (T >= ready_at - 1800)
    and that was not re-placed before qualifies; they are taken in (ready_at, order_id) order.
    For each, with k the courier whose plan holds it:
    - v_in is the I8 value of k's plan (None when that plan is impossible); its two stops are
      taken out, and v_out is the value of k's plan without them;
    - the I8 search over all couriers runs with the acceptance test off (adopt's search) and
      gives the best placement p and its rise r*;
    - if p exists and (v_in is None or r* > v_in - v_out) the order is recorded at p; otherwise
      its stops go back where they were. When v_out is None but v_in is not (taking the order
      out would leave k's plan impossible), the order goes back: the plan with it is the only
      possible one.
    - It is marked re-placed either way: at most once per order.
    Then the reference dispatch step runs unchanged. Acceptance and the 3/4 test, D1, R6, K1,
    K2 and the rule-4 net are the reference's. The plan value leaves out the fixed first stop
    of a courier on its way, as place() does; that stop is never a planned order's stop.
    """

    name = "replan-scheduled"

    def __init__(self, engine):
        super().__init__(engine)
        self._replaced = {}     # order_id -> True: re-placed once already (until delivered)
        self._probe = None      # set while the search runs only to find a placement

    def _value(self, cid, at):
        """The I8 value of cid's plan from its start state, or None when the plan is
        impossible (the walk of place())."""
        engine = self.engine
        rate = engine.traffic.rate
        cap = engine.couriers[cid]["capacity"]
        s, t, x, y, on, ok = self._start(cid, at)
        if not ok:
            return None
        total = 0
        comp = self._compiled(cid)
        for k in range(s, len(comp)):
            sx, sy, kind, ready, prom, price, lim = comp[k]
            if kind == PICKUP:
                if t > lim:
                    return None
                t += rate(t) * (abs(x - sx) + abs(y - sy))
                if t < ready:
                    t = ready
                on += 1
                if on > cap:
                    return None
            else:
                t += rate(t) * (abs(x - sx) + abs(y - sy))
                late = t - prom
                if late > LATE_LIMIT:
                    return None
                total += late_value(price, late)
                on -= 1
            x, y = sx, sy
        return total

    def _record(self, order, info, cid, pickup_pos, dropoff_pos):
        if self._probe is not None:
            self._probe.append((cid, pickup_pos, dropoff_pos))
            return
        super()._record(order, info, cid, pickup_pos, dropoff_pos)

    def _take_out(self, oid):
        """Remove a planned, undispatched order from its plan: (courier, pickup position,
        dropoff position in the plan with it, info)."""
        cid = self._owner.pop(oid)
        plan = self.plans[cid]
        pi = plan.index((oid, "pickup"))
        di = plan.index((oid, "dropoff"))
        del plan[di]
        del plan[pi]
        self._planned[cid] -= 1
        info = self._info.pop(oid)
        self._drop_comp(cid)
        return cid, pi, di, info

    def _replan(self, at):
        orders = self.engine.orders
        due = []
        for oid in self._owner:
            o = orders[oid]
            if (o["status"] == "placed" and o["scheduled_for"] is not None
                    and oid not in self._replaced and at >= o["ready_at"] - DISPATCH_LEAD):
                due.append((o["ready_at"], oid))
        due.sort()
        for _, oid in due:
            self._replaced[oid] = True
            order = orders[oid]
            k = self._owner[oid]
            v_in = self._value(k, at)
            k, pi, di, info = self._take_out(oid)
            v_out = self._value(k, at)
            if v_out is None and v_in is not None:
                self._record(order, info, k, pi, di)
                continue
            self._probe = []
            try:
                found = self.place(order, at, threshold=False)
            finally:
                probe, self._probe = self._probe, None
            if found:
                cid, p, q = probe[0]
                before = v_out if cid == k else self._value(cid, at)
                self._record(order, info, cid, p, q)
                after = self._value(cid, at)
                if v_in is None or after - before > v_in - v_out:
                    continue            # moved (or kept at its place by the search)
                self._take_out(oid)
            self._record(order, info, k, pi, di)    # back where it was

    def dispatch(self, at, reporter, request_at=None):
        self._replan(at)
        return super().dispatch(at, reporter, request_at)

    def reported(self, courier_id, order_id, action):
        super().reported(courier_id, order_id, action)
        if action == "dropoff":
            self._replaced.pop(order_id, None)

    def forget(self, order_id):
        super().forget(order_id)
        self._replaced.pop(order_id, None)

    def to_state(self):
        state = super().to_state()
        state["replaced"] = sorted(self._replaced)
        return state

    def load_state(self, state):
        super().load_state(state)
        self._replaced = {}
        for oid in state.get("replaced", []):
            oid = str(oid)
            if oid not in self.engine.orders:
                raise ValueError("policy state names an unknown order")
            self._replaced[oid] = True


POLICIES = {
    ReferencePolicy.name: ReferencePolicy,
    ReplanScheduledPolicy.name: ReplanScheduledPolicy,
}

# The default is S3-E1 replan-scheduled, kept by the stage-3 measure (checks/measure/ledger.md);
# the reference stays selectable (DISPATCH_POLICY=reference). Nothing is carried from stage 2 (J10).
DEFAULT_POLICY = ReplanScheduledPolicy.name


def make_policy(name, engine):
    cls = POLICIES.get(name)
    if cls is None:
        raise ValueError(f"unknown dispatch policy {name!r}; known: {sorted(POLICIES)}")
    return cls(engine)
