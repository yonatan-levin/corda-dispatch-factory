"""Unit tests for the stage-2 domain engine and the stage-2 starting policy (no HTTP)."""

import copy
import heapq
import importlib
import importlib.util
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest

STAGE_DIR = Path(__file__).resolve().parents[1]
if str(STAGE_DIR) not in sys.path:
    sys.path.insert(0, str(STAGE_DIR))

from app import policy as policy_module  # noqa: E402
from app.engine import Engine  # noqa: E402
from app.policy import IdleTakesOver, ReferencePolicy  # noqa: E402
from app.rules import blocks, late_value, leg_share, split_price, travel_seconds  # noqa: E402


# --------------------------------------------------------------------------- helpers

def make_seed(restaurants, couriers, customers=("u1",), caps=None):
    """restaurants: {id: ((x, y), prep)}, couriers: {id: (x, y)}, caps: {courier_id: capacity}
    (a courier without one has no "capacity" field)."""
    caps = caps or {}
    out_couriers = []
    for cid, (x, y) in couriers.items():
        c = {"courier_id": cid, "location": {"x": x, "y": y}, "token": f"tok-{cid}"}
        if cid in caps:
            c["capacity"] = caps[cid]
        out_couriers.append(c)
    return {
        "restaurants": [
            {"restaurant_id": rid, "location": {"x": x, "y": y}, "prep_seconds": prep}
            for rid, ((x, y), prep) in restaurants.items()
        ],
        "couriers": out_couriers,
        "customers": [{"customer_id": u, "token": f"tok-{u}"} for u in customers],
        "ops_token": "tok-ops",
    }


def xy(x, y):
    return {"x": x, "y": y}


def P(oid):
    return {"order_id": oid, "action": "pickup"}


def D(oid):
    return {"order_id": oid, "action": "dropoff"}


def oid_n(n):
    return f"o{n:06d}"


def place(engine, restaurant_id, dropoff, price, at, customer_id="u1"):
    return engine.place_order(customer_id, restaurant_id, dropoff, price, at)


def stop_loc(engine, oid, action):
    order = engine.get_order(oid)
    if action == "pickup":
        return engine.restaurants[order["restaurant_id"]]["location"]
    return order["dropoff"]


class Sim:
    """A stand-in for the courier, customer and ops apps of the stage-2 spec.

    Orders arrive at their times and ticks every 60 s. Each courier app keeps the route the
    responses give it: a dispatch adds the order's pickup and dropoff to the end, then a routes
    item replaces the route. An idle courier that gets a route leaves at that response's `at` for
    its first stop; it reaches a stop travel_seconds later, waits for ready_at at a pickup, and
    reports the stop; after the response to its report it leaves at once for the first stop of the
    route it now has. A courier on its way must be given routes that keep its next stop.

    Every request and its response is logged, so two runs can be compared, and the stops each
    courier makes are logged with their times (for the pay cross-check).
    """

    def __init__(self, engine, orders, tick_every=60, check=True):
        self.engine = engine
        self.orders = list(orders)          # (at, restaurant_id, (x, y), price), sorted by at
        self.next_order = 0
        self.tick_every = tick_every
        self.next_tick = 0
        self.events = []                    # heap of (at, seq, courier_id, event, order_id)
        self.seq = 0
        self.log = []
        self.place_times = []
        self.request_times = []
        self.check = check
        self.route = {cid: [] for cid in engine.courier_ids}
        self.loc = {cid: dict(engine.get_courier(cid)["location"]) for cid in engine.courier_ids}
        self.pending = {}                   # courier_id -> True while it is on its way
        self.stops_made = {cid: [] for cid in engine.courier_ids}   # [(at, oid, action, loc)]
        self.before = None                  # optional hook: called with the next request's at

    def state(self):
        return (self.next_order, self.next_tick, self.seq, copy.deepcopy(self.events),
                copy.deepcopy(self.route), copy.deepcopy(self.loc), dict(self.pending))

    def set_state(self, st):
        (self.next_order, self.next_tick, self.seq, self.events, self.route, self.loc,
         self.pending) = copy.deepcopy(st)

    def _leave(self, cid, at):
        oid, action = self.route[cid][0]
        loc = stop_loc(self.engine, oid, action)
        arrive = at + travel_seconds(self.loc[cid], loc)
        if action == "pickup":
            arrive = max(arrive, self.engine.get_order(oid)["ready_at"])
        self.seq += 1
        heapq.heappush(self.events, (arrive, self.seq, cid,
                                     "picked_up" if action == "pickup" else "delivered", oid))
        self.pending[cid] = True

    def _rule_4(self, at):
        """§1 rule 4 after a response: no courier holds nothing while an accepted order is
        undispatched past its promised_by."""
        engine = self.engine
        if any(engine.orders[oid]["promised_by"] < at for oid in engine._undispatched):
            assert all(engine.couriers[cid]["order_ids"] for cid in engine.courier_ids), at

    def _follow(self, body, at, reporter=None):
        self._rule_4(at)
        touched = {}
        if reporter is not None:
            touched[reporter] = True
        for d in body["dispatches"]:
            cid, oid = d["courier_id"], d["order_id"]
            self.route[cid] += [(oid, "pickup"), (oid, "dropoff")]
            touched[cid] = True
        for item in body.get("routes", []):
            cid = item["courier_id"]
            stops = [(s["order_id"], s["action"]) for s in item["stops"]]
            if cid in self.pending:
                assert stops and stops[0] == self.route[cid][0], ("next stop moved", cid)
            self.route[cid] = stops
            touched[cid] = True
        for cid in touched:
            if cid not in self.pending and self.route[cid]:
                self._leave(cid, at)
            if self.check:
                engine_route = self.engine.get_courier(cid).get("route")
                if engine_route is not None:
                    assert [(s["order_id"], s["action"]) for s in engine_route] == self.route[cid]

    def run_until(self, end):
        while True:
            t_order = self.orders[self.next_order][0] if self.next_order < len(self.orders) else None
            t_event = self.events[0][0] if self.events else None
            t_tick = self.next_tick
            t = min(x for x in (t_order, t_event, t_tick) if x is not None)
            if t > end:
                return
            if self.before is not None:
                self.before(t)
            started = time.perf_counter()
            if t_event is not None and t_event == t:
                at, _, cid, event, oid = heapq.heappop(self.events)
                del self.pending[cid]
                status, body = self.engine.report(cid, event, oid, at)
                self.request_times.append(time.perf_counter() - started)
                self.log.append(("report", cid, event, oid, at, status, body))
                assert status == 200, body
                action = "pickup" if event == "picked_up" else "dropoff"
                loc = stop_loc(self.engine, oid, action)
                self.loc[cid] = dict(loc)
                assert self.route[cid][0] == (oid, action)
                self.route[cid].pop(0)
                self.stops_made[cid].append((at, oid, action, dict(loc)))
                self._follow(body, at, reporter=cid)
            elif t_order is not None and t_order == t:
                at, rid, (x, y), price = self.orders[self.next_order]
                self.next_order += 1
                status, body = place(self.engine, rid, xy(x, y), price, at)
                elapsed = time.perf_counter() - started
                self.place_times.append(elapsed)
                self.request_times.append(elapsed)
                self.log.append(("order", rid, x, y, price, at, status, body))
                if status == 201:
                    self._follow(body, at)
            else:
                status, body = self.engine.tick(t)
                self.request_times.append(time.perf_counter() - started)
                self.next_tick += self.tick_every
                self.log.append(("tick", t, status, body))
                assert status == 200, body
                self._follow(body, t)


def random_world(rng, n_restaurants, n_couriers, lo=0, hi=399, prep=(300, 1500), caps=(1, 1)):
    """Restaurants and couriers uniform in the square [lo, hi]², capacities uniform in caps."""
    restaurants = {
        f"r{i}": ((rng.randint(lo, hi), rng.randint(lo, hi)), rng.randrange(*prep))
        for i in range(1, n_restaurants + 1)
    }
    couriers = {f"c{i}": (rng.randint(lo, hi), rng.randint(lo, hi)) for i in range(1, n_couriers + 1)}
    capacities = {cid: rng.randint(*caps) for cid in couriers}
    return make_seed(restaurants, couriers, customers=("u1", "u2"), caps=capacities)


def random_orders(rng, seed, n_orders, day=86400, reach=40, start=0):
    """Orders at uniform times in [start, start + day), drop-offs within `reach` blocks per axis."""
    rests = seed["restaurants"]
    out = []
    for _ in range(n_orders):
        r = rests[rng.randrange(len(rests))]
        x = min(399, max(0, r["location"]["x"] + rng.randint(-reach, reach)))
        y = min(399, max(0, r["location"]["y"] + rng.randint(-reach, reach)))
        out.append((start + rng.randrange(day), r["restaurant_id"], (x, y), rng.randrange(1000, 100001)))
    out.sort(key=lambda o: o[0])
    return out


class ScriptPolicy:
    """A test policy that accepts every order and answers each successful mutation with the next
    scripted (dispatches, routes) pair, or nothing. It lets a test drive the engine's own rules."""

    name = "script"

    def __init__(self, engine):
        self.engine = engine
        self.script = []
        self.forgotten = []
        self.net = []
        self.reports = []
        self.calls = []

    def place(self, order, at):
        return True

    def dispatch(self, at, reporter):
        self.calls.append((at, reporter))
        if self.script:
            return self.script.pop(0)
        return [], {}

    def reported(self, courier_id, order_id, action):
        self.reports.append((courier_id, order_id, action))

    def forget(self, order_id):
        self.forgotten.append(order_id)

    def net_assigned(self, courier_id, order_id):
        self.net.append((courier_id, order_id))

    def to_state(self):
        return {}

    def load_state(self, state):
        pass


