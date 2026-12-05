"""Dispatch stage-4 domain engine: orders (some scheduled, some from two restaurants, some
cancelled), couriers with capacity, routes, shifts and going offline, traffic, dispatches and
their history, shared travel pay, late and undone reports, delivery estimates, the day's value,
and reads of the day as it stood earlier (as_of).

Pure and deterministic: no I/O, no wall clock, no randomness, no iteration over sets. The same
state and the same call give the same result and the same state in any process, so a caller may
rebuild an engine by replaying its accepted calls.

The caller (the HTTP layer) has already done authentication, permissions, body validation
(types, ranges, unknown fields, unknown restaurant_id, second_restaurant_id, scheduled_for >= at
+ prep_seconds, the order_id key of offline and undo, the as_of range) and the idempotency
lookup. Each mutation here checks stale_time first, then the state the request needs in spec
order, then applies the change and runs the policy. A refusal changes nothing.

T, the highest accepted at after a request: the request's at, except for a late stop report (a
picked_up, second_picked_up or delivered report whose at is below the highest accepted at, J5),
where it is the unchanged earlier maximum. A cancel, an offline report and an undo are never
late (L1, L3, L4). Dispatches are made at T to couriers eligible at the request's at and T (K1)
and not offline (L7).

Every mutation returns (status, body); a refusal body is
{"error": {"code": ..., "message": ...}}. A 200/201 body carries "dispatches" and "routes".

Couriers (stage-2 "Capacity" and "Routes"; stage 3 "Shifts", "Late reports"; stage 4):
- A courier holds an order from its dispatch until its delivery, or until the order goes back to
  placed (offline, undo); it holds at most `capacity`.
- Its route is the ordered list of stops it still has to make, (order_id, action) with action
  "pickup", "second_pickup" or "dropoff".
- It is on its way from any response that leaves it with a non-empty route until it reports the
  route's first stop. Its departure state is (`departed_at`, `location`). While it is on its way,
  a new route must keep the same first stop. The response to its own report (a stop or offline)
  may reorder all of its remaining stops; `departed_at` is None meanwhile. After an undo it is on
  its way to the stop taken back, from where it was before that report, since the undo's at.
- Its undo record describes its last accepted stop report (L4); an offline report or an undo
  clears it.
"""

import copy
import os
from bisect import bisect_right

from .policy import DEFAULT_POLICY, POLICIES, make_policy
from .rules import LATE_LIMIT, PROMISE_SLACK, Traffic, blocks, late_value, leg_share, penalty, split_price2

STATE_VERSION = 4
STAGE3_STATE_VERSION = 3
STAGE2_STATE_VERSION = 2
STAGE1_STATE_VERSION = 1
ORDER_STATUSES = ("placed", "dispatched", "picked_up", "delivered", "cancelled")
PICKUP_ACTIONS = ("pickup", "second_pickup")
STOP_ACTIONS = ("pickup", "second_pickup", "dropoff")
STOP_EVENTS = {"picked_up": "pickup", "second_picked_up": "second_pickup", "delivered": "dropoff"}
REPORT_EVENTS = ("picked_up", "second_picked_up", "delivered", "offline", "undo")
ORDER_ID_PREFIX = "o"
# Zero-padded so that string order is creation order (up to 999,999 orders between resets).
ORDER_ID_WIDTH = 6
POLICY_ENV = "DISPATCH_POLICY"
CAPACITY_MIN = 1
CAPACITY_MAX = 4
STAGE4_ORDER_FIELDS = ("cancelled_at", "second_restaurant_id", "second_ready_at", "second_picked_up_at")


def _error(status, code, message):
    return status, {"error": {"code": code, "message": message}}


def _order_record(order):
    """A copy of the stored order: the stage-4 order object without its read-time eta."""
    out = dict(order)
    out["dropoff"] = dict(order["dropoff"])
    return out


def _order_view(order, eta=None):
    """The stage-4 order object: the stored order with its eta (J6)."""
    out = _order_record(order)
    out["eta"] = eta
    return out


def _stops_view(route):
    return [{"order_id": oid, "action": action} for oid, action in route]


def _courier_view(courier):
    """The stage-4 courier record: the stage-3 fields, then offline (L3)."""
    route = courier["route"]
    if route:
        first_oid, first_action = route[0]
        status = "to_pickup" if first_action in PICKUP_ACTIONS else "to_dropoff"
    else:
        first_oid, status = None, "idle"
    loc = courier["location"]
    shift = courier["shift"]
    return {
        "courier_id": courier["courier_id"],
        "status": status,
        "location": {"x": loc["x"], "y": loc["y"]},
        "order_id": first_oid,
        "delivered_count": courier["delivered_count"],
        "capacity": courier["capacity"],
        "order_ids": list(courier["order_ids"]),
        "route": _stops_view(route),
        "shift": None if shift is None else {"start": shift["start"], "end": shift["end"]},
        "offline": courier["offline"],
    }


def on_shift(courier, t):
    """J3: start <= t < end; a courier without a shift is on shift all day."""
    shift = courier["shift"]
    return shift is None or shift["start"] <= t < shift["end"]


def eligible(courier, request_at, at):
    """K1 and L7: a courier may be dispatched to in a response made at T = `at` to a request whose
    at is `request_at` iff it is not offline and on shift at both: start <= request_at and T <
    end."""
    if courier["offline"]:
        return False
    shift = courier["shift"]
    return shift is None or (shift["start"] <= request_at and at < shift["end"])


def on_board(order):
    """L6: an order is on board from its first pickup, either one, until it is delivered."""
    return order["delivered_at"] is None and (order["picked_up_at"] is not None
                                              or order["second_picked_up_at"] is not None)


def order_stops(order):
    """The stops an order needs in all, in the engine's own append order."""
    if order["second_restaurant_id"] is None:
        return [(order["order_id"], "pickup"), (order["order_id"], "dropoff")]
    return [(order["order_id"], "pickup"), (order["order_id"], "second_pickup"), (order["order_id"], "dropoff")]


