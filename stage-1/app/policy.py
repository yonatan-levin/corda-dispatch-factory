"""Dispatch policies. Selected by the DISPATCH_POLICY environment variable (see engine.py).

`reference` is the stage-1 §12 starting policy, implemented exactly as the team agreed to read
it. It is the zero mark of the Dispatch score, so it must stay runnable beside any improved
policy.

A policy object is attached to one Engine and has this interface:

    place(order, at) -> bool        decide on a new order; when it returns True it has recorded the
                                    order in its own state. When it returns False it changed nothing.
    dispatch(at) -> [(courier_id, order_id), ...]
                                    the dispatches the policy wants after a successful mutation;
                                    each names an idle courier and an accepted, undispatched order,
                                    and no courier or order twice.
    forget(order_id)                the engine dispatched this order outside the policy (rule-4 net).
    to_state() -> dict              JSON-serialisable policy state.
    load_state(d)                   restore from to_state(), after the engine's own state is loaded.

Determinism: no clock, no randomness, no iteration over sets; couriers are always visited in
courier_id order (Python string order, character by character).
"""

from .rules import LATE_LIMIT, SECONDS_PER_BLOCK, late_value


class ReferencePolicy:
    """§12 starting policy.

    Reading used (agreed in the stage-1 handoff):
    - One queue per courier, holding accepted, undispatched orders.
    - When and where a courier is next free:
        idle       -> (at, its location)
        to_pickup  -> (max(dispatched_at + travel(location at dispatch, R), ready_at, at) + travel(R, D), D)
        to_dropoff -> (max(picked_up_at + travel(R, D), at), D)
      A courier's location only changes on a report, so its current location is its location
      at dispatch.
    - The queue is carried in turn: dispatch time t = previous free time,
      pickup = max(t + travel(pos, R), ready_at), arrival = pickup + travel(R, D), worth the §9
      value for late = arrival - promised_by.
    - A queue is impossible if any order in it has t > promised_by or late > 1800.
    - Placement tries every position of every courier's queue; rise = value(new queue) -
      value(old queue); impossible new queues are excluded. Highest rise wins; ties go to the
      lowest courier_id, then the earliest position. Accept iff 4 * rise >= 3 * price.
    - After each successful request, each idle courier with a queue is dispatched the first
      order in its queue, couriers in courier_id order.

    When reality drifts from the plan (a courier reports later than the plan assumed), a queue
    that was possible can become impossible. Chosen behaviour: the queue is kept as it is and
    is never reordered; while it is impossible, placement skips that courier, because every
    insertion into an impossible queue is impossible too; its orders are still dispatched in
    turn when the courier is idle. An order in it that passes its promised_by undispatched is
    taken by the engine's rule-4 net as soon as any courier is idle, and leaves the queue
    (engine._settle, forget()). In a world that follows the dispatches this never happens: the
    net count stays 0.
    """

    name = "reference"

    def __init__(self, engine):
        self.engine = engine
        self.queues = {cid: [] for cid in engine.courier_ids}
        # order_id -> (rx, ry, dx, dy, ready_at, promised_by, price, ride) for queued orders,
        # where ride = travel(R, D). Derived data; rebuilt by load_state.
        self._info = {}

    # ----------------------------------------------------------------- helpers

    def _order_info(self, order):
        r = self.engine.restaurants[order["restaurant_id"]]["location"]
        d = order["dropoff"]
        rx, ry, dx, dy = r["x"], r["y"], d["x"], d["y"]
        ride = SECONDS_PER_BLOCK * (abs(rx - dx) + abs(ry - dy))
        return (rx, ry, dx, dy, order["ready_at"], order["promised_by"], order["price"], ride)

    def _next_free(self, courier_id, at):
        """(time, x, y) at which the courier is next free, never before `at`.

        idle:       (at, location)
        to_pickup:  pickup = max(dispatched_at + travel(location, R), ready_at, at);
                    free = pickup + travel(R, D), at D. A courier that has not reported its
                    pickup yet cannot pick up before `at`, so the floor applies at the pickup
                    step (team refinement after Reviwer's early check).
        to_dropoff: free = max(picked_up_at + travel(R, D), at), at D.
        """
        engine = self.engine
        c = engine.couriers[courier_id]
        status = c["status"]
        loc = c["location"]
        if status == "idle":
            return at, loc["x"], loc["y"]
        o = engine.orders[c["order_id"]]
        rloc = engine.restaurants[o["restaurant_id"]]["location"]
        d = o["dropoff"]
        rx, ry, dx, dy = rloc["x"], rloc["y"], d["x"], d["y"]
        ride = SECONDS_PER_BLOCK * (abs(rx - dx) + abs(ry - dy))
        if status == "to_pickup":
            reach = o["dispatched_at"] + SECONDS_PER_BLOCK * (abs(loc["x"] - rx) + abs(loc["y"] - ry))
            t = max(reach, o["ready_at"], at) + ride
        else:  # to_dropoff
            t = max(o["picked_up_at"] + ride, at)
        return t, dx, dy

    @staticmethod
    def _cannot_accept(rise, price):
        """§12 acceptance test, as its negation: refuse unless 4 * rise >= 3 * price.

        Subclasses (the measured experiments) replace only this predicate. It must be monotone
        in rise (a larger rise never turns an acceptable placement into a refused one); that
        keeps the pruning in place() exact."""
        return 4 * rise < 3 * price

    # ----------------------------------------------------------------- interface

    def place(self, order, at):
        """Choose the §12 placement, or refuse.

        The search is pruned without changing its result. Inserting an order never makes a later
        order earlier (travel obeys the triangle inequality and waits only grow), and the §9 value
        never rises with lateness, so every other queued order's change in value is <= 0. Hence a
        position's rise is at most the new order's own value there, and the running rise of a
        suffix walk only falls. A candidate is dropped as soon as it can neither strictly beat the
        best rise so far (ties keep the earlier courier and position) nor be accepted
        (_cannot_accept; 3/4 of the price for the reference). Only acceptable candidates are ever
        kept as best, so best is None exactly when the order is refused.
        test_engine.py checks the pruned search against an unpruned one.
        """
        new = self._order_info(order)
        nrx, nry, ndx, ndy, nready, nprom, nprice, nride = new
        info = self._info
        cannot_accept = self._cannot_accept
        best = None  # (rise, courier_id, position)

        for cid in self.engine.courier_ids:
            queue = self.queues[cid]
            t, x, y = self._next_free(cid, at)

            # Walk the current queue: start state before each order, its value, feasibility.
            starts = []
            vals = []
            feasible = True
            for oid in queue:
                rx, ry, dx, dy, ready, prom, price, ride = info[oid]
                starts.append((t, x, y))
                if t > prom:
                    feasible = False
                    break
                pick = t + SECONDS_PER_BLOCK * (abs(x - rx) + abs(y - ry))
                if pick < ready:
                    pick = ready
                arr = pick + ride
                late = arr - prom
                if late > LATE_LIMIT:
                    feasible = False
                    break
                vals.append(late_value(price, late))
                t, x, y = arr, dx, dy
            if not feasible:
                # Inserting an order never makes a later order earlier, so every new queue for
                # this courier is impossible too.
                continue
            starts.append((t, x, y))

            n = len(queue)
            for i in range(n + 1):
                t, x, y = starts[i]
                if t > nprom:
                    # Start times only grow with the position: no later position is possible.
                    break
                pick = t + SECONDS_PER_BLOCK * (abs(x - nrx) + abs(y - nry))
                if pick < nready:
                    pick = nready
                arr = pick + nride
                late = arr - nprom
                if late > LATE_LIMIT:
                    continue
                rise = late_value(nprice, late)
                if cannot_accept(rise, nprice) or (best is not None and rise <= best[0]):
                    continue
                t, x, y = arr, ndx, ndy
                ok = True
                for j in range(i, n):
                    if (t, x, y) == starts[j]:
                        # Same start as before: the rest of the queue is unchanged.
                        break
                    rx, ry, dx, dy, ready, prom, price, ride = info[queue[j]]
                    if t > prom:
                        ok = False
                        break
                    pick = t + SECONDS_PER_BLOCK * (abs(x - rx) + abs(y - ry))
                    if pick < ready:
                        pick = ready
                    arr = pick + ride
                    late = arr - prom
                    if late > LATE_LIMIT:
                        ok = False
                        break
                    rise += late_value(price, late) - vals[j]
                    if cannot_accept(rise, nprice) or (best is not None and rise <= best[0]):
                        ok = False
                        break
                    t, x, y = arr, dx, dy
                if not ok:
                    continue
                best = (rise, cid, i)

        if best is None:  # no feasible placement passes _cannot_accept
            return False
        _, cid, pos = best
        self.queues[cid].insert(pos, order["order_id"])
        info[order["order_id"]] = new
        return True

    def dispatch(self, at):
        couriers = self.engine.couriers
        out = []
        for cid in self.engine.courier_ids:
            queue = self.queues[cid]
            if queue and couriers[cid]["status"] == "idle":
                oid = queue.pop(0)
                self._info.pop(oid, None)
                out.append((cid, oid))
        return out

    def forget(self, order_id):
        for cid in self.engine.courier_ids:
            queue = self.queues[cid]
            if order_id in queue:
                queue.remove(order_id)
        self._info.pop(order_id, None)

    def to_state(self):
        return {"queues": {cid: list(self.queues[cid]) for cid in self.engine.courier_ids}}

    def load_state(self, state):
        queues = state["queues"]
        if sorted(queues) != self.engine.courier_ids:
            raise ValueError("policy queues do not match the couriers")
        self.queues = {cid: [str(oid) for oid in queues[cid]] for cid in self.engine.courier_ids}
        self._info = {}
        for cid in self.engine.courier_ids:
            for oid in self.queues[cid]:
                order = self.engine.orders.get(oid)
                if order is None or order["status"] != "placed" or oid in self._info:
                    raise ValueError("policy queue names an order that cannot be queued")
                self._info[oid] = self._order_info(order)