@pytest.fixture
def script_engine(monkeypatch):
    monkeypatch.setitem(policy_module.POLICIES, ScriptPolicy.name, ScriptPolicy)

    def build(seed):
        return Engine(seed, policy=ScriptPolicy.name)
    return build


class UnprunedReferencePolicy(ReferencePolicy):
    """I8 read literally: build every candidate plan and value it from scratch."""

    name = "unpruned-reference"

    def _plan_value(self, cid, stops, infos, at):
        """Value of `stops` for cid, or None when the plan is impossible (contract I8)."""
        engine = self.engine
        c = engine.couriers[cid]
        cap = c["capacity"]
        on = sum(1 for oid in c["order_ids"] if engine.orders[oid]["status"] == "picked_up")
        loc = c["location"]
        t, x, y = at, loc["x"], loc["y"]
        total = 0
        for k, (oid, action) in enumerate(stops):
            rx, ry, dx, dy, ready, prom, price = infos[oid]
            pickup = action == "pickup"
            sx, sy = (rx, ry) if pickup else (dx, dy)
            if k == 0 and c["departed_at"] is not None:
                # On its way: the first leg has left already and is not re-checked.
                t = c["departed_at"] + travel_seconds(xy(x, y), xy(sx, sy))
                if pickup:
                    t = max(t, ready)
                t = max(t, at)
            else:
                if pickup and t > prom:
                    return None
                t = t + travel_seconds(xy(x, y), xy(sx, sy))
                if pickup:
                    t = max(t, ready)
            on += 1 if pickup else -1
            if on > cap:
                return None
            if not pickup:
                if t - prom > 1800:
                    return None
                total += late_value(price, t - prom)
            x, y = sx, sy
        return total

    def place(self, order, at):
        new = self._order_info(order)
        oid = order["order_id"]
        infos = dict(self._info)
        infos[oid] = new
        best = None
        for cid in self.engine.courier_ids:
            plan = list(self.plans[cid])
            s = 1 if self.engine.couriers[cid]["departed_at"] is not None else 0
            old = self._plan_value(cid, plan, infos, at)
            for p in range(s, len(plan) + 1):
                for q in range(p + 1, len(plan) + 2):
                    cand = plan[:p] + [(oid, "pickup")] + plan[p:]
                    cand.insert(q, (oid, "dropoff"))
                    value = self._plan_value(cid, cand, infos, at)
                    if value is None:
                        continue
                    assert old is not None, "a possible plan made from an impossible one"
                    rise = value - old
                    if best is None or rise > best[0]:
                        best = (rise, cid, p, q)
        if best is None or self._cannot_accept(best[0], order["price"]):
            return False
        self._record(order, new, best[1], best[2], best[3])
        return True


class UnprunedIdleTakesOverPolicy(IdleTakesOver, UnprunedReferencePolicy):
    """S2-E1 with the literal placement: the take-over step leaves plans the reference never
    reaches, so the pruning is checked on those too."""

    name = "unpruned-idle-takes-over"


class UnprunedIdleTakesOverLatePolicy(IdleTakesOver, UnprunedReferencePolicy):
    """S2-E3 with the literal placement."""

    name = "unpruned-idle-takes-over-late"
    gains_only = True


UNPRUNED = {"reference": UnprunedReferencePolicy, "idle-takes-over": UnprunedIdleTakesOverPolicy,
            "idle-takes-over-late": UnprunedIdleTakesOverLatePolicy}


def check_invariants(engine):
    """§1 rules 1-3 and 5 (stage-2 forms) and route validity on a whole engine state."""
    holder = {}
    for cid in engine.courier_ids:
        c = engine.get_courier(cid)
        assert len(c["order_ids"]) <= c["capacity"]
        for oid in c["order_ids"]:
            assert oid not in holder
            holder[oid] = cid
        internal = engine.couriers[cid]
        assert engine.check_route(internal, internal["route"])
        route = c["route"]
        if route:
            assert c["order_id"] == route[0]["order_id"]
            assert c["status"] == ("to_pickup" if route[0]["action"] == "pickup" else "to_dropoff")
            assert internal["departed_at"] is not None
        else:
            assert c["status"] == "idle" and c["order_id"] is None and c["order_ids"] == []
            assert internal["departed_at"] is None
    for oid, o in engine.orders.items():
        if o["status"] in ("dispatched", "picked_up"):
            assert holder.get(oid) == o["courier_id"]
        else:
            assert oid not in holder
        if o["status"] == "placed":
            assert o["courier_id"] is None and o["dispatched_at"] is None
    ledger = engine.ledger(limit=10 ** 9)["entries"]
    assert len({e["order_id"] for e in ledger}) == len(ledger)
    for e in ledger:
        assert e["restaurant"] + e["courier"] + e["platform"] == e["price"]


def check_responses(log):
    """Every response names a courier in routes at most once and an order in dispatches at most
    once, and routes come in courier_id order."""
    for entry in log:
        body = entry[-1]
        ds = body.get("dispatches", [])
        assert len({d["order_id"] for d in ds}) == len(ds)
        cids = [r["courier_id"] for r in body.get("routes", [])]
        assert cids == sorted(set(cids))


def expected_pay(sim):
    """Each delivered order's share of the legs, recomputed from the stops the couriers made."""
    pay = {}
    for cid in sim.engine.courier_ids:
        loc = next(dict(c["location"]) for c in sim.engine._seed["couriers"] if c["courier_id"] == cid)
        on_board = []
        for _, oid, action, stop in sim.stops_made[cid]:
            share = leg_share(blocks(loc, stop), len(on_board))
            for o in on_board:
                pay[o] = pay.get(o, 0) + share
            if action == "pickup":
                on_board.append(oid)
                pay.setdefault(oid, 0)
            else:
                on_board.remove(oid)
            loc = stop
    return pay


# --------------------------------------------------------------------------- §6 times, §9 money

def test_ready_at_and_promised_by_on_spec_numbers():
    engine = Engine(make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)}), policy="reference")
    status, body = place(engine, "r1", xy(30, 18), 8400, 3605)
    assert status == 201
    order = body["order"]
    assert order["ready_at"] == 4205 and order["promised_by"] == 4205 + 20 * 26 + 900 == 5625
    assert set(order) == {"order_id", "customer_id", "restaurant_id", "dropoff", "price", "status",
                          "placed_at", "ready_at", "promised_by", "courier_id", "dispatched_at",
                          "picked_up_at", "delivered_at"}
    assert set(body) == {"order", "dispatches", "routes"}
    oid = order["order_id"]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": oid}]
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(oid), D(oid)]}]
    assert order["status"] == "dispatched" and order["dispatched_at"] == 3605


def test_split_with_shared_pay_and_value_table():
    assert split_price(8400, 260) == (5880, 860, 1660)
    assert split_price(1000, 1000) == (700, 300, 0)      # capped at what the restaurant leaves
    assert split_price(1001, 0) == (700, 301, 0)
    assert leg_share(7, 3) == 23 and leg_share(7, 2) == 35 and leg_share(7, 0) == 0
    for late, expected in ((-100, 9000), (0, 9000), (1, 8995), (900, 4500), (1800, 0), (1801, -4500)):
        assert late_value(9000, late) == expected
    assert travel_seconds(xy(10, 12), xy(30, 18)) == 520


# --------------------------------------------------------------------------- capacity

def test_capacity_from_the_reset_body_and_its_range():
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (1, 1), "c3": (2, 2), "c4": (3, 3),
                                           "c5": (4, 4)}, caps={"c1": 1, "c2": 2, "c3": 3, "c4": 4})
    engine = Engine(seed, policy="reference")
    assert [engine.get_courier(c)["capacity"] for c in engine.courier_ids] == [1, 2, 3, 4, 1]
    assert engine.get_courier("c4") == {
        "courier_id": "c4", "status": "idle", "location": xy(3, 3), "order_id": None,
        "delivered_count": 0, "capacity": 4, "order_ids": [], "route": []}
    assert list(engine.get_courier("c4")) == ["courier_id", "status", "location", "order_id",
                                              "delivered_count", "capacity", "order_ids", "route"]
    assert engine.list_couriers() == {"couriers": [engine.get_courier(c) for c in ("c1", "c2", "c3", "c4", "c5")]}
    for bad in (0, 5, "2", True, 2.0):
        with pytest.raises(ValueError):
            Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}, caps={"c1": bad}), policy="reference")


def test_a_courier_holds_at_most_its_capacity_and_takes_more_when_it_has_room():
    # One courier of capacity 3 at the restaurant; long prep, so every order is on time with it.
    engine = Engine(make_seed({"r1": ((50, 50), 3000)}, {"c1": (50, 50)}, caps={"c1": 3}),
                    policy="reference")
    ids = []
    for at in range(5):
        status, body = place(engine, "r1", xy(50, 50 + at), 5000, at)
        assert status == 201
        ids.append(body["order"]["order_id"])
        if at < 3:   # room: dispatched in its own response
            assert body["dispatches"] == [{"courier_id": "c1", "order_id": ids[-1]}]
        else:        # full: planned, not dispatched
            assert body["dispatches"] == [] and body["routes"] == []
    c1 = engine.get_courier("c1")
    assert c1["order_ids"] == ids[:3] and len(c1["route"]) == 6
    assert engine.list_orders(status="placed")["orders"][0]["order_id"] == ids[3]
    check_invariants(engine)
    # The courier makes its stops in route order; the first delivery frees room for one order.
    while True:
        first = engine.get_courier("c1")["route"][0]
        oid, action = first["order_id"], first["action"]
        status, body = engine.report("c1", "picked_up" if action == "pickup" else "delivered", oid, 3010)
        assert status == 200
        check_invariants(engine)
        if action == "dropoff":
            break
        assert body["dispatches"] == []
    assert len(body["dispatches"]) == 1 and body["dispatches"][0]["order_id"] in ids[3:]
    assert body["courier"]["order_ids"] == [o for o in ids[:3] if o != oid] + [body["dispatches"][0]["order_id"]]
    assert len(body["courier"]["order_ids"]) == 3


