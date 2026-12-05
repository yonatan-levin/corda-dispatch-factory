"""Dispatch stage-1 domain engine: orders, couriers, dispatches, money and the day's value.

Pure and deterministic: no I/O, no wall clock, no randomness, no iteration over sets. The same
state and the same call give the same result and the same state in any process, so a caller may
rebuild an engine by replaying its accepted calls.

The caller (the HTTP layer) has already done authentication, permissions, body validation
(types, ranges, unknown fields, unknown restaurant_id) and the idempotency lookup. Each mutation
here checks stale_time first, then the state the request needs in spec order, then applies the
change and runs the policy. A refusal changes nothing. max_at rises only with a 200/201.

Every mutation returns (status, body); a refusal body is
{"error": {"code": ..., "message": ...}}.
"""

import copy
import os
from bisect import bisect_right

from .policy import DEFAULT_POLICY, make_policy
from .rules import blocks, late_value, penalty, split_price, travel_seconds, LATE_LIMIT, PROMISE_SLACK

STATE_VERSION = 1
ORDER_STATUSES = ("placed", "dispatched", "picked_up", "delivered")
ORDER_ID_PREFIX = "o"
# Zero-padded so that string order is creation order (up to 999,999 orders between resets).
ORDER_ID_WIDTH = 6
POLICY_ENV = "DISPATCH_POLICY"


def _error(status, code, message):
    return status, {"error": {"code": code, "message": message}}


def _order_view(order):
    out = dict(order)
    out["dropoff"] = dict(order["dropoff"])
    return out


def _courier_view(courier):
    out = dict(courier)
    out["location"] = dict(courier["location"])
    return out