class AcceptPositivePolicy(ReferencePolicy):
    """Experiment E1 `accept-positive` (checks/measure/ledger.md, cause C1).

    The §12 policy with one change, the acceptance test: accept iff a feasible placement exists
    and its rise is > 0 (strict); otherwise 409 no_capacity. Placement search, tie-break,
    impossible-queue exclusion, dispatch of queue heads and the engine's rule-4 net are unchanged.
    """

    name = "accept-positive"

    @staticmethod
    def _cannot_accept(rise, price):
        return rise <= 0


class AcceptHalfPolicy(ReferencePolicy):
    """Experiment E1b `accept-half` (checks/measure/ledger.md, cause C1).

    The §12 policy with one change, the acceptance test: accept iff 2 * rise >= price;
    otherwise 409 no_capacity. Everything else is unchanged.
    """

    name = "accept-half"

    @staticmethod
    def _cannot_accept(rise, price):
        return 2 * rise < price


POLICIES = {
    ReferencePolicy.name: ReferencePolicy,
    AcceptPositivePolicy.name: AcceptPositivePolicy,
    AcceptHalfPolicy.name: AcceptHalfPolicy,
}

DEFAULT_POLICY = ReferencePolicy.name


def make_policy(name, engine):
    cls = POLICIES.get(name)
    if cls is None:
        raise ValueError(f"unknown dispatch policy {name!r}; known: {sorted(POLICIES)}")
    return cls(engine)