def test_engine_refuses_a_dispatch_beyond_capacity_or_of_a_dispatched_order(script_engine):
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (5, 5)}, caps={"c1": 2})
    engine = script_engine(seed)
    engine.policy.script = [([("c1", oid_n(1))], {}), ([("c1", oid_n(2))], {}), ([("c1", oid_n(3))], {})]
    assert place(engine, "r1", xy(1, 0), 5000, 0)[0] == 201
    status, body = place(engine, "r1", xy(2, 0), 5000, 0)
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": oid_n(2)}]
    # One response may name a courier in several dispatches, up to its room.
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(oid_n(1)), D(oid_n(1)), P(oid_n(2)), D(oid_n(2))]}]
    with pytest.raises(RuntimeError):
        place(engine, "r1", xy(3, 0), 5000, 0)   # a third order for a courier of capacity 2
    engine = script_engine(seed)
    engine.policy.script = [([("c1", oid_n(1)), ("c2", oid_n(1))], {})]
    with pytest.raises(RuntimeError):
        place(engine, "r1", xy(3, 0), 5000, 0)   # the same order twice


def test_one_response_may_dispatch_several_orders_to_one_courier(script_engine):
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}, caps={"c1": 3})
    engine = script_engine(seed)
    engine.policy.script = [([], {}), ([], {}), ([("c1", oid_n(1)), ("c1", oid_n(2))], {})]
    place(engine, "r1", xy(1, 0), 5000, 0)
    place(engine, "r1", xy(2, 0), 5000, 0)
    status, body = engine.tick(5)
    assert body == {"dispatches": [{"courier_id": "c1", "order_id": oid_n(1)},
                                   {"courier_id": "c1", "order_id": oid_n(2)}],
                    "routes": [{"courier_id": "c1", "stops": [P(oid_n(1)), D(oid_n(1)),
                                                              P(oid_n(2)), D(oid_n(2))]}]}
    assert engine.get_courier("c1")["order_ids"] == [oid_n(1), oid_n(2)]
    assert engine.get_order(oid_n(2))["dispatched_at"] == 5


# --------------------------------------------------------------------------- routes

def test_route_validity(script_engine):
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (9, 9)}, caps={"c1": 2})
    engine = script_engine(seed)
    engine.policy.script = [([("c1", oid_n(1))], {}), ([("c1", oid_n(2))], {})]
    place(engine, "r1", xy(1, 0), 5000, 0)
    place(engine, "r1", xy(2, 0), 5000, 0)
    c = engine.couriers["c1"]
    o1, o2 = oid_n(1), oid_n(2)
    ok = [(o1, "pickup"), (o2, "pickup"), (o2, "dropoff"), (o1, "dropoff")]
    assert engine.check_route(c, ok)
    for bad in (
        [(o1, "pickup"), (o1, "dropoff"), (o2, "pickup")],                       # a stop missing
        [(o1, "pickup"), (o2, "dropoff"), (o2, "pickup"), (o1, "dropoff")],      # dropoff before pickup
        ok + [(o1, "dropoff")],                                                  # a stop twice
        [(o1, "pickup"), (o2, "pickup"), (o2, "dropoff"), (oid_n(9), "dropoff")],  # an order it does not hold
        [(o1, "pickup"), (o2, "pickup"), (o2, "dropoff"), (o1, "deliver")],      # not an action
    ):
        assert not engine.check_route(c, bad)
    # After a pickup the order needs only its dropoff.
    engine.policy.script = [([], {"c1": [(o2, "pickup"), (o1, "dropoff"), (o2, "dropoff")]})]
    status, body = engine.report("c1", "picked_up", o1, 0)
    assert status == 200
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(o2), D(o1), D(o2)]}]
    assert not engine.check_route(engine.couriers["c1"], [(o1, "pickup"), (o1, "dropoff"), (o2, "pickup"), (o2, "dropoff")])
    # An invalid route from a policy is never answered.
    engine.policy.script = [([], {"c1": [(o2, "pickup"), (o2, "dropoff")]})]
    with pytest.raises(RuntimeError):
        engine.tick(1)


def test_a_courier_on_its_way_keeps_its_next_stop(script_engine):
    seed = make_seed({"r1": ((0, 0), 0), "r2": ((50, 0), 0)}, {"c1": (20, 0)}, caps={"c1": 2})
    o1, o2 = oid_n(1), oid_n(2)
    engine = script_engine(seed)
    engine.policy.script = [([("c1", o1)], {})]
    place(engine, "r1", xy(1, 0), 5000, 0)
    assert engine.couriers["c1"]["departed_at"] == 0
    # A new route for a courier on its way must start with the same stop.
    engine.policy.script = [([("c1", o2)], {"c1": [(o2, "pickup"), (o1, "pickup"), (o1, "dropoff"), (o2, "dropoff")]})]
    with pytest.raises(RuntimeError):
        place(engine, "r2", xy(51, 0), 5000, 10)
    engine = script_engine(seed)
    engine.policy.script = [([("c1", o1)], {}),
                            ([("c1", o2)], {"c1": [(o1, "pickup"), (o2, "pickup"), (o2, "dropoff"), (o1, "dropoff")]})]
    place(engine, "r1", xy(1, 0), 5000, 0)
    status, body = place(engine, "r2", xy(51, 0), 5000, 10)
    assert status == 201
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(o1), P(o2), D(o2), D(o1)]}]
    # Still on the leg that started at 0: the departure does not move.
    assert engine.couriers["c1"]["departed_at"] == 0
    # A reorder that keeps the first stop is fine; a route identical to the current one is no change.
    engine.policy.script = [([], {"c1": [(o1, "pickup"), (o2, "pickup"), (o1, "dropoff"), (o2, "dropoff")]}),
                            ([], {"c1": [(o1, "pickup"), (o2, "pickup"), (o1, "dropoff"), (o2, "dropoff")]})]
    assert engine.tick(20)[1]["routes"] == [{"courier_id": "c1", "stops": [P(o1), P(o2), D(o1), D(o2)]}]
    assert engine.tick(30)[1] == {"dispatches": [], "routes": []}


def test_the_response_to_a_report_may_reorder_all_remaining_stops(script_engine):
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0)}, caps={"c1": 3, "c2": 3})
    o1, o2, o3 = oid_n(1), oid_n(2), oid_n(3)
    engine = script_engine(seed)
    engine.policy.script = [
        ([("c1", o1)], {}), ([("c1", o2)], {}), ([("c1", o3)], {}),
        ([], {"c1": [(o1, "pickup"), (o2, "pickup"), (o3, "pickup"), (o1, "dropoff"), (o2, "dropoff"), (o3, "dropoff")]}),
    ]
    for k in (1, 2, 3):
        place(engine, "r1", xy(k, 0), 5000, 0)
    engine.tick(0)
    for oid in (o1, o2, o3):
        assert engine.report("c1", "picked_up", oid, 0)[0] == 200
    assert [s["order_id"] for s in engine.get_courier("c1")["route"]] == [o1, o2, o3]
    # The reporter has not left yet: its response may start the route anywhere.
    engine.policy.script = [([], {"c1": [(o3, "dropoff"), (o2, "dropoff")]})]
    status, body = engine.report("c1", "delivered", o1, 20)
    assert status == 200
    assert body["routes"] == [{"courier_id": "c1", "stops": [D(o3), D(o2)]}]
    assert body["courier"]["route"] == [D(o3), D(o2)] and body["courier"]["order_id"] == o3
    assert body["courier"]["status"] == "to_dropoff"
    assert engine.couriers["c1"]["departed_at"] == 20
    assert engine.policy.calls[-1] == (20, "c1")
    # Once it has left, the same kind of reorder is refused.
    engine.policy.script = [([], {"c1": [(o2, "dropoff"), (o3, "dropoff")]})]
    with pytest.raises(RuntimeError):
        engine.tick(21)


def test_routes_array_names_the_couriers_whose_routes_changed(script_engine):
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0), "c3": (0, 0)}, caps={"c1": 2})
    o1, o2 = oid_n(1), oid_n(2)
    engine = script_engine(seed)
    engine.policy.script = [([("c2", o1)], {}), ([("c1", o2)], {})]
    body = place(engine, "r1", xy(1, 0), 5000, 0)[1]
    assert body["routes"] == [{"courier_id": "c2", "stops": [P(o1), D(o1)]}]
    body = place(engine, "r1", xy(2, 0), 5000, 0)[1]
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(o2), D(o2)]}]
    # The reporter's route item is there even when nothing else changes; empty once idle.
    body = engine.report("c2", "picked_up", o1, 0)[1]
    assert body["routes"] == [{"courier_id": "c2", "stops": [D(o1)]}] and body["dispatches"] == []
    body = engine.report("c2", "delivered", o1, 20)[1]
    assert body["routes"] == [{"courier_id": "c2", "stops": []}]
    assert body["courier"]["status"] == "idle" and body["courier"]["order_ids"] == []
    assert engine.couriers["c2"]["departed_at"] is None
    assert engine.tick(30)[1] == {"dispatches": [], "routes": []}


# --------------------------------------------------------------------------- reports

