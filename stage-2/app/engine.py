"""Dispatch stage-2 domain engine: orders, couriers with capacity and routes, dispatches, shared
travel pay, the day's value, and reads of the day as it stood earlier (as_of).

Pure and deterministic: no I/O, no wall clock, no randomness, no iteration over sets. The same
state and the same call give the same result and the same state in any process, so a caller may
rebuild an engine by replaying its accepted calls.

The caller (the HTTP layer) has already done authentication, permissions, body validation
(types, ranges, unknown fields, unknown restaurant_id, the as_of range) and the idempotency
lookup. Each mutation here checks stale_time first, then the state the request needs in spec
order, then applies the change and runs the policy. A refusal changes nothing. max_at rises only
with a 200/201.

Every mutation returns (status, body); a refusal body is
{"error": {"code": ..., "message": ...}}. A 200/201 body carries "dispatches" and "routes".

Couriers (stage-2 spec, "Capacity" and "Routes"):
- A courier holds an order from its dispatch until its delivery; it holds at most `capacity`.
- Its route is the ordered list of stops it still has to make, (order_id, "pickup"|"dropoff").
- It is on its way from any response that leaves it with a non-empty route until it reports the
  route's first stop (contract I3). `departed_at` records when its current leg started: the `at`
  of the response that started it, from its `location` then (a location changes only on a
  report). While it is on its way, a new route must keep the same first stop. The response to its
  own report may reorder all of its remaining stops; `departed_at` is None meanwhile.
"""

import copy
import os
from bisect import bisect_right

from .policy import DEFAULT_POLICY, make_policy
from .rules import (LATE_LIMIT, PROMISE_SLACK, blocks, late_value, leg_share, penalty, split_price,
                    travel_seconds)

STATE_VERSION = 2
STAGE1_STATE_VERSION = 1
ORDER_STATUSES = ("placed", "dispatched", "picked_up", "delivered")
STOP_ACTIONS = ("pickup", "dropoff")
ORDER_ID_PREFIX = "o"
# Zero-padded so that string order is creation order (up to 999,999 orders between resets).
ORDER_ID_WIDTH = 6
POLICY_ENV = "DISPATCH_POLICY"
CAPACITY_MIN = 1
CAPACITY_MAX = 4


def _error(status, code, message):
    return status, {"error": {"code": code, "message": message}}


def _order_view(order):
    out = dict(order)
    out["dropoff"] = dict(order["dropoff"])
    return out


def _stops_view(route):
    return [{"order_id": oid, "action": action} for oid, action in route]


def _courier_view(courier):
    """The stage-2 courier record, in the spec's field order."""
    route = courier["route"]
    if route:
        first_oid, first_action = route[0]
        status = "to_pickup" if first_action == "pickup" else "to_dropoff"
    else:
        first_oid, status = None, "idle"
    loc = courier["location"]
    return {
        "courier_id": courier["courier_id"],
        "status": status,
        "location": {"x": loc["x"], "y": loc["y"]},
        "order_id": first_oid,
        "delivered_count": courier["delivered_count"],
        "capacity": courier["capacity"],
        "order_ids": list(courier["order_ids"]),
        "route": _stops_view(route),
    }


def _policy_name(explicit):
    if explicit:
        return explicit
    return os.environ.get(POLICY_ENV) or DEFAULT_POLICY


def _status_from_times(dispatched_at, picked_up_at, delivered_at):
    if delivered_at is not None:
        return "delivered"
    if picked_up_at is not None:
        return "picked_up"
    if dispatched_at is not None:
        return "dispatched"
    return "placed"