def _policy_name(explicit):
    if explicit:
        return explicit
    return os.environ.get(POLICY_ENV) or DEFAULT_POLICY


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
            self.couriers[c["courier_id"]] = {
                "courier_id": c["courier_id"],
                "status": "idle",
                "location": {"x": c["location"]["x"], "y": c["location"]["y"]},
                "order_id": None,
                "delivered_count": 0,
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

    # ------------------------------------------------------------------ mutations

    def place_order(self, customer_id, restaurant_id, dropoff, price, at):
        """POST /orders. 201 {"order", "dispatches"} or 409 stale_time / no_capacity."""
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
        dispatches = self._settle(at)
        return 201, {"order": _order_view(order), "dispatches": dispatches}

    def report(self, courier_id, event, order_id, at):
        """POST /couriers/{id}/reports. 200 {"courier", "dispatches"} or 409."""
        if courier_id not in self.couriers:
            # The caller checks path ids (§4); kept as a guard, in the same place in the order.
            return _error(404, "not_found", "unknown courier")
        if event not in ("picked_up", "delivered"):
            # The caller validates this (§4); kept as a guard, ahead of stale_time like a body check.
            return _error(422, "validation_failed", "unknown event")
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        courier = self.couriers[courier_id]
        if courier["order_id"] is None or courier["order_id"] != order_id:
            return _error(409, "wrong_order", "order_id is not this courier's current order")
        order = self.orders[order_id]
        if event == "picked_up":
            if courier["status"] != "to_pickup":
                return _error(409, "wrong_state", "the courier is not on its way to pick up this order")
            if at < order["ready_at"]:
                return _error(409, "not_ready", f"the order is ready at {order['ready_at']}")
            restaurant = self.restaurants[order["restaurant_id"]]
            order["status"] = "picked_up"
            order["picked_up_at"] = at
            courier["status"] = "to_dropoff"
            courier["location"] = dict(restaurant["location"])
        else:
            if courier["status"] != "to_dropoff":
                return _error(409, "wrong_state", "the courier is not carrying this order")
            restaurant = self.restaurants[order["restaurant_id"]]
            order["status"] = "delivered"
            order["delivered_at"] = at
            courier["status"] = "idle"
            courier["location"] = dict(order["dropoff"])
            courier["order_id"] = None
            courier["delivered_count"] += 1
            price = order["price"]
            r_part, c_part, p_part = split_price(price, blocks(restaurant["location"], order["dropoff"]))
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
        self._max_at = at
        dispatches = self._settle(at)
        return 200, {"courier": _courier_view(courier), "dispatches": dispatches}

    def tick(self, at):
        """POST /ticks. 200 {"dispatches"} or 409 stale_time."""
        if at < self._max_at:
            return _error(409, "stale_time", f"at {at} is lower than the highest accepted at {self._max_at}")
        self._max_at = at
        return 200, {"dispatches": self._settle(at)}

    def _dispatch(self, courier_id, order_id, at):
        courier = self.couriers[courier_id]
        order = self.orders[order_id]
        if courier["status"] != "idle" or order_id not in self._undispatched:
            # A policy bug; never answer with a dispatch that breaks §1 rules 1-3.
            raise RuntimeError(f"invalid dispatch {courier_id} -> {order_id}")
        del self._undispatched[order_id]
        order["status"] = "dispatched"
        order["courier_id"] = courier_id
        order["dispatched_at"] = at
        courier["status"] = "to_pickup"
        courier["order_id"] = order_id
        return {"courier_id": courier_id, "order_id": order_id}

    def _settle(self, at):
        """Run after every successful mutation: the policy's dispatches, then the rule-4 net.

        Rule 4 (§1): no response leaves a courier idle while an accepted order is undispatched
        past its promised_by. "Past" is read as at > promised_by. The net dispatches such orders,
        oldest promised_by first (then order_id), each to the nearest idle courier (travel from
        the courier's location to the restaurant, ties by courier_id), and removes them from the
        policy's queues. Under the reference policy in a world that follows its dispatches it
        should never fire; it is counted so the measurement can see it.
        """
        dispatches = [self._dispatch(cid, oid, at) for cid, oid in self.policy.dispatch(at)]
        overdue = [oid for oid in self._undispatched if self.orders[oid]["promised_by"] < at]
        if overdue:
            idle = [cid for cid in self.courier_ids if self.couriers[cid]["status"] == "idle"]
            overdue.sort(key=lambda oid: (self.orders[oid]["promised_by"], oid))
            for oid in overdue:
                if not idle:
                    break
                rloc = self.restaurants[self.orders[oid]["restaurant_id"]]["location"]
                cid = min(idle, key=lambda c: (travel_seconds(self.couriers[c]["location"], rloc), c))
                idle.remove(cid)
                self.policy.forget(oid)
                dispatches.append(self._dispatch(cid, oid, at))
                self._net_dispatches += 1
        return dispatches

    # ------------------------------------------------------------------ reads

    def get_order(self, order_id):
        order = self.orders.get(order_id)
        return None if order is None else _order_view(order)

    def order_owner(self, order_id):
        order = self.orders.get(order_id)
        return None if order is None else order["customer_id"]

    def get_courier(self, courier_id):
        courier = self.couriers.get(courier_id)
        return None if courier is None else _courier_view(courier)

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

    def order_value(self, order):
        """§9 value of one accepted order as of max_at, or None when it has none yet."""
        if order["status"] == "delivered":
            return late_value(order["price"], order["delivered_at"] - order["promised_by"])
        if self._max_at > order["promised_by"] + LATE_LIMIT:
            return penalty(order["price"])
        return None

    def summary(self):
        value = 0
        for order in self.orders.values():
            v = self.order_value(order)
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

    def stats(self):
        """Engine-only diagnostics for the measurement; not part of any API response."""
        return {"policy": self.policy.name, "net_dispatches": self._net_dispatches}

    # ------------------------------------------------------------------ state

    def to_state(self):
        return {
            "version": STATE_VERSION,
            "seed": copy.deepcopy(self._seed),
            "max_at": self._max_at,
            "next_id": self._next_id,
            "orders": [_order_view(self.orders[oid]) for oid in self._order_seq],
            "couriers": [_courier_view(self.couriers[cid]) for cid in self.courier_ids],
            "ledger": [dict(e) for e in self._ledger],
            "net_dispatches": self._net_dispatches,
            "policy": {"name": self.policy.name, "state": self.policy.to_state()},
        }

    @classmethod
    def from_state(cls, state):
        """Rebuild an engine from to_state(). Raises ValueError on a document it cannot use."""
        try:
            return cls._from_state(state)
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise ValueError(f"invalid engine state: {exc!r}") from exc

    @classmethod
    def _from_state(cls, state):
        if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
            raise ValueError("invalid engine state: unknown version")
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
        couriers = state["couriers"]
        if sorted(c["courier_id"] for c in couriers) != engine.courier_ids:
            raise ValueError("invalid engine state: couriers do not match the seed")
        for c in couriers:
            engine.couriers[c["courier_id"]] = _courier_view(c)
        engine._ledger = [dict(e) for e in state["ledger"]]
        engine._ledger_pos = {e["order_id"]: i for i, e in enumerate(engine._ledger)}
        engine._totals = [0, 0, 0]
        for e in engine._ledger:
            engine._totals[0] += e["restaurant"]
            engine._totals[1] += e["courier"]
            engine._totals[2] += e["platform"]
        engine._net_dispatches = int(state.get("net_dispatches", 0))
        engine.policy = make_policy(state["policy"]["name"], engine)
        engine.policy.load_state(state["policy"]["state"])
        return engine