def test_report_refusal_order_on_routes(script_engine):
    seed = make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 0), "c2": (5, 5)}, caps={"c1": 2})
    o1, o2, o3 = oid_n(1), oid_n(2), oid_n(3)
    engine = script_engine(seed)
    engine.policy.script = [([("c1", o1)], {}),
                            ([("c1", o2)], {"c1": [(o1, "pickup"), (o2, "pickup"), (o1, "dropoff"), (o2, "dropoff")]}),
                            ([], {})]
    place(engine, "r1", xy(1, 0), 5000, 0)
    place(engine, "r1", xy(2, 0), 5000, 0)
    place(engine, "r1", xy(3, 0), 5000, 0)      # o3: accepted, never dispatched
    before = engine.to_state()

    def code(*args):
        status, body = engine.report(*args)
        assert status == 409, body
        return body["error"]["code"]

    # wrong_order: an order the courier does not hold (unknown, undispatched, another courier).
    assert code("c1", "picked_up", "nope", 700) == "wrong_order"
    assert code("c1", "delivered", o3, 700) == "wrong_order"
    assert code("c2", "picked_up", o1, 700) == "wrong_order"
    # wrong_state: a held order whose stop is not the first stop; it wins over not_ready.
    assert code("c1", "picked_up", o2, 700) == "wrong_state"
    assert code("c1", "picked_up", o2, 10) == "wrong_state"
    assert code("c1", "delivered", o1, 700) == "wrong_state"
    # not_ready: the first stop, before ready_at.
    assert code("c1", "picked_up", o1, 599) == "not_ready"
    assert engine.to_state() == before
    assert engine.policy.reports == []
    assert engine.report("c1", "picked_up", o1, 600)[0] == 200
    # Now o2's pickup is first: o1's dropoff is not, even though o1 is on board.
    assert code("c1", "delivered", o1, 700) == "wrong_state"
    assert code("c1", "picked_up", o1, 700) == "wrong_state"
    assert engine.report("c1", "picked_up", o2, 600)[0] == 200
    assert engine.report("c1", "delivered", o1, 620)[0] == 200
    assert code("c1", "delivered", o1, 621) == "wrong_order"     # no longer held
    # stale_time comes before all of them.
    assert code("c1", "delivered", "nope", 619) == "stale_time"
    assert engine.policy.reports == [("c1", o1, "pickup"), ("c1", o2, "pickup"), ("c1", o1, "dropoff")]


def test_pickup_moves_the_courier_and_status_follows_the_first_stop(script_engine):
    seed = make_seed({"r1": ((10, 12), 600)}, {"c1": (20, 20)}, caps={"c1": 2})
    o1, o2 = oid_n(1), oid_n(2)
    engine = script_engine(seed)
    engine.policy.script = [([("c1", o1)], {}),
                            ([("c1", o2)], {"c1": [(o1, "pickup"), (o2, "pickup"), (o2, "dropoff"), (o1, "dropoff")]})]
    place(engine, "r1", xy(12, 12), 5000, 0)
    place(engine, "r1", xy(14, 12), 5000, 0)
    assert engine.get_courier("c1") == {
        "courier_id": "c1", "status": "to_pickup", "location": xy(20, 20), "order_id": o1,
        "delivered_count": 0, "capacity": 2, "order_ids": [o1, o2],
        "route": [P(o1), P(o2), D(o2), D(o1)]}
    engine.report("c1", "picked_up", o1, 600)
    status, body = engine.report("c1", "picked_up", o2, 600)
    assert body["courier"] == {
        "courier_id": "c1", "status": "to_dropoff", "location": xy(10, 12), "order_id": o2,
        "delivered_count": 0, "capacity": 2, "order_ids": [o1, o2], "route": [D(o2), D(o1)]}
    assert engine.get_order(o1)["status"] == engine.get_order(o2)["status"] == "picked_up"
    status, body = engine.report("c1", "delivered", o2, 700)
    assert body["courier"]["location"] == xy(14, 12) and body["courier"]["delivered_count"] == 1
    assert body["courier"]["order_ids"] == [o1] and body["courier"]["order_id"] == o1


# --------------------------------------------------------------------------- shared travel

def test_leg_pay_worked_example(script_engine):
    # c1 (capacity 3) starts 3 blocks from r1 and carries three orders: P1 P2 P3 D1 D2 D3.
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 3)}, caps={"c1": 3})
    o1, o2, o3 = oid_n(1), oid_n(2), oid_n(3)
    engine = script_engine(seed)
    engine.policy.script = [
        ([("c1", o1)], {}),
        ([("c1", o2)], {"c1": [(o1, "pickup"), (o2, "pickup"), (o1, "dropoff"), (o2, "dropoff")]}),
        ([("c1", o3)], {"c1": [(o1, "pickup"), (o2, "pickup"), (o3, "pickup"),
                               (o1, "dropoff"), (o2, "dropoff"), (o3, "dropoff")]}),
    ]
    place(engine, "r1", xy(7, 0), 5000, 0)
    place(engine, "r1", xy(10, 0), 5000, 0)
    place(engine, "r1", xy(10, 5), 1000, 0)
    # The trip to the first pickup has nobody on board: it pays nothing. Pickups at one place: 0.
    for oid in (o1, o2, o3):
        assert engine.report("c1", "picked_up", oid, 60)[0] == 200
    assert engine._pay == {o1: 0, o2: 0, o3: 0}
    # P3 -> D1: 7 blocks, 3 on board: floor(70 / 3) = 23 each (one agora lost to the floor).
    assert engine.report("c1", "delivered", o1, 200)[0] == 200
    # D1 -> D2: 3 blocks, 2 on board: 15 each. D2 -> D3: 5 blocks, 1 on board: 50.
    assert engine.report("c1", "delivered", o2, 260)[0] == 200
    assert engine.report("c1", "delivered", o3, 360)[0] == 200
    entries = engine.ledger()["entries"]
    assert [(e["order_id"], e["courier"]) for e in entries] == [
        (o1, 600 + 23), (o2, 600 + 23 + 15), (o3, 300)]   # o3: min(600 + 88, 1000 - 700)
    assert entries[2] == {"order_id": o3, "courier_id": "c1", "restaurant_id": "r1", "price": 1000,
                          "restaurant": 700, "courier": 300, "platform": 0}
    assert engine.summary()["courier_total"] == 623 + 638 + 300


def test_capacity_one_pay_equals_stage_one():
    rng = random.Random(3)
    seed = random_world(rng, 20, 12)
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 300, day=4 * 3600))
    sim.run_until(4 * 3600 + 7200)
    entries = engine.ledger(limit=200)["entries"]
    assert len(entries) > 50
    for e in entries:
        order = engine.get_order(e["order_id"])
        r = engine.restaurants[order["restaurant_id"]]["location"]
        stage1 = min(600 + 10 * blocks(r, order["dropoff"]), e["price"] - e["price"] * 70 // 100)
        assert e["courier"] == stage1


@pytest.mark.parametrize("world_seed", [5, 6])
def test_shared_pay_matches_the_legs_the_couriers_travelled(world_seed):
    rng = random.Random(world_seed)
    seed = random_world(rng, 15, 10, 150, 250, caps=(1, 4))
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 500, day=3 * 3600, reach=20))
    sim.run_until(3 * 3600 + 7200)
    check_invariants(engine)
    pay = expected_pay(sim)
    entries = engine.ledger(limit=10 ** 9)["entries"]
    assert len(entries) > 100
    shared = 0
    for e in entries:
        restaurant = e["price"] * 70 // 100
        assert e["courier"] == min(600 + pay[e["order_id"]], e["price"] - restaurant)
        order = engine.get_order(e["order_id"])
        r = engine.restaurants[order["restaurant_id"]]["location"]
        shared += pay[e["order_id"]] != 10 * blocks(r, order["dropoff"])
    assert shared > 0   # some orders really shared legs


# --------------------------------------------------------------------------- as_of

def test_order_as_of_boundaries():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10), "c2": (300, 300)}),
                    policy="reference")
    a = place(engine, "r1", xy(10, 20), 5000, 100)[1]["order"]
    oid = a["order_id"]
    assert engine.get_order(oid, as_of=99) is None
    at100 = engine.get_order(oid, as_of=100)
    assert at100 == engine.get_order(oid) and at100["status"] == "dispatched"
    assert engine.report("c1", "picked_up", oid, 700)[0] == 200
    assert engine.report("c1", "delivered", oid, 900)[0] == 200
    full = engine.get_order(oid)
    assert engine.get_order(oid, as_of=900) == full            # as_of = max_at
    assert engine.get_order(oid, as_of=899) == dict(full, status="picked_up", delivered_at=None)
    assert engine.get_order(oid, as_of=700) == dict(full, status="picked_up", delivered_at=None)
    assert engine.get_order(oid, as_of=699) == dict(full, status="dispatched", picked_up_at=None,
                                                     delivered_at=None)
    assert engine.get_order(oid, as_of=100)["courier_id"] == "c1"
    # An order dispatched later than as_of shows no courier.
    b = place(engine, "r1", xy(10, 30), 5000, 950)[1]["order"]
    bid = b["order_id"]
    engine.tick(2000)
    order = engine.get_order(bid)
    assert order["dispatched_at"] is not None and order["dispatched_at"] >= 950
    if order["dispatched_at"] > 950:
        assert engine.get_order(bid, as_of=950)["courier_id"] is None
    assert engine.get_order(bid, as_of=949) is None
    assert engine.get_order("nope", as_of=5) is None


def test_order_as_of_before_its_dispatch_has_no_courier():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10)}), policy="reference")
    a = place(engine, "r1", xy(10, 10), 5000, 0)[1]["order"]["order_id"]
    b = place(engine, "r1", xy(10, 10), 5000, 10)[1]
    bid = b["order"]["order_id"]
    assert b["dispatches"] == []
    engine.report("c1", "picked_up", a, 600)
    body = engine.report("c1", "delivered", a, 600)[1]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": bid}]
    assert engine.get_order(bid, as_of=599) == dict(engine.get_order(bid), status="placed",
                                                     courier_id=None, dispatched_at=None)
    assert engine.get_order(bid, as_of=600)["courier_id"] == "c1"


