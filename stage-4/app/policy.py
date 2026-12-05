"""Dispatch policies (stage 4). Selected by the DISPATCH_POLICY environment variable (engine.py).

`reference` is the stage-4 starting policy ("A starting policy" in stage-4.md, contract L11): the
stage-3 reference (J9 with K1, K2 and K7) with exactly the spec's changes. It is the zero mark of
the stage-4 score and the stage-4 fallback (L12: stage 3's replan-scheduled is not carried into
the fallback). The default is `replan-scheduled` (S4-E1, kept by the stage-4 measure);
DISPATCH_POLICY=reference selects the reference.

A policy object is attached to one Engine and has this interface:

    place(order, at) -> bool        decide on a new order at T = at; when it returns True it has
                                    recorded the order in its own state. When it returns False it
                                    changed nothing.
    dispatch(at, reporter, request_at) -> (dispatches, routes)
                                    after a successful mutation, at T = at: dispatches
                                    [(courier_id, order_id)] the engine applies in order (each
                                    courier eligible: not offline, on shift at request_at and at,
                                    holding fewer orders than its capacity; each order placed; no
                                    order twice), then routes {courier_id: [(order_id, action)]}
                                    replacing those couriers' routes. A courier on its way keeps
                                    its next stop; `reporter` (the courier whose stop or offline
                                    report this response answers, or None) has not left yet and
                                    may be reordered freely; after an undo it is on its way.
    reported(courier_id, order_id, action)
                                    the courier made this stop (called before dispatch).
    cancelled(order_id)             the order was cancelled (it was placed); it leaves its plan.
    went_offline(courier_id, returned, at)
                                    the courier went offline; `returned` went back to placed.
    undone(courier_id, order_id, action, returned, at)
                                    the courier's last stop was taken back; `returned` went back
                                    to placed.
    forget(order_id)                the engine's rule-4 net dispatched this order outside the policy.
    net_assigned(courier_id, order_id)
                                    ... to this idle courier, with the order's stops as its route.
    unplanned() -> [order_id]       placed orders in no plan.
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
PICKUP_ACTIONS = ("pickup", "second_pickup")
# Stage 3: an order is not dispatched earlier than this many seconds before its ready_at.
DISPATCH_LEAD = 1800


def _never(rise, price):
    return False


def _on_board(order):
    return order["delivered_at"] is None and (order["picked_up_at"] is not None
                                              or order.get("second_picked_up_at") is not None)


def _stops(oid, two):
    if two:
        return [(oid, "pickup"), (oid, "second_pickup"), (oid, "dropoff")]
    return [(oid, "pickup"), (oid, "dropoff")]


class ReferencePolicy:
    """The stage-4 starting policy (L11): the stage-3 reference (contract I8 with D1, R4, R6, J9,
    K1, K2, K7) with the spec's stage-4 changes.

    - A courier's plan is the stops of its route followed by the stops of every order planned for
      it and not yet dispatched, in one list in the order the courier is to make them. A plan's
      held stops, in plan order, are always the courier's route. A courier on its way always has
      its route's first stop as the first stop of its plan.
    - Travel: a leg that leaves at t takes rate(t) × blocks (J1).
    - Start: an idle courier starts at (max(T, shift.start), its location). A courier on its way
      makes its first stop at departed_at + rate(departed_at) × blocks(location, stop), at a
      pickup no earlier than that restaurant's ready time, and no earlier than T. Then the stops
      in turn, a pickup no earlier than its own restaurant's ready time.
    - On board: an order is on board from its first pickup, either one, until its dropoff; it
      counts once toward the capacity (L6).
    - Impossible if more orders are on board than the capacity at any point, if it leaves for any
      pickup after the order's promised_by or at or after the end of its shift (K2, both pickups of
      a two-restaurant order), or if any order would arrive more than 1,800 s late. The on-its-way
      first leg has already left and is not re-checked. Under R6 an impossible plan only blocks
      insertions on that courier; its route still runs.
    - Value: the sum of the §9 values of the plan's orders at their dropoff times.
    - Placement: the new pickup at position i and dropoff at j > i of the new plan; an order from
      two restaurants has its two pickups next to each other, at i and i + 1, in either order,
      and its dropoff at j > i + 1 (L11). All positions come after the fixed first stop of a
      courier on its way, on every courier that is not offline; rise = new value - old value; the
      highest rise wins; ties go to the lowest courier_id, then the earliest pickup position, then
      the earliest dropoff position, then the first restaurant's pickup first. Accept iff 4 * rise
      >= 3 * price. A courier whose plan is impossible takes no order (R6).
    - Dispatch, after every successful mutation at T: each courier with room that is eligible
      (not offline, on shift at both the request's at r and T, K1, L7), in courier_id order, is
      dispatched its planned orders in plan order (an order at its first pickup stop), passing
      over any with T < ready_at - 1800, up to its room (K7). The route of a courier dispatched
      to, and of the reporter, becomes the plan's stops of the orders it holds, in plan order.
    - D1: when a route's first stop is not the plan's first stop, that stop moves to the front of
      the plan: the plan follows what the courier does next.
    - Cancelled: the order leaves its plan. Offline: the courier's plan keeps only the orders it
      still holds; each order that left it is tried in the other couriers' plans as a newly
      placed order is, earliest promised_by first (then order_id), and stays unplanned where a
      newly placed order would be refused. An offline courier's plan takes no new order. Undo:
      the courier's plan starts with the stop taken back and loses the orders that went back to
      placed; each is tried in every plan as a newly placed order is, earliest promised_by
      first, and stays unplanned where it would be refused.
    """

    name = "reference"

    def __init__(self, engine):
        self.engine = engine
        self.plans = {cid: [] for cid in engine.courier_ids}    # [(order_id, action), ...]
        self._info = {}       # order_id -> (rx, ry, dx, dy, ready, promised_by, price, r2x, r2y, ready2)
        self._owner = {}      # order_id -> courier_id whose plan holds it
        self._planned = {cid: 0 for cid in engine.courier_ids}  # undispatched orders per plan
        self._comp = {}       # courier_id -> compiled plan, or missing when stale

    # ----------------------------------------------------------------- helpers

    def _order_info(self, order):
        r = self.engine.restaurants[order["restaurant_id"]]["location"]
        d = order["dropoff"]
        second = order.get("second_restaurant_id")
        if second is None:
            return (r["x"], r["y"], d["x"], d["y"], order["ready_at"], order["promised_by"], order["price"],
                    None, None, None)
        r2 = self.engine.restaurants[second]["location"]
        return (r["x"], r["y"], d["x"], d["y"], order["ready_at"], order["promised_by"], order["price"],
                r2["x"], r2["y"], order["second_ready_at"])

    def _pickup_limit(self, cid, promised_by):
        """The latest time cid may leave for the pickup of an order, held or not: not after
        promised_by, and before the end of its shift (J9, K2)."""
        shift = self.engine.couriers[cid]["shift"]
        if shift is not None and shift["end"] - 1 < promised_by:
            return shift["end"] - 1
        return promised_by

    def _compiled(self, cid):
        """The plan as (x, y, kind, ready, promised_by, price, limit, boards) per stop: ready is the
        stop's own ready time (a pickup); limit is the latest time to leave for a pickup,
        _pickup_limit for every pickup (K2); boards is 1 at the pickup that puts an order on board
        (its first pickup in the plan, when it is not on board yet)."""
        comp = self._comp.get(cid)
        if comp is None:
            info = self._info
            orders = self.engine.orders
            boarded = {}
            comp = []
            for oid, action in self.plans[cid]:
                rx, ry, dx, dy, ready, prom, price, r2x, r2y, ready2 = info[oid]
                if action == "dropoff":
                    comp.append((dx, dy, DROPOFF, ready, prom, price, prom, 0))
                    continue
                boards = 0
                if oid not in boarded:
                    boarded[oid] = True
                    o = orders.get(oid)
                    if o is None or not _on_board(o):
                        boards = 1
                lim = self._pickup_limit(cid, prom)
                if action == "pickup":
                    comp.append((rx, ry, PICKUP, ready, prom, price, lim, boards))
                else:
                    comp.append((r2x, r2y, PICKUP, ready2, prom, price, lim, boards))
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
            if _on_board(orders[oid]):
                on += 1
        dep = c["departed_at"]
        if dep is None:
            t = at
            shift = c["shift"]
            if shift is not None and t < shift["start"]:
                t = shift["start"]
            return 0, t, loc["x"], loc["y"], on, on <= c["capacity"]
        sx, sy, kind, ready, prom, price, lim, boards = self._compiled(cid)[0]
        t = dep + engine.traffic.rate(dep) * (abs(loc["x"] - sx) + abs(loc["y"] - sy))
        if kind == PICKUP:
            if t < ready:
                t = ready
            if t < at:
                t = at
            on += boards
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
        """Placed orders in no plan, in (placed_at, order_id) order."""
        engine = self.engine
        return [oid for oid in engine._order_seq
                if oid in engine._undispatched and oid not in self._owner]

    def place(self, order, at, threshold=True):
        """Choose the I8 placement (L11 for two restaurants), or refuse. With threshold=False the
        acceptance test is off (adopt).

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
        - For fixed pickup positions and pickup order, a later dropoff position never lets the
          new order arrive earlier than the floor_rate bound from the current state, so the bound
          at dropoff position j covers every later j.
        - The earliest the new order can arrive on a courier is bounded from its start state (the
          lower of the two pickup orders), which bounds its value on that courier.
        Candidates are visited in tie order (courier, pickup position, dropoff position, pickup
        order: the two pickup orders are walked side by side), and one is dropped as soon as it
        can neither strictly beat the best rise so far nor be accepted. With a monotone table a
        rise equal to the price cannot be beaten, so the search stops there. test_engine.py
        checks the pruned search against an unpruned one.
        """
        engine = self.engine
        traffic = engine.traffic
        rate = traffic.rate
        floor_rate = traffic.floor_rate
        mono = traffic.monotone
        new = self._order_info(order)
        nrx, nry, ndx, ndy, nready, nprom, nprice, n2x, n2y, nready2 = new
        if n2x is None:
            seqs = (((nrx, nry, nready),),)
        else:
            seqs = (((nrx, nry, nready), (n2x, n2y, nready2)), ((n2x, n2y, nready2), (nrx, nry, nready)))
        npick = len(seqs[0])
        nv = len(seqs)
        cannot_accept = self._cannot_accept if threshold else _never
        best = None         # (rise, courier_id, pickup position, dropoff position before old stop, variant)
        best_rise = None
        stop_at = nprice if mono else None      # a rise that cannot be beaten

        for cid in engine.courier_ids:
            c = engine.couriers[cid]
            if c["offline"]:
                continue        # an offline courier's plan takes no new order
            cap = c["capacity"]
            nlim = self._pickup_limit(cid, nprom)
            s, t0, x0, y0, on0, ok = self._start(cid, at)
            if not ok or t0 > nlim:
                continue
            # Bound from the start state: the earliest the new order can arrive on this courier.
            late = None
            for seq in seqs:
                tp, px, py = t0, x0, y0
                for qx, qy, qready in seq:
                    tp += floor_rate(tp) * (abs(px - qx) + abs(py - qy))
                    if tp < qready:
                        tp = qready
                    px, py = qx, qy
                lv = tp + floor_rate(tp) * (abs(px - ndx) + abs(py - ndy)) - nprom
                if late is None or lv < late:
                    late = lv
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
                sx, sy, kind, ready, prom, price, lim, boards = comp[k]
                if kind == PICKUP:
                    if t > lim:
                        feasible = False
                        break
                    t += rate(t) * (abs(x - sx) + abs(y - sy))
                    if t < ready:
                        t = ready
                    on += boards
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
                # The new pickups, in each order: the state after them.
                MT = [0] * nv
                MX = [0] * nv
                MY = [0] * nv
                MON = [on + 1] * nv
                MID = [0] * nv   # value change of the old stops between the new pickups and dropoff
                alive = [True] * nv
                for v in range(nv):
                    mt, mx, my = t, x, y
                    for qx, qy, qready in seqs[v]:
                        if mt > nlim:
                            alive[v] = False
                            break
                        mt += rate(mt) * (abs(mx - qx) + abs(my - qy))
                        if mt < qready:
                            mt = qready
                        mx, my = qx, qy
                    MT[v], MX[v], MY[v] = mt, mx, my
                done = False
                for j in range(i, n + 1):
                    for v in range(nv):
                        if not alive[v]:
                            continue
                        # The new dropoff before old stop j.
                        mt, mx, my = MT[v], MX[v], MY[v]
                        dd = abs(mx - ndx) + abs(my - ndy)
                        td = mt + rate(mt) * dd
                        late = td - nprom
                        late_lb = late if mono else mt + floor_rate(mt) * dd - nprom
                        if late_lb > LATE_LIMIT:
                            alive[v] = False    # no later dropoff position arrives in time either
                            continue
                        gj = G[j]
                        ub = late_value(nprice, late_lb) + MID[v] + gj
                        if cannot_accept(ub, nprice) or (best is not None and ub <= best_rise):
                            alive[v] = False    # nor can any later dropoff position win
                            continue
                        if late > LATE_LIMIT:
                            continue
                        rise = late_value(nprice, late) + MID[v]
                        ok = not (cannot_accept(rise + gj, nprice)
                                  or (best is not None and rise + gj <= best_rise))
                        if ok:
                            t2, x2, y2 = td, ndx, ndy
                            for k in range(j, n):
                                if k > 0 and t2 == T[k - 1] and x2 == X[k - 1] and y2 == Y[k - 1]:
                                    break   # same state as before: the rest of the plan is unchanged
                                sx, sy, kind, ready, prom, price, lim, boards = comp[k]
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
                            best = (rise, cid, i, j, v)
                            best_rise = rise
                            if stop_at is not None and rise >= stop_at:
                                done = True
                                break
                    if done or j == n:
                        break
                    # Old stop j stays between the new pickups and dropoff for every later j.
                    sx, sy, kind, ready, prom, price, lim, boards = comp[j]
                    for v in range(nv):
                        if not alive[v]:
                            continue
                        mt, mx, my = MT[v], MX[v], MY[v]
                        if kind == PICKUP:
                            if mt > lim:
                                alive[v] = False
                                continue
                            mt += rate(mt) * (abs(mx - sx) + abs(my - sy))
                            if mt < ready:
                                mt = ready
                            MON[v] += boards
                            if MON[v] > cap:
                                alive[v] = False
                                continue
                        else:
                            mt += rate(mt) * (abs(mx - sx) + abs(my - sy))
                            late = mt - prom
                            if late > LATE_LIMIT:
                                alive[v] = False
                                continue
                            MID[v] += late_value(price, late) - V[j]
                            MON[v] -= 1
                        MT[v], MX[v], MY[v] = mt, sx, sy
                    if not any(alive):
                        break
                if stop_at is not None and best_rise is not None and best_rise >= stop_at:
                    break
            if stop_at is not None and best_rise is not None and best_rise >= stop_at:
                break

        if best is None:    # no possible placement passes the acceptance test
            return False
        _, cid, i, j, v = best
        self._record(order, new, cid, i, j + npick, v)
        return True

    def _record(self, order, info, cid, pickup_pos, dropoff_pos, variant=0):
        """Put an accepted order in cid's plan: its pickup(s) from pickup_pos (the second
        restaurant's first when variant is 1) and its dropoff at dropoff_pos of the new plan."""
        oid = order["order_id"]
        plan = self.plans[cid]
        if order.get("second_restaurant_id") is None:
            pickups = [(oid, "pickup")]
        elif variant == 0:
            pickups = [(oid, "pickup"), (oid, "second_pickup")]
        else:
            pickups = [(oid, "second_pickup"), (oid, "pickup")]
        plan[pickup_pos:pickup_pos] = pickups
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
                taken = {}
                for oid, action in self.plans[cid]:
                    if action in PICKUP_ACTIONS and orders[oid]["status"] == "placed" and oid not in taken:
                        taken[oid] = True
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

    def _remove(self, order_id):
        """Take an order's stops out of its plan; returns the courier, or None."""
        cid = self._owner.pop(order_id, None)
        if cid is None:
            return None
        self.plans[cid] = [stop for stop in self.plans[cid] if stop[0] != order_id]
        self._info.pop(order_id, None)
        self._drop_comp(cid)
        return cid

    def forget(self, order_id):
        """The order leaves its plan: the net is dispatching it, or it was cancelled. Either way
        it is not held by anyone (yet), so it counted as a planned order."""
        cid = self._owner.get(order_id)
        if cid is not None and self.engine.orders[order_id]["courier_id"] is None:
            self._planned[cid] -= 1
        self._remove(order_id)

    def cancelled(self, order_id):
        """L11: a cancelled order leaves the plan it was in (it was placed)."""
        self.forget(order_id)

    def _try_again(self, order_ids, at):
        """Place orders that left a plan as newly placed orders are, earliest promised_by first;
        a refused one stays unplanned (it waits for the rule-4 net)."""
        orders = self.engine.orders
        for oid in sorted(order_ids, key=lambda o: (orders[o]["promised_by"], o)):
            self.place(orders[oid], at)

    def went_offline(self, courier_id, returned, at):
        """L11: the plan keeps only the orders the courier still holds; every other order in it
        is tried in the other couriers' plans (the offline courier takes no new order)."""
        held = {}
        for oid in self.engine.couriers[courier_id]["order_ids"]:
            held[oid] = True
        left = []
        for oid, action in self.plans[courier_id]:
            if oid not in held and oid not in left:
                left.append(oid)
        for oid in left:
            self._owner.pop(oid, None)
            self._info.pop(oid, None)
        self.plans[courier_id] = [stop for stop in self.plans[courier_id] if stop[0] in held]
        self._planned[courier_id] = 0
        self._drop_comp(courier_id)
        self._try_again(left, at)

    def undone(self, courier_id, order_id, action, returned, at):
        """L11: the plan starts with the stop taken back and loses the orders that went back to
        placed; each of those is tried in every plan."""
        if action == "dropoff":
            self._info[order_id] = self._order_info(self.engine.orders[order_id])
            self._owner[order_id] = courier_id
        gone = {}
        for oid in returned:
            gone[oid] = True
            self._owner.pop(oid, None)
            self._info.pop(oid, None)
        plan = [stop for stop in self.plans[courier_id] if stop[0] not in gone]
        plan.insert(0, (order_id, action))
        self.plans[courier_id] = plan
        self._drop_comp(courier_id)
        self._try_again(list(returned), at)

    def net_assigned(self, courier_id, order_id):
        order = self.engine.orders[order_id]
        self.plans[courier_id][0:0] = _stops(order_id, order.get("second_restaurant_id") is not None)
        self._info[order_id] = self._order_info(order)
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
                if order is None or (oid, action) in seen or action not in ("pickup", "second_pickup", "dropoff"):
                    raise ValueError("policy plan names a stop that cannot be planned")
                if action == "second_pickup" and order.get("second_restaurant_id") is None:
                    raise ValueError("policy plan names a stop that cannot be planned")
                if self._owner.get(oid, cid) != cid:
                    raise ValueError("policy plans name an order twice")
                seen[(oid, action)] = True
                if order["status"] == "placed":
                    if action == "dropoff":
                        if any(stop not in seen for stop in _stops(oid, order.get("second_restaurant_id") is not None)[:-1]):
                            raise ValueError("policy plan has a dropoff before its pickup")
                    elif oid not in self._owner:
                        planned += 1
                elif order["courier_id"] != cid or order["status"] not in ("dispatched", "picked_up"):
                    raise ValueError("policy plan names an order the courier does not hold")
                self._owner[oid] = cid
                self._info[oid] = self._order_info(order)
            for oid, action in plan:
                order = engine.orders[oid]
                if order["status"] == "placed":
                    for stop in _stops(oid, order.get("second_restaurant_id") is not None):
                        if stop not in seen:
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
    """S4-E1 `replan-scheduled`: S3-E1 (pre-registered in checks/measure/ledger.md, stage 3)
    carried to stage 4 (L12), adapted only where stage 4 forces it.

    At the start of dispatch(T), before the reference dispatch step, each scheduled order that
    is planned, undispatched, whose window is open (T >= ready_at - 1800, the ready_at field: the
    first restaurant's, G2) and that was not re-placed before qualifies; they are taken in
    (ready_at, order_id) order. For each, with k the courier whose plan holds it:
    - v_in is the I8 value of k's plan (None when that plan is impossible); its stops are taken
      out, and v_out is the value of k's plan without them;
    - the I8 search over all couriers runs with the acceptance test off (adopt's search; for a
      two-restaurant order L11's adjacent pickups in either order; offline couriers are skipped,
      as for any placement) and gives the best placement p and its rise r*;
    - if p exists and (v_in is None or r* > v_in - v_out) the order is recorded at p; otherwise
      its stops go back where they were (also when v_out is None but v_in is not, as in S3-E1);
    - it is marked re-placed either way: at most once per order.
    Then the reference dispatch step runs unchanged. A cancelled order has left its plan and is
    never a candidate; an order given back (offline, undo) is one again once it is planned and
    undispatched. The plan value leaves out the fixed first stop of a courier on its way, as
    place() does; that stop is never a planned order's stop.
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
            sx, sy, kind, ready, prom, price, lim, boards = comp[k]
            if kind == PICKUP:
                if t > lim:
                    return None
                t += rate(t) * (abs(x - sx) + abs(y - sy))
                if t < ready:
                    t = ready
                on += boards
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

    def _record(self, order, info, cid, pickup_pos, dropoff_pos, variant=0):
        if self._probe is not None:
            self._probe.append((cid, pickup_pos, dropoff_pos, variant))
            return
        super()._record(order, info, cid, pickup_pos, dropoff_pos, variant)

    def _take_out(self, oid):
        """Remove a planned, undispatched order from its plan: (courier, its plan as it was, info)."""
        cid = self._owner.pop(oid)
        old = list(self.plans[cid])
        self.plans[cid] = [stop for stop in old if stop[0] != oid]
        self._planned[cid] -= 1
        info = self._info.pop(oid)
        self._drop_comp(cid)
        return cid, old, info

    def _put_back(self, oid, cid, old, info):
        self.plans[cid] = old
        self._owner[oid] = cid
        self._info[oid] = info
        self._planned[cid] += 1
        self._drop_comp(cid)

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
            v_in = self._value(self._owner[oid], at)
            k, old, info = self._take_out(oid)
            v_out = self._value(k, at)
            if v_out is None and v_in is not None:
                self._put_back(oid, k, old, info)
                continue
            self._probe = []
            try:
                found = self.place(order, at, threshold=False)
            finally:
                probe, self._probe = self._probe, None
            if found:
                cid, p, q, variant = probe[0]
                before = v_out if cid == k else self._value(cid, at)
                self._record(order, info, cid, p, q, variant)
                after = self._value(cid, at)
                if v_in is None or after - before > v_in - v_out:
                    continue            # moved
                self._take_out(oid)
            self._put_back(oid, k, old, info)   # back where it was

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

# The default is S4-E1 replan-scheduled, kept by the stage-4 measure (checks/measure/ledger.md);
# the reference, the stage-4 fallback (L12), stays selectable (DISPATCH_POLICY=reference).
DEFAULT_POLICY = ReplanScheduledPolicy.name


def make_policy(name, engine):
    cls = POLICIES.get(name)
    if cls is None:
        raise ValueError(f"unknown dispatch policy {name!r}; known: {sorted(POLICIES)}")
    return cls(engine)