class Engine:
    """See the module docstring. `seed` is the validated POST /_test/reset body."""

    def __init__(self, seed, policy=None):
        self._load_seed(seed)
        self._max_at = 0
        self.orders = {}            # order_id -> order object (the §6 shape)
        self._order_seq = []        # order ids sorted by (placed_at, order_id)
        self._undispatched = {}     # order_id -> True, accepted and not yet dispatched
        self._ledger = []           # §9 entries in delivered-report order
        self._ledger_pos = {}       # order_id -> index in _ledger
        self._pay = {}              # order_id -> agorot of shared travel so far, orders on board
        self._next_id = 1
        self._totals = [0, 0, 0]    # restaurant, courier, platform
        self._net_dispatches = 0    # rule-4 safety-net dispatches (see _settle)
        self.policy = make_policy(_policy_name(policy), self)

    # ------------------------------------------------------------------ setup

    def _load_seed(self, seed):
        self._seed = copy.deepcopy(seed)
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
            self.couriers[c["courier_id"]] = {
                "courier_id": c["courier_id"],
                "location": {"x": c["location"]["x"], "y": c["location"]["y"]},
                "delivered_count": 0,
                "capacity": capacity,
                "order_ids": [],        # held orders, in dispatch order
                "route": [],            # [(order_id, "pickup"|"dropoff"), ...]
                "departed_at": None,    # start of the current leg while on its way, else None
            }
        self.courier_ids = sorted(self.couriers)
        self.customer_ids = sorted(c["customer_id"] for c in seed["customers"])

    @property
    def max_at(self):
        return self._max_at

    def _new_order_id(self):
        return f"{ORDER_ID_PREFIX}{self._next_id:0{ORDER_ID_WIDTH}d}"

    @staticmethod
    def _order_key(order):
        return (order["placed_at"], order["order_id"])

    def stop_location(self, order_id, action):
        """Where a stop is: the order's restaurant for a pickup, its drop-off for a dropoff."""
        order = self.orders[order_id]
        if action == "pickup":
            return self.restaurants[order["restaurant_id"]]["location"]
        return order["dropoff"]

    # ------------------------------------------------------------------ mutations

    def place_order(self, customer_id, restaurant_id, dropoff, price, at):
        """POST /orders. 201 {"order", "dispatches", "routes"} or 409 stale_time / no_capacity."""
        if restaurant_id not in self.restaurants:
            # The caller validates this (§4); kept as a guard, ahead of stale_time like a body check.
            return _error(422, "validation_failed", "unknown restaurant_id")
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        restaurant = self.restaurants[restaurant_id]
        ready_at = at + restaurant["prep_seconds"]
        promised_by = ready_at + travel_seconds(restaurant["location"], dropoff) + PROMISE_SLACK
        order = {
            "order_id": self._new_order_id(),
            "customer_id": customer_id,
            "restaurant_id": restaurant_id,
            "dropoff": {"x": dropoff["x"], "y": dropoff["y"]},
            "price": price,
            "status": "placed",
            "placed_at": at,
            "ready_at": ready_at,
            "promised_by": promised_by,
            "courier_id": None,
            "dispatched_at": None,
            "picked_up_at": None,
            "delivered_at": None,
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
        dispatches, routes = self._settle(at, None)
        return 201, {"order": _order_view(order), "dispatches": dispatches, "routes": routes}

    def report(self, courier_id, event, order_id, at):
        """POST /couriers/{id}/reports. 200 {"courier", "dispatches", "routes"} or 409.

        Refusals in the spec's order: the courier does not hold the order (wrong_order), the
        event's stop is not the first stop of its route (wrong_state), picked_up before ready_at
        (not_ready).
        """
        if courier_id not in self.couriers:
            # The caller checks path ids (§4); kept as a guard, in the same place in the order.
            return _error(404, "not_found", "unknown courier")
        if event not in ("picked_up", "delivered"):
            # The caller validates this (§4); kept as a guard, ahead of stale_time like a body check.
            return _error(422, "validation_failed", "unknown event")
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        courier = self.couriers[courier_id]
        if order_id not in courier["order_ids"]:
            return _error(409, "wrong_order", "the courier does not hold this order")
        action = "pickup" if event == "picked_up" else "dropoff"
        route = courier["route"]
        if not route or route[0] != (order_id, action):
            return _error(409, "wrong_state", "this stop is not the first stop of the courier's route")
        order = self.orders[order_id]
        if event == "picked_up" and at < order["ready_at"]:
            return _error(409, "not_ready", f"the order is ready at {order['ready_at']}")

        # Shared travel: the leg from where the courier left to this stop is split between the
        # orders on board when it left (picked up, not yet delivered).
        stop_loc = self.stop_location(order_id, action)
        share = 0
        on_board = [o for o in courier["order_ids"] if self.orders[o]["status"] == "picked_up"]
        if on_board:
            share = leg_share(blocks(courier["location"], stop_loc), len(on_board))
            for o in on_board:
                self._pay[o] += share
        courier["location"] = {"x": stop_loc["x"], "y": stop_loc["y"]}
        route.pop(0)
        courier["departed_at"] = None   # it has arrived and has not left yet
        if action == "pickup":
            order["status"] = "picked_up"
            order["picked_up_at"] = at
            self._pay[order_id] = 0
        else:
            order["status"] = "delivered"
            order["delivered_at"] = at
            courier["order_ids"].remove(order_id)
            courier["delivered_count"] += 1
            price = order["price"]
            r_part, c_part, p_part = split_price(price, self._pay.pop(order_id))
            self._ledger_pos[order_id] = len(self._ledger)
            self._ledger.append({
                "order_id": order_id,
                "courier_id": courier_id,
                "restaurant_id": order["restaurant_id"],
                "price": price,
                "restaurant": r_part,
                "courier": c_part,
                "platform": p_part,
            })
            self._totals[0] += r_part
            self._totals[1] += c_part
            self._totals[2] += p_part
        self.policy.reported(courier_id, order_id, action)
        self._max_at = at
        dispatches, routes = self._settle(at, courier_id)
        return 200, {"courier": _courier_view(courier), "dispatches": dispatches, "routes": routes}

    def tick(self, at):
        """POST /ticks. 200 {"dispatches", "routes"} or 409 stale_time."""
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        self._max_at = at
        dispatches, routes = self._settle(at, None)
        return 200, {"dispatches": dispatches, "routes": routes}

    def _dispatch(self, courier_id, order_id, at):
        """Invariants 1-3: an accepted, undispatched order to a courier holding fewer orders than
        its capacity. The order's pickup and dropoff go to the end of the courier's route."""
        courier = self.couriers.get(courier_id)
        if (courier is None or order_id not in self._undispatched
                or len(courier["order_ids"]) >= courier["capacity"]):
            # A policy bug; never answer with a dispatch that breaks §1 rules 1-3.
            raise RuntimeError(f"invalid dispatch {courier_id} -> {order_id}")
        del self._undispatched[order_id]
        order = self.orders[order_id]
        order["status"] = "dispatched"
        order["courier_id"] = courier_id
        order["dispatched_at"] = at
        courier["order_ids"].append(order_id)
        courier["route"].append((order_id, "pickup"))
        courier["route"].append((order_id, "dropoff"))
        return {"courier_id": courier_id, "order_id": order_id}

    def check_route(self, courier, route):
        """True when `route` holds exactly the stops the courier's held orders still need: a
        pickup and a dropoff for an order not yet picked up (pickup first), a dropoff for one that
        is."""
        held = courier["order_ids"]
        need = 0
        for oid in held:
            need += 1 if self.orders[oid]["status"] == "picked_up" else 2
        if len(route) != need:
            return False
        seen = {}
        for stop in route:
            if type(stop) is not tuple or len(stop) != 2:
                return False
            oid, action = stop
            if oid not in held or action not in STOP_ACTIONS or stop in seen:
                return False
            if action == "pickup" and self.orders[oid]["status"] == "picked_up":
                return False
            if action == "dropoff" and self.orders[oid]["status"] != "picked_up" and (oid, "pickup") not in seen:
                return False
            seen[stop] = True
        return True

    def _settle(self, at, reporter):
        """Run after every successful mutation: the policy's dispatches and routes, then the
        rule-4 net. Returns (dispatches, routes) for the response body.

        Routes (contract I2): one item for every courier whose route this response changed
        (dispatched to, reordered, or the reporter, whose report removed a stop), with its full
        route after the response, in courier_id order.

        Rule 4 (§1): no response leaves a courier idle (holding no order) while an accepted order
        is undispatched past its promised_by. "Past" is read as at > promised_by. The net
        dispatches such orders, oldest promised_by first (then order_id), each to the nearest
        idle courier (travel from the courier's location to the restaurant, ties by courier_id),
        with the route [pickup, dropoff], and takes them out of the policy's plans (contract I7).
        Under the reference policy in a world that follows its routes it should never fire; it is
        counted so the measurement can see it.
        """
        couriers = self.couriers
        touched = {}
        if reporter is not None:
            touched[reporter] = True
        planned, new_routes = self.policy.dispatch(at, reporter)
        dispatches = []
        for cid, oid in planned:
            dispatches.append(self._dispatch(cid, oid, at))
            touched[cid] = True
        for cid, stops in new_routes.items():
            courier = couriers.get(cid)
            route = [tuple(s) for s in stops] if courier is not None else None
            if courier is None or not self.check_route(courier, route):
                raise RuntimeError(f"invalid route for {cid}: {stops!r}")
            if courier["departed_at"] is not None and route[0] != courier["route"][0]:
                # On its way: a new route keeps its next stop (contract I3).
                raise RuntimeError(f"route for {cid} moves the next stop of a courier on its way")
            if route != courier["route"]:
                courier["route"] = route
                touched[cid] = True

        overdue = [oid for oid in self._undispatched if self.orders[oid]["promised_by"] < at]
        if overdue:
            idle = [cid for cid in self.courier_ids if not couriers[cid]["order_ids"]]
            overdue.sort(key=lambda oid: (self.orders[oid]["promised_by"], oid))
            for oid in overdue:
                if not idle:
                    break
                rloc = self.restaurants[self.orders[oid]["restaurant_id"]]["location"]
                cid = min(idle, key=lambda c: (travel_seconds(couriers[c]["location"], rloc), c))
                idle.remove(cid)
                self.policy.forget(oid)
                dispatches.append(self._dispatch(cid, oid, at))
                self.policy.net_assigned(cid, oid)
                touched[cid] = True
                self._net_dispatches += 1

        routes = []
        for cid in sorted(touched):
            courier = couriers[cid]
            if not courier["route"]:
                courier["departed_at"] = None
            elif courier["departed_at"] is None:
                courier["departed_at"] = at   # it leaves now, from its location
            routes.append({"courier_id": cid, "stops": _stops_view(courier["route"])})
        return dispatches, routes

    # ------------------------------------------------------------------ reads

    def get_order(self, order_id, as_of=None):
        """The order, or None when it is unknown. With as_of, the order as it stood then: None
        when it was placed later; event fields recorded later are null, courier_id is null if it
        was not dispatched by then, and status follows from those fields (contract I4)."""
        order = self.orders.get(order_id)
        if order is None:
            return None
        if as_of is None:
            return _order_view(order)
        return self._order_as_of(order, as_of)

    @staticmethod
    def _order_as_of(order, as_of):
        if order["placed_at"] > as_of:
            return None
        out = _order_view(order)
        for name in ("dispatched_at", "picked_up_at", "delivered_at"):
            if out[name] is not None and out[name] > as_of:
                out[name] = None
        if out["dispatched_at"] is None:
            out["courier_id"] = None
        out["status"] = _status_from_times(out["dispatched_at"], out["picked_up_at"], out["delivered_at"])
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
        for i in range(start, len(seq)):
            order = self.orders[seq[i]]
            if status is not None and order["status"] != status:
                continue
            if len(out) == limit:
                has_more = True
                break
            out.append(_order_view(order))
        return {"orders": out, "has_more": has_more}

    def ledger(self, limit=50, after=None):
        """{"entries", "has_more"} in delivered-report order; None when `after` is not in the ledger."""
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
        """§9 value of one accepted order as of `as_of`, or None when it has none yet."""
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
        delivered and the totals the orders delivered by then, and the value is worked out as of
        as_of (contract I4)."""
        if as_of is None:
            value = 0
            for order in self.orders.values():
                v = self._value_as_of(order, self._max_at)
                if v is not None:
                    value += v
            return {
                "at": self._max_at,
                "accepted": len(self.orders),
                "delivered": len(self._ledger),
                "value": value,
                "restaurant_total": self._totals[0],
                "courier_total": self._totals[1],
                "platform_total": self._totals[2],
            }
        accepted = 0
        value = 0
        for oid in self._order_seq:
            order = self.orders[oid]
            if order["placed_at"] > as_of:
                break   # _order_seq is in placed_at order
            accepted += 1
            v = self._value_as_of(order, as_of)
            if v is not None:
                value += v
        delivered = 0
        totals = [0, 0, 0]
        for e in self._ledger:
            if self.orders[e["order_id"]]["delivered_at"] > as_of:
                break   # the ledger is in delivered order, and times never go back
            delivered += 1
            totals[0] += e["restaurant"]
            totals[1] += e["courier"]
            totals[2] += e["platform"]
        return {
            "at": as_of,
            "accepted": accepted,
            "delivered": delivered,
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
            })
        return {
            "version": STATE_VERSION,
            "seed": copy.deepcopy(self._seed),
            "max_at": self._max_at,
            "next_id": self._next_id,
            "orders": [_order_view(self.orders[oid]) for oid in self._order_seq],
            "couriers": couriers,
            "pay": [[oid, self._pay[oid]] for oid in sorted(self._pay)],
            "ledger": [dict(e) for e in self._ledger],
            "net_dispatches": self._net_dispatches,
            "policy": {"name": self.policy.name, "state": self.policy.to_state()},
        }

    @classmethod
    def from_state(cls, state, policy=None):
        """Rebuild an engine from to_state(), or convert a stage-1 engine state (version 1,
        contract I5). Raises ValueError on a document it cannot use."""
        try:
            if isinstance(state, dict) and state.get("version") == STAGE1_STATE_VERSION:
                return cls._from_stage1_state(state, policy)
            return cls._from_state(state)
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise ValueError(f"invalid engine state: {exc!r}") from exc

    @classmethod
    def _load_common(cls, state):
        """Seed, clock, orders and ledger: the parts both state versions share."""
        engine = cls.__new__(cls)
        engine._load_seed(state["seed"])
        engine._max_at = int(state["max_at"])
        engine._next_id = int(state["next_id"])
        engine.orders = {}
        engine._order_seq = []
        engine._undispatched = {}
        for o in state["orders"]:
            order = _order_view(o)
            if order["status"] not in ORDER_STATUSES or order["order_id"] in engine.orders:
                raise ValueError("invalid engine state: bad order")
            engine.orders[order["order_id"]] = order
            engine._order_seq.append(order["order_id"])
            if order["status"] == "placed":
                engine._undispatched[order["order_id"]] = True
        engine._order_seq.sort(key=lambda o: cls._order_key(engine.orders[o]))
        if sorted(c["courier_id"] for c in state["couriers"]) != engine.courier_ids:
            raise ValueError("invalid engine state: couriers do not match the seed")
        engine._ledger = [dict(e) for e in state["ledger"]]
        engine._ledger_pos = {e["order_id"]: i for i, e in enumerate(engine._ledger)}
        engine._totals = [0, 0, 0]
        for e in engine._ledger:
            engine._totals[0] += e["restaurant"]
            engine._totals[1] += e["courier"]
            engine._totals[2] += e["platform"]
        engine._net_dispatches = int(state.get("net_dispatches", 0))
        engine._pay = {}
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
        if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
            raise ValueError("invalid engine state: unknown version")
        engine = cls._load_common(state)
        for c in state["couriers"]:
            courier = engine.couriers[c["courier_id"]]
            courier["location"] = {"x": int(c["location"]["x"]), "y": int(c["location"]["y"])}
            courier["delivered_count"] = int(c["delivered_count"])
            courier["order_ids"] = [str(oid) for oid in c["order_ids"]]
            courier["route"] = [(str(oid), str(action)) for oid, action in c["route"]]
            courier["departed_at"] = None if c["departed_at"] is None else int(c["departed_at"])
        engine._check_holdings()
        for oid, pay in state["pay"]:
            if engine.orders.get(oid, {}).get("status") != "picked_up":
                raise ValueError("invalid engine state: pay for an order not on board")
            engine._pay[oid] = int(pay)
        for oid, order in engine.orders.items():
            if order["status"] == "picked_up" and oid not in engine._pay:
                raise ValueError("invalid engine state: an order on board has no pay")
        engine.policy = make_policy(state["policy"]["name"], engine)
        engine.policy.load_state(state["policy"]["state"])
        return engine

    @classmethod
    def _from_stage1_state(cls, state, policy):
        """Contract I5: a stage-1 engine state continues as a stage-2 day.

        Every courier has capacity 1. A to_pickup courier holds its order with the route
        [pickup, dropoff] and is on its way since the order's dispatched_at; a to_dropoff courier
        holds it with [dropoff], on its way since picked_up_at from the restaurant (its stage-1
        location). The ledger is kept. The stage-1 policy queues become plan tails, in queue
        order, for the stage-2 policy (DISPATCH_POLICY, or the default)."""
        engine = cls._load_common(state)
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
        # R4: an accepted, undispatched stage-1 order in no queue is placed by the stage-2 search
        # without the acceptance test (it is accepted already); one no plan can take is left to
        # the rule-4 net. Nothing is dropped.
        for oid in engine.policy.unplanned():
            engine.policy.adopt(engine.orders[oid], engine._max_at)
        return engine