def test_summary_as_of_penalty_boundary_and_delivery():
    engine = Engine(make_seed({"r1": ((10, 10), 0)}, {"c1": (10, 10)}), policy="reference")
    order = place(engine, "r1", xy(10, 10), 9001, 0)[1]["order"]
    oid, promised_by = order["order_id"], order["promised_by"]
    engine.tick(promised_by + 5000)
    assert engine.summary(as_of=promised_by + 1800)["value"] == 0
    assert engine.summary(as_of=promised_by + 1801)["value"] == -4500
    assert engine.summary()["value"] == -4500
    engine.report("c1", "picked_up", oid, promised_by + 5000)
    engine.report("c1", "delivered", oid, promised_by + 6000)
    s = engine.summary(as_of=promised_by + 5999)
    assert (s["at"], s["accepted"], s["delivered"], s["value"], s["courier_total"]) == (
        promised_by + 5999, 1, 0, -4500, 0)
    s = engine.summary(as_of=promised_by + 6000)
    assert s == engine.summary() and s["delivered"] == 1 and s["value"] == -4500
    assert engine.summary(as_of=0) == {"at": 0, "accepted": 1, "delivered": 0, "value": 0,
                                       "restaurant_total": 0, "courier_total": 0, "platform_total": 0}


def test_summary_and_orders_as_of_reproduce_the_day_as_it_stood():
    rng = random.Random(21)
    seed = random_world(rng, 15, 8, 100, 300, caps=(1, 3))
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 260, day=3 * 3600, reach=25))
    seen = {}

    def before(t):
        # Everything at max_at has happened once the next request is later.
        if t > engine.max_at and engine.max_at not in seen and rng.random() < 0.15:
            orders = {}
            page = engine.list_orders(limit=200)
            while True:
                for o in page["orders"]:
                    orders[o["order_id"]] = o
                if not page["has_more"]:
                    break
                page = engine.list_orders(limit=200, after=page["orders"][-1]["order_id"])
            seen[engine.max_at] = (engine.summary(), orders)

    sim.before = before
    sim.run_until(3 * 3600 + 3 * 3600)
    assert len(seen) > 20
    for at, (summary, orders) in seen.items():
        assert engine.summary(as_of=at) == summary
        for oid in engine.orders:
            assert engine.get_order(oid, as_of=at) == orders.get(oid)
    assert engine.summary(as_of=engine.max_at) == engine.summary()


# --------------------------------------------------------------------------- policy (I8)

def test_three_quarters_threshold():
    # Courier 100 blocks (2000 s) from the restaurants; the order goes from the restaurant to its
    # own location (no ride). late = 2000 - prep - 900.
    seed = make_seed({"rA": ((100, 0), 650), "rB": ((100, 0), 649)}, {"c1": (0, 0)})
    assert place(Engine(seed, policy="reference"), "rA", xy(100, 0), 7200, 0)[0] == 201  # 5400
    status, body = place(Engine(seed, policy="reference"), "rB", xy(100, 0), 7200, 0)   # 5396
    assert (status, body["error"]["code"]) == (409, "no_capacity")


def test_refusal_does_not_raise_max_at_or_consume_an_id():
    engine = Engine(make_seed({"r1": ((399, 399), 300)}, {"c1": (0, 0)}), policy="reference")
    status, body = place(engine, "r1", xy(399, 399), 5000, 50)
    assert (status, body["error"]["code"]) == (409, "no_capacity")
    assert engine.max_at == 0 and engine.summary()["accepted"] == 0
    assert engine.tick(10)[0] == 200
    assert place(Engine(make_seed({"r1": ((0, 0), 300)}, {"c1": (0, 0)}), policy="reference"),
                 "r1", xy(1, 1), 5000, 0)[1]["order"]["order_id"] == "o000001"


def test_stale_time():
    engine = Engine(make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)}), policy="reference")
    assert engine.tick(100)[0] == 200
    before = engine.to_state()
    assert place(engine, "r1", xy(30, 18), 8400, 99)[1]["error"]["code"] == "stale_time"
    assert engine.tick(99)[1]["error"]["code"] == "stale_time"
    assert engine.report("c1", "picked_up", "o000001", 99)[1]["error"]["code"] == "stale_time"
    assert engine.to_state() == before
    assert engine.tick(100)[0] == 200
    assert place(engine, "r1", xy(30, 18), 8400, 100)[0] == 201


def test_capacity_lets_a_courier_carry_two_orders_from_one_restaurant():
    # One courier (capacity 2) at r1; two orders from r1 to nearby drop-offs. Carried together
    # both are on time; one after the other the second would be late.
    engine = Engine(make_seed({"r1": ((0, 0), 300)}, {"c1": (0, 0)}, caps={"c1": 2}), policy="reference")
    a = place(engine, "r1", xy(30, 0), 5000, 0)[1]
    oa = a["order"]["order_id"]
    b = place(engine, "r1", xy(0, 30), 5000, 0)[1]
    ob = b["order"]["order_id"]
    assert b["dispatches"] == [{"courier_id": "c1", "order_id": ob}]
    # The plan picks B up right after A (pickup at the earliest position), then drops it first:
    # P_A P_B D_B D_A has the highest rise and the earliest positions among equal rises.
    assert b["routes"][0]["stops"][:2] == [P(oa), P(ob)]
    check_invariants(engine)


def test_pickup_and_dropoff_tie_break_takes_the_earliest_positions():
    # Everything at one point, long prep: every placement is on time, so all positions tie.
    engine = Engine(make_seed({"r1": ((50, 50), 3000)}, {"c1": (50, 50)}, caps={"c1": 2}),
                    policy="reference")
    a = place(engine, "r1", xy(50, 50), 5000, 0)[1]["order"]["order_id"]
    b = place(engine, "r1", xy(50, 50), 5000, 1)[1]["order"]["order_id"]
    # On its way to P_a: B's pickup goes right after it, its dropoff right after its pickup.
    assert engine.get_courier("c1")["route"] == [P(a), P(b), D(b), D(a)]
    c = place(engine, "r1", xy(50, 50), 5000, 2)[1]["order"]["order_id"]
    assert engine.policy.plans["c1"] == [(a, "pickup"), (c, "pickup"), (c, "dropoff"), (b, "pickup"),
                                         (b, "dropoff"), (a, "dropoff")]
    # c is planned, not dispatched (no room); the route is the held stops in plan order.
    assert engine.get_courier("c1")["route"] == [P(a), P(b), D(b), D(a)]
    assert engine.get_order(c)["status"] == "placed"


def test_reporter_without_room_moves_its_next_stop_to_the_front_of_its_plan():
    engine = Engine(make_seed({"r1": ((50, 50), 3000)}, {"c1": (50, 50)}, caps={"c1": 2}),
                    policy="reference")
    a = place(engine, "r1", xy(50, 50), 5000, 0)[1]["order"]["order_id"]
    b = place(engine, "r1", xy(50, 50), 5000, 1)[1]["order"]["order_id"]
    c = place(engine, "r1", xy(50, 50), 5000, 2)[1]["order"]["order_id"]
    status, body = engine.report("c1", "picked_up", a, 3000)
    assert status == 200 and body["dispatches"] == []
    # The plan was (c P, c D, b P, b D, a D) after the stop left it; c is not held, so the
    # courier's next stop (b's pickup) moves to the front.
    assert body["courier"]["route"] == [P(b), D(b), D(a)]
    assert engine.policy.plans["c1"][0] == (b, "pickup")
    check_invariants(engine)


def test_rule_4_net_with_capacity_uses_a_courier_holding_nothing(script_engine):
    # c2 is nearer but holds an order (room for one more): it is not idle. c1 holds nothing.
    seed = make_seed({"r1": ((10, 10), 600)}, {"c1": (200, 200), "c2": (10, 10)}, caps={"c2": 2})
    o1, o2 = oid_n(1), oid_n(2)
    engine = script_engine(seed)
    engine.policy.script = [([("c2", o1)], {}), ([], {})]
    place(engine, "r1", xy(10, 10), 5000, 0)
    order = place(engine, "r1", xy(10, 11), 5000, 0)[1]["order"]
    assert engine.tick(order["promised_by"])[1]["dispatches"] == []
    status, body = engine.tick(order["promised_by"] + 1)
    assert body == {"dispatches": [{"courier_id": "c1", "order_id": o2}],
                    "routes": [{"courier_id": "c1", "stops": [P(o2), D(o2)]}]}
    assert engine.policy.forgotten == [o2] and engine.policy.net == [("c1", o2)]
    assert engine.stats()["net_dispatches"] == 1


def test_rule_4_net_takes_an_order_out_of_the_reference_plans():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10), "c2": (60, 10)}),
                    policy="reference")
    a = place(engine, "r1", xy(10, 10), 5000, 0)[1]["order"]["order_id"]
    b = place(engine, "r1", xy(10, 10), 5000, 1)[1]
    bid = b["order"]["order_id"]
    assert b["dispatches"] == []
    assert engine.policy.plans["c1"] == [(a, "pickup"), (a, "dropoff"), (bid, "pickup"), (bid, "dropoff")]
    promised_by = b["order"]["promised_by"]
    assert engine.tick(promised_by)[1]["dispatches"] == []
    body = engine.tick(promised_by + 1)[1]
    assert body["dispatches"] == [{"courier_id": "c2", "order_id": bid}]
    assert engine.policy.plans == {"c1": [(a, "pickup"), (a, "dropoff")],
                                   "c2": [(bid, "pickup"), (bid, "dropoff")]}
    engine.report("c1", "picked_up", a, promised_by + 2)
    assert engine.report("c1", "delivered", a, promised_by + 3)[1]["dispatches"] == []
    check_invariants(engine)
    # The policy state survives a round trip in that shape.
    again = Engine.from_state(json.loads(json.dumps(engine.to_state())))
    assert again.to_state() == engine.to_state()