def needed_stops(order):
    """The stops a held order still needs: its unreported pickups, then its dropoff."""
    oid = order["order_id"]
    out = []
    if order["picked_up_at"] is None:
        out.append((oid, "pickup"))
    if order["second_restaurant_id"] is not None and order["second_picked_up_at"] is None:
        out.append((oid, "second_pickup"))
    out.append((oid, "dropoff"))
    return out


def status_of(order, dispatched):
    """The status that follows from an order's fields (L2, L5, L6); `dispatched`: it is held."""
    if order["cancelled_at"] is not None:
        return "cancelled"
    if order["delivered_at"] is not None:
        return "delivered"
    first = order["picked_up_at"] is not None
    second = order["second_restaurant_id"] is None or order["second_picked_up_at"] is not None
    if first and second:
        return "picked_up"
    if dispatched or first or order["second_picked_up_at"] is not None:
        return "dispatched"
    return "placed"


def _policy_name(explicit):
    if explicit:
        return explicit
    return os.environ.get(POLICY_ENV) or DEFAULT_POLICY


def _legacy_seed(seed):
    """J7: a stage-1 or stage-2 day has no traffic table and no shifts."""
    seed = copy.deepcopy(seed)
    seed.pop("traffic", None)
    for c in seed["couriers"]:
        c.pop("shift", None)
    return seed