@pytest.mark.parametrize("caps", [(1, 1), (2, 2), (1, 4)])
def test_reference_keeps_invariants_on_a_followed_day(caps):
    rng = random.Random(7)
    seed = random_world(rng, 30, 20, 100, 300, caps=caps)
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 900, day=4 * 3600))
    sim.run_until(4 * 3600 + 7200)
    check_invariants(engine)
    check_responses(sim.log)
    summary = engine.summary()
    assert summary["accepted"] > 0 and summary["delivered"] == summary["accepted"]
    net = engine.stats()["net_dispatches"]
    print(f"\n[caps {caps}] accepted {summary['accepted']}, value {summary['value']}, net {net}")
    if caps == (1, 1):
        # With capacity 1 a plan never puts an undispatched order before a held stop, so in a
        # world that follows the routes the plan is exact and the net never fires.
        assert net == 0


def test_reference_plans_an_order_between_the_held_stops_of_a_full_courier():
    # The plan's capacity test counts orders on board, while a dispatch needs room among the
    # orders held. c1 (capacity 2) waits at r1 for A and B (long prep). C's pickup fits right
    # after A's pickup with 2 on board, so the plan puts it there, but c1 already holds 2 orders:
    # C is dispatched only when c1 has room, after its first delivery.
    engine = Engine(make_seed({"r1": ((0, 0), 1000)}, {"c1": (0, 0), "c2": (300, 0)}, caps={"c1": 2}),
                    policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    b = place(engine, "r1", xy(5, 0), 9000, 1)[1]["order"]["order_id"]
    c = place(engine, "r1", xy(5, 0), 9000, 2)[1]
    oc = c["order"]["order_id"]
    assert engine.get_courier("c1")["order_ids"] == [a, b]
    assert engine.get_courier("c1")["route"] == [P(a), P(b), D(b), D(a)]
    assert c["dispatches"] == [] and c["routes"] == []
    assert engine.policy.plans["c1"] == [(a, "pickup"), (oc, "pickup"), (oc, "dropoff"), (b, "pickup"),
                                         (b, "dropoff"), (a, "dropoff")]
    body = engine.report("c1", "picked_up", a, 1000)[1]
    assert body["dispatches"] == [] and body["courier"]["route"] == [P(b), D(b), D(a)]
    body = engine.report("c1", "picked_up", b, 1001)[1]
    assert body["dispatches"] == [] and body["courier"]["route"] == [D(b), D(a)]
    body = engine.report("c1", "delivered", b, 1101)[1]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": oc}]
    assert body["courier"]["route"] == [P(oc), D(oc), D(a)]
    check_invariants(engine)


@pytest.mark.parametrize("world_seed, n_rest, n_cour, lo, hi, n_orders, span, reach, caps", [
    (1, 30, 12, 0, 399, 400, 6 * 3600, 40, (1, 4)),     # spread out: short plans, many refusals
    (2, 8, 6, 150, 250, 400, 3 * 3600, 15, (1, 4)),     # dense city: long plans, many ties
    (3, 5, 4, 200, 205, 300, 2 * 3600, 2, (2, 4)),      # nearly one point: plans of dozens
    (4, 30, 15, 100, 300, 500, 4 * 3600, 30, (1, 2)),
    (8, 10, 6, 150, 250, 400, 2 * 3600, 20, (1, 1)),    # capacity 1
])
def test_pruned_placement_matches_unpruned_reading(monkeypatch, world_seed, n_rest, n_cour, lo, hi,
                                                   n_orders, span, reach, caps):
    rng = random.Random(world_seed)
    seed = random_world(rng, n_rest, n_cour, lo, hi, caps=caps)
    orders = random_orders(rng, seed, n_orders, day=span, reach=reach)
    for policy_name, unpruned in sorted(UNPRUNED.items()):
        monkeypatch.setitem(policy_module.POLICIES, unpruned.name, unpruned)
        logs = []
        for name in (policy_name, unpruned.name):
            sim = Sim(Engine(seed, policy=name), orders)
            sim.run_until(span + 4 * 3600)
            check_invariants(sim.engine)
            logs.append(sim.log)
        assert logs[0] == logs[1], policy_name
        accepted = sum(1 for e in logs[0] if e[0] == "order" and e[-2] == 201)
        print(f"\n[world {world_seed}, {policy_name}] accepted {accepted} of {n_orders}")
        assert accepted > 0


def test_every_registered_policy_has_an_unpruned_cross_check():
    assert sorted(UNPRUNED) == sorted(policy_module.POLICIES)


def test_policy_env_var_selects_and_rejects(monkeypatch):
    seed = make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)})
    assert policy_module.DEFAULT_POLICY == "idle-takes-over-late"     # S2-E3
    monkeypatch.delenv("DISPATCH_POLICY", raising=False)
    assert Engine(seed).policy.name == "idle-takes-over-late"
    monkeypatch.setenv("DISPATCH_POLICY", "")
    assert Engine(seed).policy.name == "idle-takes-over-late"
    monkeypatch.setenv("DISPATCH_POLICY", "reference")     # the starting policy stays selectable
    assert Engine(seed).policy.name == "reference"
    monkeypatch.setenv("DISPATCH_POLICY", "idle-takes-over")     # experiment S2-E1
    assert Engine(seed).policy.name == "idle-takes-over"
    monkeypatch.setenv("DISPATCH_POLICY", "least-delay")     # stage-1 experiment, not carried (I9)
    with pytest.raises(ValueError):
        Engine(seed)


# --------------------------------------------------------------------------- S2-E1 idle-takes-over

class LiteralIdleTakesOverPolicy(ReferencePolicy):
    """S2-E1 read literally from checks/measure/ledger.md: for each courier that holds no order
    and has an empty plan, every other plan is walked again from its start state (no
    impossibility tests), every candidate is listed, and the best is taken."""

    name = "literal-idle-takes-over"
    gains_only = False

    def __init__(self, engine):
        super().__init__(engine)
        self.takeovers = 0

    def dispatch(self, at, reporter):
        out, routes = super().dispatch(at, reporter)
        engine = self.engine
        taken = [oid for _, oid in out]
        takers = [cid for cid in engine.courier_ids
                  if not self.plans[cid] and not engine.couriers[cid]["order_ids"]]
        for c in takers:
            cloc = engine.couriers[c]["location"]
            candidates = []
            for k in engine.courier_ids:
                if k == c or not self.plans[k]:
                    continue
                courier = engine.couriers[k]
                loc = courier["location"]
                stops = list(self.plans[k])
                if courier["departed_at"] is None:
                    t = at
                else:
                    oid, action = stops.pop(0)
                    stop = stop_loc(engine, oid, action)
                    t = courier["departed_at"] + travel_seconds(loc, stop)
                    if action == "pickup":
                        t = max(t, engine.orders[oid]["ready_at"])
                    t = max(t, at)
                    loc = stop
                for oid, action in stops:
                    stop = stop_loc(engine, oid, action)
                    t += travel_seconds(loc, stop)
                    loc = stop
                    order = engine.orders[oid]
                    if action == "pickup":
                        t = max(t, order["ready_at"])
                    elif order["status"] == "placed" and oid not in taken:
                        rloc = engine.restaurants[order["restaurant_id"]]["location"]
                        arr_c = (max(at + travel_seconds(cloc, rloc), order["ready_at"])
                                 + travel_seconds(rloc, order["dropoff"]))
                        if arr_c < t:
                            gain = (late_value(order["price"], arr_c - order["promised_by"])
                                    - late_value(order["price"], t - order["promised_by"]))
                            if gain > 0 or not self.gains_only:
                                candidates.append((-gain, arr_c - t, oid, k))
            if not candidates:
                continue
            _, _, oid, k = min(candidates)
            self.plans[k].remove((oid, "pickup"))
            self.plans[k].remove((oid, "dropoff"))
            self._planned[k] -= 1
            self._drop_comp(k)
            self.plans[c] = [(oid, "pickup"), (oid, "dropoff")]
            self._owner[oid] = c
            self._drop_comp(c)
            out.append((c, oid))
            routes[c] = [(oid, "pickup"), (oid, "dropoff")]
            taken.append(oid)
            self.takeovers += 1
        return out, routes


class LiteralIdleTakesOverLatePolicy(LiteralIdleTakesOverPolicy):
    """S2-E3 read literally: S2-E1 with candidates of positive value gain only."""

    name = "literal-idle-takes-over-late"
    gains_only = True


def test_an_idle_courier_takes_a_planned_order_in_the_same_response():
    # c1 (capacity 1) holds A. B is on time on c1 (after A, dropoff at 900) and on c2 (701), so
    # both rises equal the price; the reference plans B behind A on c1 (lowest courier_id) and
    # leaves c2 idle. S2-E1: c2 holds nothing, has an empty plan and delivers B sooner, so it
    # takes B in the response that accepts it.
    seed = make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 0), "c2": (10, 0)})
    runs = {}
    for name in ("reference", "idle-takes-over", "idle-takes-over-late"):
        engine = Engine(seed, policy=name)
        a = place(engine, "r1", xy(5, 0), 9000, 0)[1]
        oa = a["order"]["order_id"]
        assert a["dispatches"] == [{"courier_id": "c1", "order_id": oa}]
        status, b = place(engine, "r1", xy(5, 0), 9000, 1)
        assert status == 201 and b["order"]["promised_by"] == 1601
        runs[name] = (engine, oa, b)
    engine, oa, b = runs["reference"]
    ob = b["order"]["order_id"]
    assert b["dispatches"] == [] and b["routes"] == []
    assert engine.policy.plans["c1"] == [(oa, "pickup"), (oa, "dropoff"), (ob, "pickup"), (ob, "dropoff")]
    engine, oa, b = runs["idle-takes-over"]
    assert b["dispatches"] == [{"courier_id": "c2", "order_id": ob}]
    assert b["routes"] == [{"courier_id": "c2", "stops": [P(ob), D(ob)]}]
    assert engine.policy.plans["c1"] == [(oa, "pickup"), (oa, "dropoff")]
    assert engine.policy.plans["c2"] == [(ob, "pickup"), (ob, "dropoff")]
    assert engine.get_courier("c2")["route"] == [P(ob), D(ob)]
    check_invariants(engine)
    again = Engine.from_state(json.loads(json.dumps(engine.to_state())), policy="idle-takes-over")
    assert again.to_state() == engine.to_state()
    # S2-E3: B is on time either way, so the value gain is 0 and the take-over is skipped; B
    # stays behind A on c1, as with the reference.
    engine, oa, b = runs["idle-takes-over-late"]
    assert b["dispatches"] == [] and b["routes"] == []
    assert engine.policy.plans["c1"] == [(oa, "pickup"), (oa, "dropoff"), (ob, "pickup"), (ob, "dropoff")]
    assert engine.policy.plans["c2"] == []


@pytest.mark.parametrize("world_seed, n_rest, n_cour, lo, hi, n_orders, span, reach, caps, busy", [
    (31, 20, 10, 100, 300, 600, 3 * 3600, 25, (1, 4), False),
    (32, 8, 6, 150, 250, 500, 2 * 3600, 15, (1, 3), True),     # overloaded: nobody is ever free
    (33, 30, 20, 0, 399, 500, 4 * 3600, 40, (1, 1), False),    # capacity 1
    (34, 5, 4, 200, 205, 300, 2 * 3600, 2, (2, 4), False),     # nearly one point
])
def test_idle_takes_over_matches_its_literal_reading(monkeypatch, world_seed, n_rest, n_cour, lo, hi,
                                                     n_orders, span, reach, caps, busy):
    monkeypatch.setitem(policy_module.POLICIES, LiteralIdleTakesOverPolicy.name, LiteralIdleTakesOverPolicy)
    monkeypatch.setitem(policy_module.POLICIES, LiteralIdleTakesOverLatePolicy.name,
                        LiteralIdleTakesOverLatePolicy)
    rng = random.Random(world_seed)
    seed = random_world(rng, n_rest, n_cour, lo, hi, caps=caps)
    orders = random_orders(rng, seed, n_orders, day=span, reach=reach)
    late = []
    for name in ("idle-takes-over-late", LiteralIdleTakesOverLatePolicy.name):
        sim = Sim(Engine(seed, policy=name), orders)
        sim.run_until(span + 4 * 3600)
        check_invariants(sim.engine)
        check_responses(sim.log)
        late.append(sim)
    assert late[0].log == late[1].log
    print(f"\n[world {world_seed}] S2-E3 take-overs {late[1].engine.policy.takeovers}, "
          f"value {late[0].engine.summary()['value']}")
    sims = []
    for name in ("idle-takes-over", LiteralIdleTakesOverPolicy.name):
        sim = Sim(Engine(seed, policy=name), orders)
        sim.run_until(span + 4 * 3600)
        check_invariants(sim.engine)
        check_responses(sim.log)
        sims.append(sim)
    assert sims[0].log == sims[1].log
    engine = sims[0].engine
    summary = engine.summary()
    net = engine.stats()["net_dispatches"]
    takeovers = sims[1].engine.policy.takeovers
    print(f"\n[world {world_seed}] accepted {summary['accepted']} of {n_orders}, "
          f"take-overs {takeovers}, net {net}, value {summary['value']}")
    # On the overloaded day no courier ever holds nothing with an empty plan, so the step
    # never fires there; the day still checks that it changes nothing.
    assert (takeovers == 0) if busy else (takeovers > 0)
    assert summary["delivered"] == summary["accepted"]
    if caps == (1, 1):
        assert net == 0     # plans stay exact with capacity 1, as for the reference


# --------------------------------------------------------------------------- lists, ledger, copies

def test_list_orders_and_ledger_paging():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10), "c2": (12, 10)}),
                    policy="reference")
    ids = [place(engine, "r1", xy(10, 10), 5000, at)[1]["order"]["order_id"] for at in (0, 5, 5, 9)]
    assert ids == ["o000001", "o000002", "o000003", "o000004"]
    page = engine.list_orders(limit=2)
    assert [o["order_id"] for o in page["orders"]] == ids[:2] and page["has_more"] is True
    page = engine.list_orders(limit=2, after=ids[1])
    assert [o["order_id"] for o in page["orders"]] == ids[2:] and page["has_more"] is False
    assert engine.list_orders(after="o424242") is None
    assert engine.ledger(after="o000777") is None
    assert engine.ledger() == {"entries": [], "has_more": False}


def test_reads_return_copies():
    engine = Engine(make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)}), policy="reference")
    oid = place(engine, "r1", xy(30, 18), 8400, 3605)[1]["order"]["order_id"]
    engine.get_order(oid)["dropoff"]["x"] = 0
    c = engine.get_courier("c1")
    c["location"]["x"] = 0
    c["order_ids"].append("x")
    c["route"].append("x")
    engine.list_couriers()["couriers"][0]["route"][0]["action"] = "dropoff"
    engine.get_order(oid, as_of=3605)["dropoff"]["y"] = 0
    assert engine.get_order(oid)["dropoff"] == xy(30, 18)
    assert engine.get_courier("c1")["location"]["x"] == 3
    assert engine.get_courier("c1")["order_ids"] == [oid]
    assert engine.get_courier("c1")["route"] == [P(oid), D(oid)]
    assert engine.get_order("nope") is None and engine.get_courier("nope") is None


# --------------------------------------------------------------------------- state

@pytest.mark.parametrize("policy_name", sorted(policy_module.POLICIES))
def test_state_round_trip_mid_day_gives_identical_later_behaviour(policy_name):
    rng = random.Random(11)
    seed = random_world(rng, 40, 25, caps=(1, 4))
    orders = random_orders(rng, seed, 900, day=8 * 3600)
    end = 8 * 3600 + 7200
    sim_a = Sim(Engine(seed, policy=policy_name), orders)
    sim_a.run_until(4 * 3600 + 17)
    state = json.loads(json.dumps(sim_a.engine.to_state()))
    assert state["version"] == 2
    sim_b = Sim(Engine.from_state(state, policy=policy_name), orders)
    sim_b.set_state(sim_a.state())
    assert sim_b.engine.to_state() == sim_a.engine.to_state()
    mark = len(sim_a.log)
    sim_a.run_until(end)
    sim_b.run_until(end)
    assert sim_a.log[mark:] == sim_b.log and len(sim_b.log) > 100
    assert sim_b.engine.to_state() == sim_a.engine.to_state()


def test_from_state_rejects_foreign_documents():
    for doc in ({}, {"version": 2}, {"version": 99}, [], {"version": 2, "seed": 3}, {"version": 1}):
        with pytest.raises(ValueError):
            Engine.from_state(doc)
    engine = Engine(make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)}, caps={"c1": 2}), policy="reference")
    place(engine, "r1", xy(30, 18), 8400, 3605)
    good = engine.to_state()
    for mutate in (
        lambda s: s["couriers"][0].update(route=[]),
        lambda s: s["couriers"][0].update(departed_at=None),
        lambda s: s["couriers"][0].update(order_ids=[]),
        lambda s: s["policy"]["state"]["plans"].update(c1=[]),
        lambda s: s["pay"].append(["o000001", 5]),
    ):
        doc = copy.deepcopy(good)
        mutate(doc)
        with pytest.raises(ValueError):
            Engine.from_state(doc)