class Engine:
    """See the module docstring. `seed` is the validated POST /_test/reset body."""

    def __init__(self, seed, policy=None):
        self._load_seed(seed)
        self._max_at = 0
        self.orders = {}            # order_id -> stored order (the order object without eta)
        self._order_seq = []        # order ids sorted by (placed_at, order_id)
        self._undispatched = {}     # order_id -> True, accepted, placed (not dispatched, not cancelled)
        self._history = {}          # order_id -> [[courier_id, dispatched_at, returned_at|None]] (L5)
        self._ledger = []           # §9 entries in the order delivered reports were accepted
        self._ledger_pos = {}       # order_id -> index in _ledger
        self._pay = {}              # order_id -> agorot of shared travel so far, orders on board
        self._next_id = 1
        self._totals = [0, 0, 0]    # restaurants (both parts), courier, platform
        self._net_dispatches = 0    # rule-4 safety-net dispatches (see _settle)
        self.policy = make_policy(_policy_name(policy), self)

    # ------------------------------------------------------------------ setup

    def _load_seed(self, seed):
        self._seed = copy.deepcopy(seed)
        self.traffic = Traffic(seed.get("traffic"))
        self.rate = self.traffic.rate
        self.restaurants = {}
        for r in seed["restaurants"]:
            self.restaurants[r["restaurant_id"]] = {
                "location": {"x": r["location"]["x"], "y": r["location"]["y"]},
                "prep_seconds": r["prep_seconds"],
            }
        self.couriers = {}
        for c in seed["couriers"]:
            capacity = c.get("capacity", 1)
            if type(capacity) is not int or not CAPACITY_MIN <= capacity <= CAPACITY_MAX:
                raise ValueError(f"courier {c['courier_id']!r} has an invalid capacity")
            shift = c.get("shift")
            if shift is not None:
                start, end = shift["start"], shift["end"]
                if type(start) is not int or type(end) is not int or not 0 <= start < end:
                    raise ValueError(f"courier {c['courier_id']!r} has an invalid shift")
                shift = {"start": start, "end": end}
            self.couriers[c["courier_id"]] = {
                "courier_id": c["courier_id"],
                "location": {"x": c["location"]["x"], "y": c["location"]["y"]},
                "delivered_count": 0,
                "capacity": capacity,
                "shift": shift,
                "offline": False,
                "order_ids": [],        # held orders, in dispatch order
                "route": [],            # [(order_id, action), ...]
                "departed_at": None,    # T of the response that set it out, while on its way
                "last_report_at": None,  # at of its previous accepted report (J5)
                "undo": None,           # the undo record of its last accepted stop report (L4)
            }
        self.courier_ids = sorted(self.couriers)
        self.customer_ids = sorted(c["customer_id"] for c in seed["customers"])

    @property
    def max_at(self):
        return self._max_at

    def on_shift(self, courier_id, t):
        return on_shift(self.couriers[courier_id], t)

    def eligible(self, courier_id, request_at, at):
        return eligible(self.couriers[courier_id], request_at, at)

    def _new_order_id(self):
        return f"{ORDER_ID_PREFIX}{self._next_id:0{ORDER_ID_WIDTH}d}"

    @staticmethod
    def _order_key(order):
        return (order["placed_at"], order["order_id"])

    def stop_location(self, order_id, action):
        """Where a stop is: the order's restaurant for a pickup, its second restaurant for a
        second pickup, its drop-off for a dropoff."""
        order = self.orders[order_id]
        if action == "pickup":
            return self.restaurants[order["restaurant_id"]]["location"]
        if action == "second_pickup":
            return self.restaurants[order["second_restaurant_id"]]["location"]
        return order["dropoff"]

    def stop_ready(self, order_id, action):
        """The time a pickup stop's food is ready (None for a dropoff)."""
        order = self.orders[order_id]
        if action == "pickup":
            return order["ready_at"]
        if action == "second_pickup":
            return order["second_ready_at"]
        return None

    def promise(self, restaurant_id, dropoff, ready_at, second_restaurant_id=None, second_ready_at=None):
        """J1: promised_by = ready_at + rate(ready_at) × blocks(restaurant, drop-off) + 900. L6, two
        restaurants: with ready = max(ready_at, second_ready_at), ready + rate(ready) ×
        (blocks(restaurant, second restaurant) + blocks(second restaurant, drop-off)) + 900."""
        rloc = self.restaurants[restaurant_id]["location"]
        if second_restaurant_id is None:
            return ready_at + self.rate(ready_at) * blocks(rloc, dropoff) + PROMISE_SLACK
        r2 = self.restaurants[second_restaurant_id]["location"]
        ready = max(ready_at, second_ready_at)
        rate = self.rate(ready)
        return ready + rate * blocks(rloc, r2) + rate * blocks(r2, dropoff) + PROMISE_SLACK

    # ------------------------------------------------------------------ mutations

    def place_order(self, customer_id, restaurant_id, dropoff, price, at, scheduled_for=None,
                    second_restaurant_id=None):
        """POST /orders. 201 {"order", "dispatches", "routes"} or 409 stale_time / no_capacity.

        scheduled_for (J4): None, or an int >= at + prep_seconds of the first restaurant; then
        ready_at = second_ready_at = scheduled_for. second_restaurant_id (L6): None, or a known
        restaurant other than restaurant_id.
        """
        if restaurant_id not in self.restaurants:
            # The caller validates this (§4); kept as a guard, ahead of stale_time like a body check.
            return _error(422, "validation_failed", "unknown restaurant_id")
        if second_restaurant_id is not None and (type(second_restaurant_id) is not str
                                                 or second_restaurant_id not in self.restaurants
                                                 or second_restaurant_id == restaurant_id):
            # The caller validates this (L6); kept as a guard, ahead of stale_time like a body check.
            return _error(422, "validation_failed", "invalid second_restaurant_id")
        restaurant = self.restaurants[restaurant_id]
        if scheduled_for is not None and (type(scheduled_for) is not int
                                          or scheduled_for < at + restaurant["prep_seconds"]):
            # The caller validates this (J4); kept as a guard, ahead of stale_time like a body check.
            return _error(422, "validation_failed", "scheduled_for is earlier than at + prep_seconds")
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        ready_at = at + restaurant["prep_seconds"] if scheduled_for is None else scheduled_for
        second_ready_at = None
        if second_restaurant_id is not None:
            second_ready_at = (at + self.restaurants[second_restaurant_id]["prep_seconds"]
                               if scheduled_for is None else scheduled_for)
        order = {
            "order_id": self._new_order_id(),
            "customer_id": customer_id,
            "restaurant_id": restaurant_id,
            "dropoff": {"x": dropoff["x"], "y": dropoff["y"]},
            "price": price,
            "status": "placed",
            "placed_at": at,
            "ready_at": ready_at,
            "promised_by": self.promise(restaurant_id, dropoff, ready_at, second_restaurant_id, second_ready_at),
            "courier_id": None,
            "dispatched_at": None,
            "picked_up_at": None,
            "delivered_at": None,
            "scheduled_for": scheduled_for,
            "cancelled_at": None,
            "second_restaurant_id": second_restaurant_id,
            "second_ready_at": second_ready_at,
            "second_picked_up_at": None,
        }
        # The policy decides before anything is recorded; a refusal consumes nothing.
        if not self.policy.place(order, at):
            return _error(409, "no_capacity", "the order cannot be delivered")
        self._next_id += 1
        oid = order["order_id"]
        self.orders[oid] = order
        seq = self._order_seq
        if not seq or self._order_key(self.orders[seq[-1]]) < self._order_key(order):
            seq.append(oid)
        else:  # only reachable past ORDER_ID_WIDTH digits
            seq.insert(bisect_right(seq, self._order_key(order), key=lambda o: self._order_key(self.orders[o])), oid)
        self._undispatched[oid] = True
        self._max_at = at
        dispatches, routes = self._settle(at, None, at)
        return 201, {"order": self._view(order), "dispatches": dispatches, "routes": routes}

    def cancel_order(self, order_id, at):
        """POST /orders/{id}/cancel (L1). 200 {"order", "dispatches", "routes"}, or 409 stale_time
        (a cancel is never late) / too_late (the order is not placed). The caller has checked that
        the order exists and is the customer's own."""
        order = self.orders.get(order_id)
        if order is None:
            # The caller checks this (404, L1); kept as a guard, in the same place in the order.
            return _error(404, "not_found", "unknown order")
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        if order["status"] != "placed":
            return _error(409, "too_late", f"the order is {order['status']}")
        order["status"] = "cancelled"
        order["cancelled_at"] = at
        del self._undispatched[order_id]
        self.policy.cancelled(order_id)
        self._max_at = at
        dispatches, routes = self._settle(at, None, at)
        return 200, {"order": self._view(order), "dispatches": dispatches, "routes": routes}

    def report(self, courier_id, event, order_id, at):
        """POST /couriers/{id}/reports. 200 {"courier", "dispatches", "routes"} or 409.

        Stop reports (picked_up, second_picked_up, delivered): stale_time (J5, K3) if at is below
        the at of this courier's previous accepted report, or, for a pickup event, below the
        order's dispatched_at. A stop report below the highest accepted at is otherwise accepted
        and takes effect at its own at. Then, in the spec's order: the courier does not hold the
        order (wrong_order), the event's stop is not the first stop of its route (wrong_state),
        a pickup before that restaurant's ready time (not_ready).

        offline (L3) and undo (L4): stale_time if at is below the highest accepted at; then
        offline: wrong_state if the courier is offline already; undo: wrong_state if the courier
        has no undo record (its last accepted report is not a stop report), wrong_order if
        order_id is not that report's order.
        """
        if courier_id not in self.couriers:
            # The caller checks path ids (§4); kept as a guard, in the same place in the order.
            return _error(404, "not_found", "unknown courier")
        if event not in REPORT_EVENTS or (event == "offline") != (order_id is None):
            # The caller validates this (§4, L3, L4); kept as a guard, ahead of stale_time.
            return _error(422, "validation_failed", "invalid report body")
        if event == "offline":
            return self._offline(courier_id, at)
        if event == "undo":
            return self._undo(courier_id, order_id, at)
        courier = self.couriers[courier_id]
        last = courier["last_report_at"]
        if last is not None and at < last:
            return _error(409, "stale_time", f"at {at} is lower than this courier's previous report at {last}")
        action = STOP_EVENTS[event]
        order = self.orders.get(order_id)
        if (action in PICKUP_ACTIONS and order is not None and order["dispatched_at"] is not None
                and at < order["dispatched_at"]):
            return _error(409, "stale_time", f"at {at} is lower than the order's dispatched_at {order['dispatched_at']}")
        if order_id not in courier["order_ids"]:
            return _error(409, "wrong_order", "the courier does not hold this order")
        route = courier["route"]
        if not route or route[0] != (order_id, action):
            return _error(409, "wrong_state", "this stop is not the first stop of the courier's route")
        ready = self.stop_ready(order_id, action)
        if ready is not None and at < ready:
            return _error(409, "not_ready", f"the order is ready there at {ready}")

        # The undo record (L4): what this report changes, so an undo can put it back.
        record = {
            "order_id": order_id,
            "action": action,
            "location": dict(courier["location"]),
            "departed_at": courier["departed_at"],
            "pay": [],              # [[order_id, share]] added to the orders on board
            "boarded": False,       # this pickup put the order on board (its pay started at 0)
            "index": None,          # a delivered order's place in order_ids
            "delivered_pay": None,  # a delivered order's pay, before the split
            "dispatched": [],       # orders dispatched to the courier in this response or since
        }
        # Shared travel: the leg from where the courier left to this stop is split between the
        # orders on board when it left (L6: from the first pickup until delivery).
        stop_loc = self.stop_location(order_id, action)
        board = [o for o in courier["order_ids"] if on_board(self.orders[o])]
        if board:
            share = leg_share(blocks(courier["location"], stop_loc), len(board))
            for o in board:
                self._pay[o] += share
                record["pay"].append([o, share])
        courier["location"] = {"x": stop_loc["x"], "y": stop_loc["y"]}
        courier["last_report_at"] = at
        route.pop(0)
        courier["departed_at"] = None   # it has arrived and has not left yet
        if action in PICKUP_ACTIONS:
            if not on_board(order):
                self._pay[order_id] = 0
                record["boarded"] = True
            order["picked_up_at" if action == "pickup" else "second_picked_up_at"] = at
            order["status"] = status_of(order, True)
        else:
            order["delivered_at"] = at
            order["status"] = "delivered"
            record["index"] = courier["order_ids"].index(order_id)
            courier["order_ids"].remove(order_id)
            courier["delivered_count"] += 1
            price = order["price"]
            pay = self._pay.pop(order_id)
            record["delivered_pay"] = pay
            two = order["second_restaurant_id"] is not None
            r_part, r2_part, c_part, p_part = split_price2(price, pay, two)
            self._ledger_pos[order_id] = len(self._ledger)
            self._ledger.append({
                "order_id": order_id,
                "courier_id": courier_id,
                "restaurant_id": order["restaurant_id"],
                "price": price,
                "restaurant": r_part,
                "courier": c_part,
                "platform": p_part,
                "second_restaurant_id": order["second_restaurant_id"],
                "second_restaurant": r2_part,
            })
            self._totals[0] += r_part + r2_part
            self._totals[1] += c_part
            self._totals[2] += p_part
        courier["undo"] = record
        self.policy.reported(courier_id, order_id, action)
        if at > self._max_at:
            self._max_at = at   # a late report leaves the highest accepted at where it was
        dispatches, routes = self._settle(self._max_at, courier_id, at)
        return 200, {"courier": _courier_view(courier), "dispatches": dispatches, "routes": routes}

    def _return(self, courier, order_id, at):
        """An order the courier holds with no pickup reported goes back to placed (L3, L4)."""
        order = self.orders[order_id]
        order["status"] = "placed"
        order["courier_id"] = None
        order["dispatched_at"] = None
        courier["order_ids"].remove(order_id)
        courier["route"] = [s for s in courier["route"] if s[0] != order_id]
        self._history[order_id][-1][2] = at
        self._undispatched[order_id] = True

    def _offline(self, courier_id, at):
        """L3: the courier stops taking work for the rest of the day."""
        courier = self.couriers[courier_id]
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        if courier["offline"]:
            return _error(409, "wrong_state", "the courier is offline already")
        courier["offline"] = True
        courier["undo"] = None
        courier["last_report_at"] = at
        returned = [o for o in courier["order_ids"] if not on_board(self.orders[o])]
        for oid in returned:
            self._return(courier, oid, at)
        courier["departed_at"] = None   # it leaves its location at T; its stops may be reordered
        self._max_at = at
        self.policy.went_offline(courier_id, returned, at)
        dispatches, routes = self._settle(at, courier_id, at)
        return 200, {"courier": _courier_view(courier), "dispatches": dispatches, "routes": routes}

    def _undo(self, courier_id, order_id, at):
        """L4: take back the courier's last accepted stop report."""
        courier = self.couriers[courier_id]
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        record = courier["undo"]
        if record is None:
            return _error(409, "wrong_state", "the courier's last accepted report is not a stop report")
        if order_id != record["order_id"]:
            return _error(409, "wrong_order", "that report was not about this order")
        action = record["action"]
        order = self.orders[order_id]
        # Every order dispatched to the courier in that report's response or since goes back.
        returned = [o for o in record["dispatched"]
                    if o in courier["order_ids"] and not on_board(self.orders[o])]
        for oid in returned:
            self._return(courier, oid, at)
        if action == "dropoff":
            courier["order_ids"].insert(record["index"], order_id)
            courier["delivered_count"] -= 1
            order["delivered_at"] = None
            pos = self._ledger_pos.pop(order_id)
            entry = self._ledger.pop(pos)
            for oid in [e["order_id"] for e in self._ledger[pos:]]:
                self._ledger_pos[oid] -= 1
            self._totals[0] -= entry["restaurant"] + entry["second_restaurant"]
            self._totals[1] -= entry["courier"]
            self._totals[2] -= entry["platform"]
            self._pay[order_id] = record["delivered_pay"]
        else:
            order["picked_up_at" if action == "pickup" else "second_picked_up_at"] = None
        for oid, share in record["pay"]:
            self._pay[oid] -= share
        if record["boarded"]:
            del self._pay[order_id]
        order["status"] = status_of(order, True)
        courier["location"] = dict(record["location"])
        courier["route"].insert(0, (order_id, action))
        courier["departed_at"] = at     # on its way to the stop again, from where it was
        courier["undo"] = None
        courier["last_report_at"] = at
        self._max_at = at
        self.policy.undone(courier_id, order_id, action, returned, at)
        dispatches, routes = self._settle(at, courier_id, at)
        return 200, {"courier": _courier_view(courier), "dispatches": dispatches, "routes": routes}

    def tick(self, at):
        """POST /ticks. 200 {"dispatches", "routes"} or 409 stale_time."""
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        self._max_at = at
        dispatches, routes = self._settle(at, None, at)
        return 200, {"dispatches": dispatches, "routes": routes}

    def _dispatch(self, courier_id, order_id, at, request_at):
        """Invariants 1-3, J3, K1 and L7: a placed order to a courier that is not offline, on shift
        at both the request's at and T, holding fewer orders than its capacity. The order's stops
        go to the end of the courier's route (pickup, second pickup, dropoff); dispatched_at is T."""
        courier = self.couriers.get(courier_id)
        if (courier is None or order_id not in self._undispatched
                or len(courier["order_ids"]) >= courier["capacity"]
                or not eligible(courier, request_at, at)):
            # A policy bug; never answer with a dispatch that breaks §1 rules 1-3, J3, K1 or L7.
            raise RuntimeError(f"invalid dispatch {courier_id} -> {order_id}")
        del self._undispatched[order_id]
        order = self.orders[order_id]
        order["status"] = "dispatched"
        order["courier_id"] = courier_id
        order["dispatched_at"] = at
        self._history.setdefault(order_id, []).append([courier_id, at, None])
        courier["order_ids"].append(order_id)
        courier["route"].extend(order_stops(order))
        if courier["undo"] is not None:
            courier["undo"]["dispatched"].append(order_id)
        return {"courier_id": courier_id, "order_id": order_id}

    def check_route(self, courier, route):
        """True when `route` holds exactly the stops the courier's held orders still need, each
        order's dropoff after its unreported pickups (in either order)."""
        held = courier["order_ids"]
        need = {}
        for oid in held:
            for stop in needed_stops(self.orders[oid]):
                need[stop] = True
        if len(route) != len(need):
            return False
        seen = {}
        for stop in route:
            if type(stop) is not tuple or len(stop) != 2 or stop not in need or stop in seen:
                return False
            oid, action = stop
            if action == "dropoff" and ((oid, "pickup") in need and (oid, "pickup") not in seen
                                        or (oid, "second_pickup") in need and (oid, "second_pickup") not in seen):
                return False
            seen[stop] = True
        return True

    def _settle(self, at, reporter, request_at):
        """Run after every successful mutation, at T (`at`): the policy's dispatches and routes,
        then the rule-4 net. Returns (dispatches, routes) for the response body.

        Routes (contract I2): one item for every courier whose route this response changed
        (dispatched to, reordered, or the reporter, whose report changed its route), with its
        full route after the response, in courier_id order.

        Rule 4 (§1, J3, K1, L8): no response leaves an eligible courier (not offline, on shift at
        both the request's at and T) idle (holding no order) while a placed order has promised_by
        < T. The net dispatches such orders, oldest promised_by first (then order_id), each to
        the lowest courier_id among those couriers (L8), and takes them out of the policy's plans
        (contract I7). It is counted so the measurement can see it. The net is not bound by the
        1,800 s dispatch window (K7).

        A courier given a route here that was not on its way sets out now: departed_at = T, from
        its location.
        """
        couriers = self.couriers
        touched = {}
        if reporter is not None:
            touched[reporter] = True
        planned, new_routes = self.policy.dispatch(at, reporter, request_at)
        dispatches = []
        for cid, oid in planned:
            dispatches.append(self._dispatch(cid, oid, at, request_at))
            touched[cid] = True
        for cid, stops in new_routes.items():
            courier = couriers.get(cid)
            route = [tuple(s) for s in stops] if courier is not None else None
            if courier is None or not self.check_route(courier, route):
                raise RuntimeError(f"invalid route for {cid}: {stops!r}")
            if courier["departed_at"] is not None and route[0] != courier["route"][0]:
                # On its way: a new route keeps its next stop (contract I3, L4).
                raise RuntimeError(f"route for {cid} moves the next stop of a courier on its way")
            if route != courier["route"]:
                courier["route"] = route
                touched[cid] = True

        overdue = [oid for oid in self._undispatched if self.orders[oid]["promised_by"] < at]
        if overdue:
            idle = [cid for cid in self.courier_ids
                    if not couriers[cid]["order_ids"] and eligible(couriers[cid], request_at, at)]
            overdue.sort(key=lambda oid: (self.orders[oid]["promised_by"], oid))
            for oid in overdue:
                if not idle:
                    break
                cid = idle.pop(0)   # L8: the lowest courier_id
                self.policy.forget(oid)
                dispatches.append(self._dispatch(cid, oid, at, request_at))
                self.policy.net_assigned(cid, oid)
                touched[cid] = True
                self._net_dispatches += 1

        routes = []
        for cid in sorted(touched):
            courier = couriers[cid]
            if not courier["route"]:
                courier["departed_at"] = None
            elif courier["departed_at"] is None:
                courier["departed_at"] = at   # it leaves now (T), from its location
            routes.append({"courier_id": cid, "stops": _stops_view(courier["route"])})
        return dispatches, routes

    # ------------------------------------------------------------------ delivery estimates

    def route_etas(self, courier_id):
        """J6: {order_id: eta} for the dropoffs of the courier's route, replayed from its
        departure state: arrive = depart + rate(depart) × blocks; made = max(arrive, max_at, and
        that restaurant's ready time at a pickup, L6); it leaves the next stop when it has made
        one."""
        c = self.couriers[courier_id]
        route = c["route"]
        out = {}
        if not route:
            return out
        t = c["departed_at"]
        if t is None:   # only between a report and its _settle; reads never see it
            t = self._max_at
        loc = c["location"]
        x, y = loc["x"], loc["y"]
        floor = self._max_at
        rate = self.rate
        for oid, action in route:
            s = self.stop_location(oid, action)
            t += rate(t) * (abs(x - s["x"]) + abs(y - s["y"]))
            if t < floor:
                t = floor
            if action == "dropoff":
                out[oid] = t
            else:
                ready = self.stop_ready(oid, action)
                if t < ready:
                    t = ready
            x, y = s["x"], s["y"]
        return out

    def eta(self, order_id):
        """J6: the order's eta now, or None unless it is dispatched or picked up."""
        order = self.orders[order_id]
        if order["status"] not in ("dispatched", "picked_up"):
            return None
        return self.route_etas(order["courier_id"])[order_id]

    def _view(self, order, cache=None):
        """The current order object with its eta; `cache` keeps route_etas within one read."""
        if order["status"] not in ("dispatched", "picked_up"):
            return _order_view(order)
        cid = order["courier_id"]
        if cache is None:
            etas = self.route_etas(cid)
        else:
            etas = cache.get(cid)
            if etas is None:
                etas = cache[cid] = self.route_etas(cid)
        return _order_view(order, etas[order["order_id"]])

    # ------------------------------------------------------------------ reads

    def get_order(self, order_id, as_of=None):
        """The order, or None when it is unknown. With as_of, the order as it stood then: None
        when it was placed later; event fields recorded later are null; courier_id and
        dispatched_at come from the dispatch interval holding as_of (L5), else null; status
        follows from those fields; eta is null (J6)."""
        order = self.orders.get(order_id)
        if order is None:
            return None
        if as_of is None:
            return self._view(order)
        return self._order_as_of(order, as_of)

    def _order_as_of(self, order, as_of):
        if order["placed_at"] > as_of:
            return None
        out = _order_view(order)
        for name in ("picked_up_at", "second_picked_up_at", "delivered_at", "cancelled_at"):
            if out[name] is not None and out[name] > as_of:
                out[name] = None
        out["courier_id"] = None
        out["dispatched_at"] = None
        for cid, d_at, r_at in self._history.get(order["order_id"], ()):
            if d_at <= as_of and (r_at is None or as_of < r_at):
                out["courier_id"] = cid
                out["dispatched_at"] = d_at
                break
        out["status"] = status_of(out, out["dispatched_at"] is not None)
        return out

    def order_owner(self, order_id):
        order = self.orders.get(order_id)
        return None if order is None else order["customer_id"]

    def get_courier(self, courier_id):
        courier = self.couriers.get(courier_id)
        return None if courier is None else _courier_view(courier)

    def list_couriers(self):
        """GET /couriers: every courier's record, in courier_id order."""
        return {"couriers": [_courier_view(self.couriers[cid]) for cid in self.courier_ids]}

    def list_orders(self, status=None, limit=50, after=None):
        """{"orders", "has_more"} in (placed_at, order_id) order; None when `after` is unknown."""
        seq = self._order_seq
        start = 0
        if after is not None:
            anchor = self.orders.get(after)
            if anchor is None:
                return None
            start = bisect_right(seq, self._order_key(anchor), key=lambda o: self._order_key(self.orders[o]))
        out = []
        has_more = False
        cache = {}
        for i in range(start, len(seq)):
            order = self.orders[seq[i]]
            if status is not None and order["status"] != status:
                continue
            if len(out) == limit:
                has_more = True
                break
            out.append(self._view(order, cache))
        return {"orders": out, "has_more": has_more}

    def ledger(self, limit=50, after=None):
        """{"entries", "has_more"} in the order delivered reports were accepted (an undone
        delivery's entry is removed, L4); None when `after` is not in the ledger."""
        start = 0
        if after is not None:
            pos = self._ledger_pos.get(after)
            if pos is None:
                return None
            start = pos + 1
        entries = [dict(e) for e in self._ledger[start:start + limit]]
        return {"entries": entries, "has_more": start + limit < len(self._ledger)}

    @staticmethod
    def _value_as_of(order, as_of):
        """§9 value of one accepted order as of `as_of`, or None when it has none: a cancelled
        order (by then) is worth 0 (L2); a late report's delivered_at counts from its own at (J5)."""
        cancelled_at = order["cancelled_at"]
        if cancelled_at is not None and cancelled_at <= as_of:
            return None
        delivered_at = order["delivered_at"]
        if delivered_at is not None and delivered_at <= as_of:
            return late_value(order["price"], delivered_at - order["promised_by"])
        if as_of > order["promised_by"] + LATE_LIMIT:
            return penalty(order["price"])
        return None

    def order_value(self, order):
        """§9 value of one accepted order as of max_at, or None when it has none yet."""
        return self._value_as_of(order, self._max_at)

    def summary(self, as_of=None):
        """GET /summary. With as_of: at = as_of, accepted counts the orders placed by then,
        cancelled those cancelled by then, delivered and the totals the orders delivered by then,
        and the value is worked out as of as_of (contract I4, L2)."""
        if as_of is None:
            value = 0
            cancelled = 0
            for order in self.orders.values():
                if order["cancelled_at"] is not None:
                    cancelled += 1
                v = self._value_as_of(order, self._max_at)
                if v is not None:
                    value += v
            return {
                "at": self._max_at,
                "accepted": len(self.orders),
                "delivered": len(self._ledger),
                "cancelled": cancelled,
                "value": value,
                "restaurant_total": self._totals[0],
                "courier_total": self._totals[1],
                "platform_total": self._totals[2],
            }
        accepted = 0
        cancelled = 0
        value = 0
        for oid in self._order_seq:
            order = self.orders[oid]
            if order["placed_at"] > as_of:
                break   # _order_seq is in placed_at order (placement never goes back in time)
            accepted += 1
            if order["cancelled_at"] is not None and order["cancelled_at"] <= as_of:
                cancelled += 1
            v = self._value_as_of(order, as_of)
            if v is not None:
                value += v
        delivered = 0
        totals = [0, 0, 0]
        for e in self._ledger:
            # Late reports: the ledger is in acceptance order, not delivered_at order (J5).
            if self.orders[e["order_id"]]["delivered_at"] > as_of:
                continue
            delivered += 1
            totals[0] += e["restaurant"] + e["second_restaurant"]
            totals[1] += e["courier"]
            totals[2] += e["platform"]
        return {
            "at": as_of,
            "accepted": accepted,
            "delivered": delivered,
            "cancelled": cancelled,
            "value": value,
            "restaurant_total": totals[0],
            "courier_total": totals[1],
            "platform_total": totals[2],
        }

    def stats(self):
        """Engine-only diagnostics for the measurement; not part of any API response."""
        return {"policy": self.policy.name, "net_dispatches": self._net_dispatches}

    # ------------------------------------------------------------------ state

    def to_state(self):
        couriers = []
        for cid in self.courier_ids:
            c = self.couriers[cid]
            couriers.append({
                "courier_id": cid,
                "location": dict(c["location"]),
                "delivered_count": c["delivered_count"],
                "order_ids": list(c["order_ids"]),
                "route": [[oid, action] for oid, action in c["route"]],
                "departed_at": c["departed_at"],
                "offline": c["offline"],
                "last_report_at": c["last_report_at"],
                "undo": copy.deepcopy(c["undo"]),
            })
        return {
            "version": STATE_VERSION,
            "seed": copy.deepcopy(self._seed),
            "max_at": self._max_at,
            "next_id": self._next_id,
            "orders": [_order_record(self.orders[oid]) for oid in self._order_seq],
            "history": [[oid, [list(i) for i in self._history[oid]]]
                        for oid in self._order_seq if oid in self._history],
            "couriers": couriers,
            "pay": [[oid, self._pay[oid]] for oid in sorted(self._pay)],
            "ledger": [dict(e) for e in self._ledger],
            "net_dispatches": self._net_dispatches,
            "policy": {"name": self.policy.name, "state": self.policy.to_state()},
        }

    @classmethod
    def from_state(cls, state, policy=None):
        """Rebuild an engine from to_state() (version 4), or convert a stage-3 (version 3),
        stage-2 (version 2) or stage-1 (version 1) engine state (J7, L9). Raises ValueError on a
        document it cannot use."""
        try:
            version = state.get("version") if isinstance(state, dict) else None
            if version == STAGE1_STATE_VERSION:
                return cls._from_stage1_state(state, policy)
            if version in (STAGE2_STATE_VERSION, STAGE3_STATE_VERSION, STATE_VERSION):
                return cls._from_state(state)
            raise ValueError("invalid engine state: unknown version")
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise ValueError(f"invalid engine state: {exc!r}") from exc

    @classmethod
    def _load_common(cls, state, version):
        """Seed, clock, orders, dispatch history and ledger: the parts every state version
        shares. An older state (version < 4) has no cancelled order, no second restaurant and no
        dispatch history beyond each order's current dispatch (L9); a stage-1 or stage-2 state's
        orders are not scheduled and its day has no traffic and no shifts (J7)."""
        legacy = version <= STAGE2_STATE_VERSION
        engine = cls.__new__(cls)
        engine._load_seed(_legacy_seed(state["seed"]) if legacy else state["seed"])
        engine._max_at = int(state["max_at"])
        engine._next_id = int(state["next_id"])
        engine.orders = {}
        engine._order_seq = []
        engine._undispatched = {}
        for o in state["orders"]:
            order = _order_record(o)
            order.pop("eta", None)
            if legacy:
                order.pop("scheduled_for", None)
            order.setdefault("scheduled_for", None)
            if version < STATE_VERSION:
                for name in STAGE4_ORDER_FIELDS:
                    order.pop(name, None)
            for name in STAGE4_ORDER_FIELDS:
                order.setdefault(name, None)
            if order["status"] not in ORDER_STATUSES or order["order_id"] in engine.orders:
                raise ValueError("invalid engine state: bad order")
            engine.orders[order["order_id"]] = order
            engine._order_seq.append(order["order_id"])
            if order["status"] == "placed":
                engine._undispatched[order["order_id"]] = True
        engine._order_seq.sort(key=lambda o: cls._order_key(engine.orders[o]))
        if sorted(c["courier_id"] for c in state["couriers"]) != engine.courier_ids:
            raise ValueError("invalid engine state: couriers do not match the seed")
        engine._history = {}
        if version == STATE_VERSION:
            for oid, intervals in state["history"]:
                if oid not in engine.orders:
                    raise ValueError("invalid engine state: history of an unknown order")
                engine._history[oid] = [[str(c), int(d), None if r is None else int(r)] for c, d, r in intervals]
        else:
            for oid in engine._order_seq:
                order = engine.orders[oid]
                if order["courier_id"] is not None and order["dispatched_at"] is not None:
                    engine._history[oid] = [[order["courier_id"], int(order["dispatched_at"]), None]]
        engine._ledger = []
        for e in state["ledger"]:
            entry = dict(e)
            if version < STATE_VERSION:
                entry["second_restaurant_id"] = None
                entry["second_restaurant"] = 0
            engine._ledger.append(entry)
        engine._ledger_pos = {e["order_id"]: i for i, e in enumerate(engine._ledger)}
        engine._totals = [0, 0, 0]
        for e in engine._ledger:
            engine._totals[0] += e["restaurant"] + e["second_restaurant"]
            engine._totals[1] += e["courier"]
            engine._totals[2] += e["platform"]
        engine._net_dispatches = int(state.get("net_dispatches", 0))
        engine._pay = {}
        # J5: a courier's previous accepted report is its latest stop; every report sets its at
        # on an order the courier was dispatched (no order changes courier before stage 4).
        for order in engine.orders.values():
            cid = order["courier_id"]
            if cid is None:
                continue
            courier = engine.couriers.get(cid)
            if courier is None:
                raise ValueError("invalid engine state: an order names an unknown courier")
            for name in ("picked_up_at", "second_picked_up_at", "delivered_at"):
                t = order[name]
                if t is not None and (courier["last_report_at"] is None or t > courier["last_report_at"]):
                    courier["last_report_at"] = int(t)
        return engine

    def _check_holdings(self):
        """Every dispatched or picked-up order is held by its courier and nothing else is held."""
        holder = {}
        for cid in self.courier_ids:
            c = self.couriers[cid]
            if len(c["order_ids"]) > c["capacity"]:
                raise ValueError("invalid engine state: a courier holds more than its capacity")
            for oid in c["order_ids"]:
                order = self.orders.get(oid)
                if (order is None or oid in holder or order["courier_id"] != cid
                        or order["status"] not in ("dispatched", "picked_up")):
                    raise ValueError("invalid engine state: bad holding")
                holder[oid] = cid
            if not self.check_route(c, c["route"]):
                raise ValueError("invalid engine state: bad route")
            if (c["departed_at"] is None) != (not c["route"]):
                raise ValueError("invalid engine state: bad departure")
        for oid, order in self.orders.items():
            if order["status"] in ("dispatched", "picked_up") and oid not in holder:
                raise ValueError("invalid engine state: an order is held by nobody")

    @classmethod
    def _from_state(cls, state):
        """Version 4, or a stage-3 (version 3) or stage-2 (version 2) state: its plans and
        on-its-way state carry over; nothing is cancelled, no order has a second restaurant, no
        courier is offline and no report can be undone (L9); a stage-2 state also has no
        scheduled order, no shift and a block takes 20 s all day (J7)."""
        version = state["version"]
        engine = cls._load_common(state, version)
        for c in state["couriers"]:
            courier = engine.couriers[c["courier_id"]]
            courier["location"] = {"x": int(c["location"]["x"]), "y": int(c["location"]["y"])}
            courier["delivered_count"] = int(c["delivered_count"])
            courier["order_ids"] = [str(oid) for oid in c["order_ids"]]
            courier["route"] = [(str(oid), str(action)) for oid, action in c["route"]]
            courier["departed_at"] = None if c["departed_at"] is None else int(c["departed_at"])
            if version == STATE_VERSION:
                courier["offline"] = bool(c["offline"])
                courier["last_report_at"] = None if c["last_report_at"] is None else int(c["last_report_at"])
                courier["undo"] = copy.deepcopy(c["undo"])
        engine._check_holdings()
        for oid, pay in state["pay"]:
            order = engine.orders.get(oid)
            if order is None or not on_board(order):
                raise ValueError("invalid engine state: pay for an order not on board")
            engine._pay[oid] = int(pay)
        for oid, order in engine.orders.items():
            if on_board(order) and oid not in engine._pay:
                raise ValueError("invalid engine state: an order on board has no pay")
        name = state["policy"]["name"]
        if version < STATE_VERSION and name not in POLICIES:
            # An earlier stage's policy that stage 4 does not have (stage 3's replan-scheduled):
            # its plans load under the stage-4 default (ENGINE.md, "State and upgrades").
            name = DEFAULT_POLICY
        engine.policy = make_policy(name, engine)
        engine.policy.load_state(state["policy"]["state"])
        return engine

    @classmethod
    def _from_stage1_state(cls, state, policy):
        """Contract I5 then J7: a stage-1 engine state continues through the stage-2 conversion.

        Every courier has capacity 1. A to_pickup courier holds its order with the route
        [pickup, dropoff] and is on its way since the order's dispatched_at; a to_dropoff courier
        holds it with [dropoff], on its way since picked_up_at from the restaurant (its stage-1
        location). The ledger is kept. The stage-1 policy queues become plan tails, in queue
        order, for the policy (DISPATCH_POLICY, or the default)."""
        engine = cls._load_common(state, STAGE1_STATE_VERSION)
        for c in engine.couriers.values():
            if c["capacity"] != 1:
                raise ValueError("invalid engine state: a stage-1 courier has a capacity")
        for c in state["couriers"]:
            courier = engine.couriers[c["courier_id"]]
            courier["location"] = {"x": int(c["location"]["x"]), "y": int(c["location"]["y"])}
            courier["delivered_count"] = int(c["delivered_count"])
            status, oid = c["status"], c["order_id"]
            if status == "idle":
                if oid is not None:
                    raise ValueError("invalid engine state: an idle stage-1 courier has an order")
                continue
            order = engine.orders.get(oid)
            if order is None:
                raise ValueError("invalid engine state: unknown stage-1 courier order")
            courier["order_ids"] = [oid]
            if status == "to_pickup" and order["status"] == "dispatched":
                courier["route"] = [(oid, "pickup"), (oid, "dropoff")]
                courier["departed_at"] = int(order["dispatched_at"])
            elif status == "to_dropoff" and order["status"] == "picked_up":
                courier["route"] = [(oid, "dropoff")]
                courier["departed_at"] = int(order["picked_up_at"])
                engine._pay[oid] = 0
            else:
                raise ValueError("invalid engine state: stage-1 courier and order disagree")
        engine._check_holdings()
        queues = state["policy"]["state"]["queues"]
        if sorted(queues) != engine.courier_ids:
            raise ValueError("invalid engine state: stage-1 queues do not match the couriers")
        plans = {}
        for cid in engine.courier_ids:
            plan = [[oid, action] for oid, action in engine.couriers[cid]["route"]]
            for oid in queues[cid]:
                plan.append([str(oid), "pickup"])
                plan.append([str(oid), "dropoff"])
            plans[cid] = plan
        engine.policy = make_policy(_policy_name(policy), engine)
        engine.policy.load_state({"plans": plans})
        # R4: an accepted, undispatched stage-1 order in no queue is placed by the search without
        # the acceptance test (it is accepted already); one no plan can take is left to the
        # rule-4 net. Nothing is dropped.
        for oid in engine.policy.unplanned():
            engine.policy.adopt(engine.orders[oid], engine._max_at)
        return engine