def load_stage1_engine():
    """The frozen stage-1 engine, imported from stage-1/app under another package name."""
    name = "stage1_app"
    if name not in sys.modules:
        root = STAGE_DIR.parent / "stage-1" / "app"
        spec = importlib.util.spec_from_file_location(name, root / "__init__.py",
                                                      submodule_search_locations=[str(root)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return importlib.import_module(name + ".engine").Engine


def without_routes(log):
    out = []
    for entry in log:
        body = entry[-1]
        if isinstance(body, dict) and "routes" in body:
            body = {k: v for k, v in body.items() if k != "routes"}
            if "courier" in body:
                c = body["courier"]
                body["courier"] = {k: c[k] for k in ("courier_id", "status", "location", "order_id",
                                                     "delivered_count")}
        out.append(entry[:-1] + (body,))
    return out


def test_capacity_one_day_matches_the_frozen_stage_one_reference():
    Stage1Engine = load_stage1_engine()
    rng = random.Random(12)
    seed = random_world(rng, 30, 15, 50, 350)
    orders = random_orders(rng, seed, 700, day=6 * 3600, reach=30)
    seed1 = copy.deepcopy(seed)
    for c in seed1["couriers"]:
        c.pop("capacity")
    sim1 = Sim(Stage1Engine(seed1, policy="reference"), orders)
    sim2 = Sim(Engine(seed, policy="reference"), orders)
    sim1.run_until(6 * 3600 + 7200)
    sim2.run_until(6 * 3600 + 7200)
    assert without_routes(sim2.log) == sim1.log
    assert sim2.engine.ledger(limit=10 ** 9) == sim1.engine.ledger(limit=10 ** 9)
    assert sim2.engine.summary() == sim1.engine.summary()


def test_stage_one_state_converts_and_the_day_continues():
    Stage1Engine = load_stage1_engine()
    rng = random.Random(13)
    seed = random_world(rng, 30, 15, 50, 350)
    orders = random_orders(rng, seed, 800, day=6 * 3600, reach=30)
    seed1 = copy.deepcopy(seed)
    for c in seed1["couriers"]:
        c.pop("capacity")
    sim1 = Sim(Stage1Engine(seed1, policy="reference"), orders)
    # Cut the day where couriers are in every state and some stage-1 queue is not empty.
    for cut in range(3600 + 7, 6 * 3600, 307):
        sim1.run_until(cut)
        state1 = json.loads(json.dumps(sim1.engine.to_state()))
        statuses = [c["status"] for c in state1["couriers"]]
        if ("to_pickup" in statuses and "to_dropoff" in statuses and "idle" in statuses
                and any(state1["policy"]["state"]["queues"].values())):
            break
    else:
        pytest.fail("no cut with every courier state and a queued order")
    assert state1["version"] == 1

    engine = Engine.from_state(state1, policy="reference")
    for c1 in state1["couriers"]:
        c2 = engine.get_courier(c1["courier_id"])
        assert c2["capacity"] == 1
        assert {k: c2[k] for k in ("courier_id", "status", "location", "order_id", "delivered_count")} == c1
        oid = c1["order_id"]
        assert c2["order_ids"] == ([] if oid is None else [oid])
        order = engine.get_order(oid) if oid else None
        if c1["status"] == "to_pickup":
            assert c2["route"] == [P(oid), D(oid)]
            assert engine.couriers[c1["courier_id"]]["departed_at"] == order["dispatched_at"]
        elif c1["status"] == "to_dropoff":
            assert c2["route"] == [D(oid)]
            assert engine.couriers[c1["courier_id"]]["departed_at"] == order["picked_up_at"]
        queue = state1["policy"]["state"]["queues"][c1["courier_id"]]
        tail = [stop for q in queue for stop in ((q, "pickup"), (q, "dropoff"))]
        assert engine.policy.plans[c1["courier_id"]][len(c2["route"]):] == tail
    assert engine.ledger(limit=10 ** 9) == sim1.engine.ledger(limit=10 ** 9)
    assert engine.summary() == sim1.engine.summary()
    check_invariants(engine)

    # The day continues the same way in both, and the converted engine round-trips as version 2.
    sim2 = Sim(engine, orders)
    sim2.set_state(sim1.state())
    mark = len(sim1.log)
    sim1.run_until(6 * 3600 + 7200)
    sim2.run_until(6 * 3600 + 7200)
    assert without_routes(sim2.log) == sim1.log[mark:] and len(sim2.log) > 100
    assert engine.ledger(limit=10 ** 9) == sim1.engine.ledger(limit=10 ** 9)
    assert engine.summary() == sim1.engine.summary()
    assert Engine.from_state(json.loads(json.dumps(engine.to_state()))).to_state() == engine.to_state()


def stage1_state_with_an_unqueued_order(tick_past_promise):
    """A stage-1 state where c1 is on its way to A and B is accepted, undispatched and (after the
    edit) in no queue. With tick_past_promise the day is past B's promised_by."""
    Stage1Engine = load_stage1_engine()
    seed = make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10)})
    e1 = Stage1Engine(seed, policy="reference")
    a = e1.place_order("u1", "r1", xy(10, 10), 5000, 0)[1]["order"]["order_id"]
    b = e1.place_order("u1", "r1", xy(10, 10), 5000, 1)[1]["order"]
    if tick_past_promise:
        assert e1.tick(b["promised_by"] + 1)[1]["dispatches"] == []   # c1 is not idle
    state = json.loads(json.dumps(e1.to_state()))
    assert state["policy"]["state"]["queues"] == {"c1": [b["order_id"]]}
    state["policy"]["state"]["queues"] = {"c1": []}
    return state, a, b


def test_upgrade_places_an_accepted_stage_one_order_that_is_in_no_queue():
    state, a, b = stage1_state_with_an_unqueued_order(tick_past_promise=False)
    engine = Engine.from_state(state, policy="reference")
    assert engine.policy.plans["c1"] == [(a, "pickup"), (a, "dropoff"),
                                         (b["order_id"], "pickup"), (b["order_id"], "dropoff")]
    assert engine.policy.unplanned() == []


def test_upgrade_leaves_an_order_no_plan_can_take_to_the_net():
    state, a, b = stage1_state_with_an_unqueued_order(tick_past_promise=True)
    engine = Engine.from_state(state, policy="reference")
    bid = b["order_id"]
    assert engine.policy.unplanned() == [bid]          # it would leave after promised_by
    assert engine.get_order(bid)["status"] == "placed"
    at = b["promised_by"] + 2
    assert engine.report("c1", "picked_up", a, at)[1]["dispatches"] == []
    body = engine.report("c1", "delivered", a, at)[1]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": bid}]
    assert engine.stats()["net_dispatches"] == 1
    check_invariants(engine)
    assert Engine.from_state(json.loads(json.dumps(engine.to_state()))).to_state() == engine.to_state()


def test_courier_id_ties_compare_as_strings():
    # c10 and c2 are equally placed; "c10" < "c2" as strings.
    engine = Engine(make_seed({"r1": ((100, 100), 600)}, {"c2": (100, 100), "c10": (100, 100)}),
                    policy="reference")
    body = place(engine, "r1", xy(110, 100), 5000, 0)[1]
    assert body["dispatches"] == [{"courier_id": "c10", "order_id": body["order"]["order_id"]}]
    assert [c["courier_id"] for c in engine.list_couriers()["couriers"]] == ["c10", "c2"]


def test_summary_as_of_max_at_is_byte_identical_and_pay_survives_a_mid_leg_round_trip():
    rng = random.Random(17)
    seed = random_world(rng, 15, 8, 150, 250, caps=(2, 4))
    sim = Sim(Engine(seed, policy="reference"), random_orders(rng, seed, 300, day=2 * 3600, reach=20))
    sim.run_until(3600 + 11)
    engine = sim.engine
    assert json.dumps(engine.summary(as_of=engine.max_at)) == json.dumps(engine.summary())
    state = json.loads(json.dumps(engine.to_state()))
    assert any(p > 0 for _, p in state["pay"])           # orders with shared pay mid-leg
    assert any(c["departed_at"] is not None for c in state["couriers"])
    again = Engine.from_state(state)
    assert again._pay == engine._pay and again.to_state() == engine.to_state()


DETERMINISM_SCRIPT = r"""
import hashlib, json, random, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import test_engine as t
rng = random.Random(5)
seed = t.random_world(rng, 25, 15, caps=(1, 4))
sim = t.Sim(t.Engine(seed, policy=sys.argv[3]), t.random_orders(rng, seed, 400, day=4 * 3600))
sim.run_until(4 * 3600 + 7200)
blob = json.dumps([sim.engine.to_state(), [e for e in sim.log]], sort_keys=True)
print(hashlib.sha256(blob.encode()).hexdigest())
"""


@pytest.mark.parametrize("policy_name", sorted(policy_module.POLICIES))
def test_same_calls_give_same_state_across_processes_and_hash_seeds(policy_name):
    digests = []
    for hash_seed in ("1", "2", "random"):
        env = dict(os.environ, PYTHONHASHSEED=hash_seed)
        out = subprocess.run(
            [sys.executable, "-c", DETERMINISM_SCRIPT, str(STAGE_DIR), str(Path(__file__).parent),
             policy_name],
            env=env, capture_output=True, text=True, check=True, timeout=300,
        )
        digests.append(out.stdout.strip())
    assert len(digests[0]) == 64 and len(set(digests)) == 1


# --------------------------------------------------------------------------- performance

@pytest.mark.parametrize("label, lo, hi, span, reach", [
    ("whole map, whole day", 0, 399, 86400, 40),
    ("whole map, 4 h rush", 0, 399, 4 * 3600, 40),
    ("100x100 city, 3 h rush", 150, 249, 3 * 3600, 20),
    ("20x20 city, 2 h rush", 190, 209, 2 * 3600, 5),
])
def test_request_timing_at_largest_size(label, lo, hi, span, reach):
    """200 couriers of capacity 1 to 4, 300 restaurants, 5000 orders, couriers following routes."""
    rng = random.Random(2026)
    seed = random_world(rng, 300, 200, lo, hi, caps=(1, 4))
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 5000, day=span, reach=reach), check=False)
    longest = [0]
    original_dispatch = engine.policy.dispatch

    def dispatch(at, reporter):
        longest[0] = max(longest[0], max(len(p) for p in engine.policy.plans.values()))
        return original_dispatch(at, reporter)

    engine.policy.dispatch = dispatch
    started = time.perf_counter()
    sim.run_until(span + 4 * 3600)
    total = time.perf_counter() - started
    times = sorted(sim.place_times)
    assert len(times) == 5000
    mean = sum(times) / len(times)
    p99 = times[int(0.99 * len(times))]
    every = sorted(sim.request_times)
    summary = engine.summary()
    print(f"\n[{label}] place_order mean {mean * 1000:.2f} ms, p99 {p99 * 1000:.2f} ms, "
          f"max {times[-1] * 1000:.2f} ms; any request max {every[-1] * 1000:.2f} ms; "
          f"day {total:.1f} s; accepted {summary['accepted']}; delivered {summary['delivered']}; "
          f"longest plan {longest[0]} stops; net {engine.stats()['net_dispatches']}")
    check_invariants(engine)
    assert summary["delivered"] == summary["accepted"]
    assert mean < 0.05
    assert every[-1] < 0.25
