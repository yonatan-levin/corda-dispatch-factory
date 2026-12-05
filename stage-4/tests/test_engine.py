"""Unit tests for the stage-4 domain engine and the stage-4 starting policy (no HTTP).

The stage-2 and stage-3 tests carry over (a stage-4 day without cancellations, offline couriers,
undos or two-restaurant orders behaves as stage 3, apart from the new fields and the rule-4 net's
choice of courier, L8); the stage-4 tests follow the shared contract L1-L12."""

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
from app.policy import ReferencePolicy, ReplanScheduledPolicy  # noqa: E402
from app.rules import Traffic, blocks, late_value, leg_share, split_price, split_price2, travel_seconds  # noqa: E402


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


def place(engine, restaurant_id, dropoff, price, at, customer_id="u1", scheduled_for=None, second=None):
    kwargs = {}
    if scheduled_for is not None:   # the frozen stage-1 and stage-2 engines take no scheduled_for
        kwargs["scheduled_for"] = scheduled_for
    if second is not None:          # nor do they (or stage 3) take a second restaurant
        kwargs["second_restaurant_id"] = second
    return engine.place_order(customer_id, restaurant_id, dropoff, price, at, **kwargs)


def table_rate(table, t):
    """J1, written independently of app.rules: the rate of the last entry with from <= t."""
    if not table:
        return 20
    return [e["seconds_per_block"] for e in table if e["from"] <= t][-1]


RUSH = [{"from": 0, "seconds_per_block": 20}, {"from": 3600, "seconds_per_block": 32},
        {"from": 7200, "seconds_per_block": 14}, {"from": 10800, "seconds_per_block": 45},
        {"from": 12600, "seconds_per_block": 20}]
RISING = [{"from": 0, "seconds_per_block": 15}, {"from": 2400, "seconds_per_block": 25},
          {"from": 6000, "seconds_per_block": 40}]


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
        self.left = {}                      # courier_id -> (time, location) it set out from
        self.before = None                  # optional hook: called with the next request's at

    def state(self):
        return (self.next_order, self.next_tick, self.seq, copy.deepcopy(self.events),
                copy.deepcopy(self.route), copy.deepcopy(self.loc), dict(self.pending),
                copy.deepcopy(self.left))

    def set_state(self, st):
        (self.next_order, self.next_tick, self.seq, self.events, self.route, self.loc,
         self.pending, self.left) = copy.deepcopy(st)

    def _leave(self, cid, at):
        oid, action = self.route[cid][0]
        loc = stop_loc(self.engine, oid, action)
        arrive = at + table_rate(self.engine._seed.get("traffic"), at) * blocks(self.loc[cid], loc)
        self.left[cid] = (at, dict(self.loc[cid]))
        if action == "pickup":
            arrive = max(arrive, self.engine.get_order(oid)["ready_at"])
        self.seq += 1
        heapq.heappush(self.events, (arrive, self.seq, cid,
                                     "picked_up" if action == "pickup" else "delivered", oid))
        self.pending[cid] = True

    def _rule_4(self, at):
        """§1 rule 4 after a response to a request at `at`: no courier holds nothing while an
        accepted order is undispatched past its promised_by (< T)."""
        engine = self.engine
        T = getattr(engine, "max_at", at)
        if any(engine.orders[oid]["promised_by"] < T for oid in engine._undispatched):
            # Stage 3 (K1): only couriers on shift at both the request's at and T count (the
            # frozen engines have no shifts).
            eligible = getattr(engine, "eligible", lambda cid, r, t: True)
            assert all(engine.couriers[cid]["order_ids"] or not eligible(cid, at, T)
                       for cid in engine.courier_ids), at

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
                del self.left[cid]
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
                entry = self.orders[self.next_order]
                at, rid, (x, y), price = entry[:4]
                self.next_order += 1
                status, body = place(self.engine, rid, xy(x, y), price, at,
                                     scheduled_for=entry[4] if len(entry) > 4 else None)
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


def random_shifts(rng, seed, share=0.7, day=6 * 3600):
    """Give about `share` of the couriers a shift starting somewhere in [0, day)."""
    seed = copy.deepcopy(seed)
    for c in seed["couriers"]:
        if rng.random() < share:
            start = rng.randrange(0, day)
            c["shift"] = {"start": start, "end": start + rng.randrange(1800, 4 * 3600)}
    return seed


def random_world(rng, n_restaurants, n_couriers, lo=0, hi=399, prep=(300, 1500), caps=(1, 1),
                 traffic=None):
    """Restaurants and couriers uniform in the square [lo, hi]², capacities uniform in caps."""
    restaurants = {
        f"r{i}": ((rng.randint(lo, hi), rng.randint(lo, hi)), rng.randrange(*prep))
        for i in range(1, n_restaurants + 1)
    }
    couriers = {f"c{i}": (rng.randint(lo, hi), rng.randint(lo, hi)) for i in range(1, n_couriers + 1)}
    capacities = {cid: rng.randint(*caps) for cid in couriers}
    seed = make_seed(restaurants, couriers, customers=("u1", "u2"), caps=capacities)
    if traffic is not None:
        seed["traffic"] = copy.deepcopy(traffic)
    return seed


def random_orders(rng, seed, n_orders, day=86400, reach=40, start=0, scheduled=0.0):
    """Orders at uniform times in [start, start + day), drop-offs within `reach` blocks per axis;
    a share `scheduled` of them scheduled for up to 3 h after the earliest allowed time."""
    rests = seed["restaurants"]
    out = []
    for _ in range(n_orders):
        r = rests[rng.randrange(len(rests))]
        x = min(399, max(0, r["location"]["x"] + rng.randint(-reach, reach)))
        y = min(399, max(0, r["location"]["y"] + rng.randint(-reach, reach)))
        at = start + rng.randrange(day)
        order = (at, r["restaurant_id"], (x, y), rng.randrange(1000, 100001))
        if scheduled and rng.random() < scheduled:
            order += (at + r["prep_seconds"] + rng.randrange(0, 3 * 3600),)
        out.append(order)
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
        self.request_ats = []

    def place(self, order, at):
        return True

    def dispatch(self, at, reporter, request_at=None):
        self.calls.append((at, reporter))
        self.request_ats.append(request_at)
        if self.script:
            return self.script.pop(0)
        return [], {}

    def reported(self, courier_id, order_id, action):
        self.reports.append((courier_id, order_id, action))

    def cancelled(self, order_id):
        self.reports.append(("cancelled", order_id))

    def went_offline(self, courier_id, returned, at):
        self.reports.append(("offline", courier_id, list(returned), at))

    def undone(self, courier_id, order_id, action, returned, at):
        self.reports.append(("undo", courier_id, order_id, action, list(returned), at))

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
    """I8 with J9 and L11 read literally: build every candidate plan and value it from scratch."""

    name = "unpruned-reference"

    def _plan_value(self, cid, stops, infos, at):
        """Value of `stops` for cid, or None when the plan is impossible (contract I8, J9, L11)."""
        engine = self.engine
        c = engine.couriers[cid]
        cap = c["capacity"]
        boarded = {}
        for oid in c["order_ids"]:
            o = engine.orders[oid]
            if o["picked_up_at"] is not None or o["second_picked_up_at"] is not None:
                boarded[oid] = True
        on = len(boarded)
        loc = c["location"]
        table = engine._seed.get("traffic")
        shift = c["shift"]
        t, x, y = at, loc["x"], loc["y"]
        if shift is not None:
            t = max(t, shift["start"])      # a plan starts no earlier than the shift
        total = 0
        for k, (oid, action) in enumerate(stops):
            rx, ry, dx, dy, ready, prom, price, r2x, r2y, ready2 = infos[oid]
            pickup = action != "dropoff"
            if action == "pickup":
                sx, sy, sready = rx, ry, ready
            elif action == "second_pickup":
                sx, sy, sready = r2x, r2y, ready2
            else:
                sx, sy, sready = dx, dy, None
            if k == 0 and c["departed_at"] is not None:
                # On its way: the first leg has left already and is not re-checked.
                dep = c["departed_at"]
                t = dep + table_rate(table, dep) * blocks(xy(x, y), xy(sx, sy))
                if pickup:
                    t = max(t, sready)
                t = max(t, at)
            else:
                if pickup and t > prom:
                    return None
                if pickup and shift is not None and t >= shift["end"]:
                    return None     # K2: it would leave for a pickup, held or not, at or after its shift's end
                t = t + table_rate(table, t) * blocks(xy(x, y), xy(sx, sy))
                if pickup:
                    t = max(t, sready)
            if pickup:
                if oid not in boarded:      # on board from the first pickup, counted once (L6)
                    boarded[oid] = True
                    on += 1
            else:
                on -= 1
            if on > cap:
                return None
            if not pickup:
                if t - prom > 1800:
                    return None
                total += late_value(price, t - prom)
            x, y = sx, sy
        return total

    def place(self, order, at, threshold=True):
        new = self._order_info(order)
        oid = order["order_id"]
        infos = dict(self._info)
        infos[oid] = new
        two = order.get("second_restaurant_id") is not None
        variants = ([[(oid, "pickup"), (oid, "second_pickup")], [(oid, "second_pickup"), (oid, "pickup")]]
                    if two else [[(oid, "pickup")]])
        best = None
        for cid in self.engine.courier_ids:
            if self.engine.couriers[cid]["offline"]:
                continue    # an offline courier's plan takes no new order
            plan = list(self.plans[cid])
            s = 1 if self.engine.couriers[cid]["departed_at"] is not None else 0
            old = self._plan_value(cid, plan, infos, at)
            if old is None:
                continue    # R6: a courier whose plan is impossible takes no order
            for p in range(s, len(plan) + 1):
                for q in range(p, len(plan) + 1):         # the dropoff before old stop q
                    for v, pickups in enumerate(variants):  # ties: P1 first, then P2 first
                        cand = plan[:p] + pickups + plan[p:q] + [(oid, "dropoff")] + plan[q:]
                        value = self._plan_value(cid, cand, infos, at)
                        if value is None:
                            continue
                        rise = value - old
                        if best is None or rise > best[0]:
                            best = (rise, cid, p, q, v)
        if best is None or (threshold and self._cannot_accept(best[0], order["price"])):
            return False
        self._record(order, new, best[1], best[2], best[3] + len(variants[0]), best[4])
        return True


class UnprunedReplanScheduledPolicy(ReplanScheduledPolicy):
    """S4-E1 read literally: every value from scratch (I8, J9, L11), every candidate built."""

    name = "unpruned-replan-scheduled"
    _plan_value = UnprunedReferencePolicy._plan_value
    place = UnprunedReferencePolicy.place

    def _value(self, cid, at):
        return self._plan_value(cid, list(self.plans[cid]), self._info, at)


UNPRUNED = {"reference": UnprunedReferencePolicy, "replan-scheduled": UnprunedReplanScheduledPolicy}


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
            assert c["status"] == ("to_dropoff" if route[0]["action"] == "dropoff" else "to_pickup")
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
        if o["status"] == "cancelled":
            assert o["cancelled_at"] is not None and o["courier_id"] is None
        if o["courier_id"] is not None:
            assert not engine.couriers[o["courier_id"]]["offline"] or o["status"] != "dispatched" or (
                o["picked_up_at"] is not None or o["second_picked_up_at"] is not None)
    ledger = engine.ledger(limit=10 ** 9)["entries"]
    assert len({e["order_id"] for e in ledger}) == len(ledger)
    for e in ledger:
        assert e["restaurant"] + e["second_restaurant"] + e["courier"] + e["platform"] == e["price"]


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
                          "picked_up_at", "delivered_at", "scheduled_for", "cancelled_at",
                          "second_restaurant_id", "second_ready_at", "second_picked_up_at", "eta"}
    assert order["scheduled_for"] is None
    assert all(order[k] is None for k in STAGE4_ORDER_KEYS)
    assert list(order)[-5:] == list(STAGE4_ORDER_KEYS) + ["eta"]
    # J6: c1 leaves (3, 40) at 3605, 35 blocks to the restaurant, waits for ready_at, 26 blocks on.
    assert order["eta"] == max(3605 + 20 * 35, 4205) + 20 * 26 == 4825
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
        "delivered_count": 0, "capacity": 4, "order_ids": [], "route": [], "shift": None,
        "offline": False}
    assert list(engine.get_courier("c4")) == ["courier_id", "status", "location", "order_id",
                                              "delivered_count", "capacity", "order_ids", "route",
                                              "shift", "offline"]
    assert engine.list_couriers() == {"couriers": [engine.get_courier(c) for c in ("c1", "c2", "c3", "c4", "c5")]}
    for bad in (0, 5, "2", True, 2.0):
        with pytest.raises(ValueError):
            Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}, caps={"c1": bad}), policy="reference")


def test_a_courier_holds_at_most_its_capacity_and_takes_more_when_it_has_room():
    # One courier of capacity 3 at the restaurant; long prep, so every order is on time with it
    # (within stage 3's 1,800 s dispatch window, so it can be dispatched when placed).
    engine = Engine(make_seed({"r1": ((50, 50), 1500)}, {"c1": (50, 50)}, caps={"c1": 3}),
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
        "route": [P(o1), P(o2), D(o2), D(o1)], "shift": None, "offline": False}
    engine.report("c1", "picked_up", o1, 600)
    status, body = engine.report("c1", "picked_up", o2, 600)
    assert body["courier"] == {
        "courier_id": "c1", "status": "to_dropoff", "location": xy(10, 12), "order_id": o2,
        "delivered_count": 0, "capacity": 2, "order_ids": [o1, o2], "route": [D(o2), D(o1)],
        "shift": None, "offline": False}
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
                          "restaurant": 700, "courier": 300, "platform": 0,
                          "second_restaurant_id": None, "second_restaurant": 0}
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
    assert at100 == dict(engine.get_order(oid), eta=None) and at100["status"] == "dispatched"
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
                                                     courier_id=None, dispatched_at=None, eta=None)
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
    assert engine.summary(as_of=0) == {"at": 0, "accepted": 1, "delivered": 0, "cancelled": 0, "value": 0,
                                       "restaurant_total": 0, "courier_total": 0, "platform_total": 0}
    assert list(engine.summary()) == ["at", "accepted", "delivered", "cancelled", "value",
                                      "restaurant_total", "courier_total", "platform_total"]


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
            then = orders.get(oid)
            assert engine.get_order(oid, as_of=at) == (None if then is None else dict(then, eta=None))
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
    # Stage 3 (J5): a report below max_at is not stale by itself; this one names no held order.
    assert engine.report("c1", "picked_up", "o000001", 99)[1]["error"]["code"] == "wrong_order"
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
    engine = Engine(make_seed({"r1": ((50, 50), 1500)}, {"c1": (50, 50)}, caps={"c1": 2}),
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
    engine = Engine(make_seed({"r1": ((50, 50), 1500)}, {"c1": (50, 50)}, caps={"c1": 2}),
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
    monkeypatch.setitem(policy_module.POLICIES, UnprunedReferencePolicy.name, UnprunedReferencePolicy)
    rng = random.Random(world_seed)
    seed = random_world(rng, n_rest, n_cour, lo, hi, caps=caps)
    orders = random_orders(rng, seed, n_orders, day=span, reach=reach)
    logs = []
    for name in ("reference", UnprunedReferencePolicy.name):
        sim = Sim(Engine(seed, policy=name), orders)
        sim.run_until(span + 4 * 3600)
        check_invariants(sim.engine)
        logs.append(sim.log)
    assert logs[0] == logs[1]
    accepted = sum(1 for e in logs[0] if e[0] == "order" and e[-2] == 201)
    print(f"\n[world {world_seed}] accepted {accepted} of {n_orders}")
    assert accepted > 0


def test_every_registered_policy_has_an_unpruned_cross_check():
    assert sorted(UNPRUNED) == sorted(policy_module.POLICIES)


def test_policy_env_var_selects_and_rejects(monkeypatch):
    seed = make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)})
    # The default is replan-scheduled (S4-E1, kept by the stage-4 measure); the reference, the
    # stage-4 fallback (L12), stays selectable by name and through the environment
    assert policy_module.DEFAULT_POLICY == "replan-scheduled"
    monkeypatch.delenv("DISPATCH_POLICY", raising=False)
    assert Engine(seed).policy.name == "replan-scheduled"
    monkeypatch.setenv("DISPATCH_POLICY", "")
    assert Engine(seed).policy.name == "replan-scheduled"
    assert Engine(seed, policy="reference").policy.name == "reference"
    monkeypatch.setenv("DISPATCH_POLICY", "reference")
    assert Engine(seed).policy.name == "reference"
    monkeypatch.setenv("DISPATCH_POLICY", "replan-scheduled")
    assert Engine(seed).policy.name == "replan-scheduled"
    for name in ("idle-takes-over",):    # not carried into stage 4
        monkeypatch.setenv("DISPATCH_POLICY", name)
        with pytest.raises(ValueError):
            Engine(seed)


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

def test_state_round_trip_mid_day_gives_identical_later_behaviour():
    rng = random.Random(11)
    seed = random_world(rng, 40, 25, caps=(1, 4))
    orders = random_orders(rng, seed, 900, day=8 * 3600)
    end = 8 * 3600 + 7200
    sim_a = Sim(Engine(seed, policy="reference"), orders)
    sim_a.run_until(4 * 3600 + 17)
    state = json.loads(json.dumps(sim_a.engine.to_state()))
    assert state["version"] == 4
    sim_b = Sim(Engine.from_state(state), orders)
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


STAGE4_ORDER_KEYS = ("cancelled_at", "second_restaurant_id", "second_ready_at", "second_picked_up_at")
NOT_IN_STAGE2_ORDERS = ("eta", "scheduled_for") + STAGE4_ORDER_KEYS


def stage3_ledger(ledger):
    """A stage-4 ledger page without the stage-4 fields (L6)."""
    return {"entries": [{k: v for k, v in e.items() if k not in ("second_restaurant_id", "second_restaurant")}
                        for e in ledger["entries"]], "has_more": ledger["has_more"]}


def stage3_summary(summary):
    """A stage-4 summary without the stage-4 field (L2)."""
    return {k: v for k, v in summary.items() if k != "cancelled"}


def without_routes(log):
    out = []
    for entry in log:
        body = entry[-1]
        if isinstance(body, dict) and "routes" in body:
            body = {k: v for k, v in body.items() if k != "routes"}
            if "order" in body:
                body["order"] = {k: v for k, v in body["order"].items() if k not in NOT_IN_STAGE2_ORDERS}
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
    assert stage3_ledger(sim2.engine.ledger(limit=10 ** 9)) == sim1.engine.ledger(limit=10 ** 9)
    assert stage3_summary(sim2.engine.summary()) == sim1.engine.summary()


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
    assert stage3_ledger(engine.ledger(limit=10 ** 9)) == sim1.engine.ledger(limit=10 ** 9)
    assert stage3_summary(engine.summary()) == sim1.engine.summary()
    check_invariants(engine)

    # The day continues the same way in both, and the converted engine round-trips as version 3.
    sim2 = Sim(engine, orders)
    sim2.set_state(sim1.state())
    mark = len(sim1.log)
    sim1.run_until(6 * 3600 + 7200)
    sim2.run_until(6 * 3600 + 7200)
    assert without_routes(sim2.log) == sim1.log[mark:] and len(sim2.log) > 100
    assert stage3_ledger(engine.ledger(limit=10 ** 9)) == sim1.engine.ledger(limit=10 ** 9)
    assert stage3_summary(engine.summary()) == sim1.engine.summary()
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
seed = t.random_shifts(rng, t.random_world(rng, 25, 15, caps=(1, 4), traffic=t.RUSH), day=4 * 3600)
sim = t.Sim(t.Engine(seed, policy="reference"), t.random_orders(rng, seed, 400, day=4 * 3600, scheduled=0.2))
sim.run_until(4 * 3600 + 7200)
blob = json.dumps([sim.engine.to_state(), [e for e in sim.log]], sort_keys=True)
print(hashlib.sha256(blob.encode()).hexdigest())
"""


def test_same_calls_give_same_state_across_processes_and_hash_seeds():
    digests = []
    for hash_seed in ("1", "2", "random"):
        env = dict(os.environ, PYTHONHASHSEED=hash_seed)
        out = subprocess.run(
            [sys.executable, "-c", DETERMINISM_SCRIPT, str(STAGE_DIR), str(Path(__file__).parent)],
            env=env, capture_output=True, text=True, check=True, timeout=300,
        )
        digests.append(out.stdout.strip())
    assert len(digests[0]) == 64 and len(set(digests)) == 1


# --------------------------------------------------------------------------- stage 3 helpers

STEPS = [{"from": 0, "seconds_per_block": 20}, {"from": 1000, "seconds_per_block": 40},
         {"from": 2000, "seconds_per_block": 10}]


def with_traffic(seed, table):
    seed = copy.deepcopy(seed)
    seed["traffic"] = copy.deepcopy(table)
    return seed


def with_shifts(seed, shifts):
    """shifts: {courier_id: (start, end)}."""
    seed = copy.deepcopy(seed)
    for c in seed["couriers"]:
        if c["courier_id"] in shifts:
            start, end = shifts[c["courier_id"]]
            c["shift"] = {"start": start, "end": end}
    return seed


def code(result):
    return result[1]["error"]["code"]


# --------------------------------------------------------------------------- J1, J2 traffic

def test_traffic_rate_lookup_and_table_checks():
    t = Traffic(STEPS)
    # at == from takes the new entry
    assert [t.rate(x) for x in (0, 999, 1000, 1999, 2000, 10 ** 6)] == [20, 20, 40, 40, 10, 10]
    assert [t.floor_rate(x) for x in (0, 1500, 2500)] == [10, 10, 10] and not t.monotone
    up = Traffic(RISING)
    assert up.monotone and [up.floor_rate(x) for x in (0, 2400, 7000)] == [15, 25, 40]
    assert Traffic().rate(12345) == 20 == Traffic(None).rate(0) and Traffic().monotone
    for bad in ([], [{"from": 5, "seconds_per_block": 20}], [{"from": 0, "seconds_per_block": 4}],
                [{"from": 0, "seconds_per_block": 121}],
                [{"from": 0, "seconds_per_block": 20}, {"from": 0, "seconds_per_block": 30}],
                [{"from": 0, "seconds_per_block": True}], [{"from": 0, "seconds_per_block": 20.0}]):
        with pytest.raises(ValueError):
            Traffic(bad)
    seed = make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 0)})
    assert Engine(seed, policy="reference").rate(10 ** 6) == 20      # no table: 20 s all day


def test_promise_uses_the_rate_at_ready_at_and_a_leg_keeps_its_departure_rate():
    engine = Engine(with_traffic(make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 30)}), STEPS), policy="reference")
    o = place(engine, "r1", xy(10, 0), 9000, 500)[1]["order"]
    # ready at 1100, when a block takes 40 s
    assert o["ready_at"] == 1100 and o["promised_by"] == 1100 + 40 * 10 + 900
    # c1 leaves (0, 30) at 500 at 20 s a block and keeps that rate past 1000: at r1 at 1100; it
    # leaves r1 at 1100 at 40 s a block.
    assert o["courier_id"] == "c1" and o["eta"] == 500 + 20 * 30 + 40 * 10 == 1500


def test_pay_counts_blocks_whatever_the_rate():
    seed = with_traffic(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), [{"from": 0, "seconds_per_block": 50}])
    engine = Engine(seed, policy="reference")
    oid = place(engine, "r1", xy(7, 0), 9000, 0)[1]["order"]["order_id"]
    assert engine.report("c1", "picked_up", oid, 0)[0] == 200
    assert engine.report("c1", "delivered", oid, 350)[0] == 200
    e = engine.ledger()["entries"][0]
    assert (e["restaurant"], e["courier"], e["platform"]) == split_price(9000, 70) == (6300, 670, 2030)


# --------------------------------------------------------------------------- J3 shifts

def test_on_shift_boundaries_and_the_courier_record():
    seed = with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (1, 1)}), {"c1": (100, 200)})
    engine = Engine(seed, policy="reference")
    assert [engine.on_shift("c1", t) for t in (99, 100, 199, 200)] == [False, True, True, False]
    assert engine.on_shift("c2", 10 ** 9)
    assert engine.get_courier("c1")["shift"] == {"start": 100, "end": 200}
    assert engine.get_courier("c2")["shift"] is None
    for bad in ({"start": 5, "end": 5}, {"start": -1, "end": 5}, {"start": True, "end": 5}, {"start": 0, "end": 5.0}):
        s = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)})
        s["couriers"][0]["shift"] = bad
        with pytest.raises(ValueError):
            Engine(s, policy="reference")


def test_reference_plans_from_the_shift_start_and_dispatches_only_on_shift():
    # c1 starts work at 1000 at r1. An order placed at 0 (ready at 300) is planned for it from 1000
    # and dispatched by the first request at or after 1000.
    seed = with_shifts(make_seed({"r1": ((0, 0), 300)}, {"c1": (0, 0)}), {"c1": (1000, 5000)})
    engine = Engine(seed, policy="reference")
    body = place(engine, "r1", xy(10, 0), 9000, 0)[1]
    oid = body["order"]["order_id"]
    assert body["dispatches"] == [] and engine.policy.plans["c1"] == [(oid, "pickup"), (oid, "dropoff")]
    assert engine.tick(999)[1]["dispatches"] == []
    assert engine.tick(1000)[1]["dispatches"] == [{"courier_id": "c1", "order_id": oid}]
    assert engine.get_order(oid)["dispatched_at"] == 1000 and engine.get_order(oid)["eta"] == 1200


def test_reference_never_plans_a_pickup_left_for_at_or_after_the_shift_end_and_the_courier_keeps_its_orders():
    seed = with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), {"c1": (0, 500)})
    assert code(place(Engine(seed, policy="reference"), "r1", xy(1, 0), 9000, 500)) == "no_capacity"
    engine = Engine(seed, policy="reference")
    body = place(engine, "r1", xy(1, 0), 9000, 499)[1]     # it leaves at 499 < 500
    oid = body["order"]["order_id"]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": oid}]
    assert engine.tick(700)[0] == 200 and engine.get_courier("c1")["order_ids"] == [oid]
    assert engine.report("c1", "picked_up", oid, 700)[0] == 200
    assert engine.report("c1", "delivered", oid, 720)[0] == 200
    assert engine.get_courier("c1")["delivered_count"] == 1


def test_rule_4_net_only_uses_idle_couriers_on_shift_at_the_request_at(script_engine):
    base = make_seed({"r1": ((10, 10), 0)}, {"c1": (10, 10), "c2": (300, 300)})
    engine = script_engine(with_shifts(base, {"c1": (0, 100)}))
    oid = place(engine, "r1", xy(10, 10), 5000, 0)[1]["order"]["order_id"]
    promised = engine.get_order(oid)["promised_by"]
    # c1 is nearer but off shift
    assert engine.tick(promised + 1)[1]["dispatches"] == [{"courier_id": "c2", "order_id": oid}]
    engine = script_engine(with_shifts(base, {"c1": (0, 100), "c2": (0, 100)}))
    place(engine, "r1", xy(10, 10), 5000, 0)
    assert engine.tick(promised + 1)[1]["dispatches"] == []    # nobody is on shift


def test_engine_refuses_a_policy_dispatch_to_a_courier_off_shift(script_engine):
    engine = script_engine(with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), {"c1": (0, 100)}))
    oid = place(engine, "r1", xy(1, 0), 5000, 0)[1]["order"]["order_id"]
    engine.policy.script = [([("c1", oid)], {})]
    with pytest.raises(RuntimeError):
        engine.tick(100)


def test_eligibility_is_on_shift_at_both_the_request_at_and_T():
    seed = with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (1, 1)}), {"c1": (100, 200)})
    engine = Engine(seed, policy="reference")
    cases = {(100, 100): True, (99, 100): False, (100, 199): True, (100, 200): False,
             (150, 250): False, (50, 150): False, (199, 199): True}
    assert {k: engine.eligible("c1", *k) for k in cases} == cases
    assert engine.eligible("c2", 0, 10 ** 9)


def late_report_day(shift_end):
    # c1 (capacity 1) works from 0 to shift_end and holds A; B is planned after A and is past its
    # promised_by (1050) once a tick at 1500 makes T = 1500. Then c1 reports A's delivery late, at 900.
    seed = with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), {"c1": (0, shift_end)})
    engine = Engine(seed, policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    assert engine.report("c1", "picked_up", a, 0)[0] == 200
    b = place(engine, "r1", xy(0, 5), 9000, 50)[1]
    bid = b["order"]["order_id"]
    assert b["dispatches"] == [] and engine.policy.plans["c1"][-2:] == [(bid, "pickup"), (bid, "dropoff")]
    assert engine.get_order(bid)["promised_by"] == 1050
    assert engine.tick(1500)[1]["dispatches"] == []
    status, body = engine.report("c1", "delivered", a, 900)
    assert status == 200 and engine.max_at == 1500 and engine.get_order(a)["delivered_at"] == 900
    assert body["courier"]["location"] == xy(5, 0)
    return engine, body, bid


def test_k1_a_late_report_dispatches_at_T_to_a_courier_on_shift_at_both_its_at_and_T():
    engine, body, bid = late_report_day(2000)
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": bid}]
    assert engine.get_order(bid)["dispatched_at"] == 1500
    assert engine.couriers["c1"]["departed_at"] == 1500
    assert engine.get_order(bid)["eta"] == 1500 + 20 * 5 + 20 * 5


def test_k1_a_late_report_dispatches_nothing_to_a_courier_whose_shift_ends_between_its_at_and_T():
    # c1 was on shift at 900 but not at T = 1500: neither the policy nor the rule-4 net (B is
    # overdue and c1 is idle) dispatches to it. B stays planned and undispatched.
    engine, body, bid = late_report_day(1000)
    assert body["dispatches"] == [] and body["routes"] == [{"courier_id": "c1", "stops": []}]
    assert engine.get_order(bid)["status"] == "placed" and engine.couriers["c1"]["departed_at"] is None
    assert engine.policy.plans["c1"] == [(bid, "pickup"), (bid, "dropoff")]
    assert engine._net_dispatches == 0


def k1_script_day(script_engine, c2_shift):
    # c1 (no shift) holds A, picked up at 20; B is scheduled (not overdue at T = 1500). c2 has a
    # shift. A tick at 1500, then c1's late delivery of A at 900, whose response the script makes
    # dispatch B to c2.
    seed = with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (1, 0)}), {"c2": c2_shift})
    engine = script_engine(seed)
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    engine.policy.script = [([("c1", a)], {})]
    assert engine.tick(10)[1]["dispatches"] == [{"courier_id": "c1", "order_id": a}]
    assert engine.report("c1", "picked_up", a, 20)[0] == 200
    b = place(engine, "r1", xy(0, 5), 9000, 30, scheduled_for=4000)[1]["order"]["order_id"]
    assert engine.tick(1500)[1]["dispatches"] == []
    engine.policy.script = [([("c2", b)], {})]
    return engine, a, b


def test_k1_engine_refuses_a_late_report_dispatch_to_a_courier_not_on_shift_at_both(script_engine):
    for shift in ((1200, 5000), (0, 1400)):     # starts after the report's at; ends before T
        engine, a, b = k1_script_day(script_engine, shift)
        with pytest.raises(RuntimeError):
            engine.report("c1", "delivered", a, 900)
    engine, a, b = k1_script_day(script_engine, (900, 1501))
    status, body = engine.report("c1", "delivered", a, 900)
    assert status == 200 and body["dispatches"] == [{"courier_id": "c2", "order_id": b}]
    assert engine.get_order(b)["dispatched_at"] == 1500


def test_k1_the_net_after_a_late_report_uses_only_couriers_on_shift_at_both(script_engine):
    # c1 delivers its only order late (at 900, T = 1500) and is idle; B is overdue.
    for end, net in ((1000, []), (1501, ["c1"])):
        seed = with_shifts(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (300, 300)}),
                           {"c1": (0, end), "c2": (0, 1000)})
        engine = script_engine(seed)
        a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
        engine.policy.script = [([("c1", a)], {})]
        engine.tick(0)
        assert engine.report("c1", "picked_up", a, 0)[0] == 200
        b = place(engine, "r1", xy(0, 5), 9000, 50)[1]["order"]["order_id"]
        assert engine.tick(1500)[1]["dispatches"] == []     # c1 holds A; c2 is off shift
        status, body = engine.report("c1", "delivered", a, 900)
        assert status == 200
        assert [d["courier_id"] for d in body["dispatches"]] == net
        assert engine.policy.net == [(cid, b) for cid in net]


def test_k7_a_late_report_sets_the_courier_out_from_its_stop_at_T_without_a_dispatch():
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}, caps={"c1": 2}), policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]
    b = place(engine, "r1", xy(0, 5), 9000, 0)[1]
    assert len(a["dispatches"]) == 1 and len(b["dispatches"]) == 1
    for oid in (a["order"]["order_id"], b["order"]["order_id"]):
        assert engine.report("c1", "picked_up", oid, 0)[0] == 200
    first, second = [oid for oid, _ in engine.couriers["c1"]["route"]]
    assert engine.tick(1500)[0] == 200
    status, body = engine.report("c1", "delivered", first, 100)
    assert status == 200 and body["dispatches"] == []
    assert body["routes"] == [{"courier_id": "c1", "stops": [D(second)]}]
    assert engine.couriers["c1"]["departed_at"] == 1500
    assert body["courier"]["location"] == engine.get_order(first)["dropoff"]
    assert engine.get_order(second)["eta"] == 1500 + 20 * 10


def test_k2_a_held_pickup_left_for_at_or_after_the_shift_end_makes_the_plan_impossible(monkeypatch):
    # c1 (capacity 3) works until 500. At 0 it is dispatched A (r2, 20 blocks east) and then B
    # (r1, at its start): route [A P, A D, B P, B D], leaving A's drop-off for B's pickup at 420.
    # At 490 it has not reported A's pickup, so A's drop-off is made at 510 at the earliest and it
    # would leave for the held B's pickup at 510 >= 500: the plan is impossible (K2), and under R6
    # c1 takes no order. C (at r2, where c1 is) is refused; c2 is too far. Without K2 (a held
    # pickup limited by promised_by only, 920) c1 would take C. c1's route still runs.
    seed = with_shifts(make_seed({"r1": ((0, 0), 0), "r2": ((20, 0), 0)},
                                 {"c1": (0, 0), "c2": (300, 300)}, caps={"c1": 3}), {"c1": (0, 500)})
    monkeypatch.setitem(policy_module.POLICIES, UnprunedReferencePolicy.name, UnprunedReferencePolicy)
    for policy in ("reference", UnprunedReferencePolicy.name):
        engine = Engine(seed, policy=policy)
        a = place(engine, "r2", xy(20, 1), 9000, 0)[1]
        b = place(engine, "r1", xy(0, 1), 9000, 0)[1]
        aid, bid = a["order"]["order_id"], b["order"]["order_id"]
        assert [d["courier_id"] for d in a["dispatches"] + b["dispatches"]] == ["c1", "c1"]
        assert engine.couriers["c1"]["route"] == [(aid, "pickup"), (aid, "dropoff"), (bid, "pickup"), (bid, "dropoff")]
        assert engine.tick(490)[0] == 200
        assert code(place(engine, "r2", xy(20, 1), 9000, 490)) == "no_capacity"
        assert engine.report("c1", "picked_up", aid, 495)[0] == 200
        assert engine.report("c1", "delivered", aid, 515)[0] == 200
        assert engine.couriers["c1"]["route"] == [(bid, "pickup"), (bid, "dropoff")]
        assert engine.report("c1", "picked_up", bid, 935)[0] == 200
        assert engine.report("c1", "delivered", bid, 955)[0] == 200
        assert engine.get_courier("c1")["delivered_count"] == 2


def test_k2_without_the_held_order_the_same_order_is_accepted():
    # Control for the K2 test: the same day without B; C fits in before 500 and is accepted.
    seed = with_shifts(make_seed({"r1": ((0, 0), 0), "r2": ((20, 0), 0)},
                                 {"c1": (0, 0), "c2": (300, 300)}, caps={"c1": 3}), {"c1": (0, 500)})
    engine = Engine(seed, policy="reference")
    aid = place(engine, "r2", xy(20, 1), 9000, 0)[1]["order"]["order_id"]
    assert engine.tick(490)[0] == 200
    status, body = place(engine, "r2", xy(20, 1), 9000, 490)
    assert status == 201 and body["dispatches"] == [{"courier_id": "c1", "order_id": body["order"]["order_id"]}]
    assert engine.couriers["c1"]["route"][0] == (aid, "pickup")


def test_the_policy_is_told_the_request_at_and_T(script_engine):
    engine = script_engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}))
    oid = place(engine, "r1", xy(1, 0), 5000, 0)[1]["order"]["order_id"]
    engine.policy.script = [([("c1", oid)], {})]
    engine.tick(10)
    engine.tick(400)
    engine.report("c1", "picked_up", oid, 20)
    assert engine.policy.calls[-1] == (400, "c1") and engine.policy.request_ats[-1] == 20


# --------------------------------------------------------------------------- J4 scheduled orders

def test_scheduled_order_ready_at_promise_window_and_validation():
    engine = Engine(with_traffic(make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 0)}), STEPS), policy="reference")
    for bad in (699, True, 700.0, "700"):
        assert code(place(engine, "r1", xy(4, 0), 9000, 100, scheduled_for=bad)) == "validation_failed"
    body = place(engine, "r1", xy(4, 0), 9000, 100, scheduled_for=4000)[1]
    o = body["order"]
    oid = o["order_id"]
    assert o["scheduled_for"] == 4000 and o["ready_at"] == 4000 and o["placed_at"] == 100
    assert o["promised_by"] == 4000 + 10 * 4 + 900          # the rate at ready_at
    assert body["dispatches"] == [] and o["status"] == "placed" and o["eta"] is None
    assert engine.tick(2199)[1]["dispatches"] == []          # T < ready_at - 1800
    assert engine.tick(2200)[1]["dispatches"] == [{"courier_id": "c1", "order_id": oid}]
    assert engine.get_order(oid)["dispatched_at"] == 2200 and engine.get_order(oid)["eta"] == 4040
    # The body check comes before stale_time; at + prep_seconds is the earliest allowed time (it
    # passes the check; c1 is busy until 4040, too late for a promise at 3740).
    assert code(place(engine, "r1", xy(4, 0), 9000, 50, scheduled_for=60)) == "validation_failed"
    assert code(place(engine, "r1", xy(4, 0), 9000, 50, scheduled_for=5000)) == "stale_time"
    assert code(place(engine, "r1", xy(4, 0), 9000, 2200, scheduled_for=2800)) == "no_capacity"


def test_dispatch_passes_over_a_planned_order_outside_the_window():
    engine = Engine(make_seed({"r1": ((0, 0), 300)}, {"c1": (0, 0)}, caps={"c1": 2}), policy="reference")
    s = place(engine, "r1", xy(1, 0), 9000, 0, scheduled_for=5000)[1]
    n = place(engine, "r1", xy(2, 0), 9000, 0, scheduled_for=2000)[1]
    sid, nid = s["order"]["order_id"], n["order"]["order_id"]
    assert s["dispatches"] == [] and n["dispatches"] == []
    # Put S first in the plan: the dispatch step passes over it and takes N, the courier's route
    # is N's stops, and N's pickup moves to the front of the plan (D1).
    engine.policy.plans["c1"] = [(sid, "pickup"), (sid, "dropoff"), (nid, "pickup"), (nid, "dropoff")]
    engine.policy._drop_comp("c1")
    assert engine.tick(199)[1]["dispatches"] == []
    body = engine.tick(200)[1]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": nid}]
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(nid), D(nid)]}]
    assert engine.policy.plans["c1"] == [(nid, "pickup"), (sid, "pickup"), (sid, "dropoff"), (nid, "dropoff")]
    assert engine.tick(3200)[1]["dispatches"] == [{"courier_id": "c1", "order_id": sid}]
    check_invariants(engine)


# --------------------------------------------------------------------------- J5 late reports

def test_late_report_stale_rules_and_effects_at_its_own_at():
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0)}), policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 100)[1]["order"]
    oid = a["order_id"]
    assert a["courier_id"] == "c1" and a["dispatched_at"] == 100
    assert engine.tick(1000)[0] == 200
    before = engine.to_state()
    assert code(engine.report("c1", "picked_up", oid, 99)) == "stale_time"     # below dispatched_at
    assert code(engine.report("c2", "picked_up", oid, 99)) == "stale_time"     # the order's, whoever reports
    assert code(engine.tick(999)) == "stale_time" and code(place(engine, "r1", xy(1, 0), 9000, 999)) == "stale_time"
    assert engine.to_state() == before
    status, body = engine.report("c1", "picked_up", oid, 100)
    assert status == 200 and engine.get_order(oid)["picked_up_at"] == 100 and engine.max_at == 1000
    assert body["courier"]["location"] == xy(0, 0)
    assert code(engine.report("c1", "delivered", oid, 99)) == "stale_time"     # below its previous report
    status, body = engine.report("c1", "delivered", oid, 200)
    assert status == 200 and engine.get_order(oid)["delivered_at"] == 200 and engine.max_at == 1000
    assert body["courier"]["location"] == xy(5, 0) and engine.summary()["at"] == 1000
    # The same at as the previous report is not lower than it.
    b = place(engine, "r1", xy(0, 0), 9000, 1000)[1]["order"]["order_id"]
    holder = engine.get_order(b)["courier_id"]
    assert engine.report(holder, "picked_up", b, 1000)[0] == 200
    assert engine.report(holder, "delivered", b, 1000)[0] == 200


def test_not_ready_still_applies_to_a_late_pickup():
    engine = Engine(make_seed({"r1": ((0, 0), 500)}, {"c1": (0, 0)}), policy="reference")
    oid = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    engine.tick(900)
    assert code(engine.report("c1", "picked_up", oid, 499)) == "not_ready"
    assert engine.report("c1", "picked_up", oid, 500)[0] == 200


def test_a_late_delivery_lifts_the_value_and_the_ledger_keeps_acceptance_order():
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0)}), policy="reference")
    a = place(engine, "r1", xy(40, 0), 9000, 0)[1]["order"]["order_id"]     # c1, promised 1700
    b = place(engine, "r1", xy(0, 5), 8000, 0)[1]["order"]["order_id"]      # c2, promised 1000
    assert engine.get_order(a)["courier_id"] == "c1" and engine.get_order(b)["courier_id"] == "c2"
    engine.report("c2", "picked_up", b, 0)
    engine.report("c2", "delivered", b, 1000)
    engine.tick(4000)       # A is undelivered past promised_by + 1800: minus half its price
    assert engine.summary()["value"] == 8000 - 4500
    assert engine.report("c1", "picked_up", a, 0)[0] == 200
    assert engine.report("c1", "delivered", a, 800)[0] == 200
    s = engine.summary()
    assert s["value"] == 9000 + 8000 and s["at"] == 4000 and s["delivered"] == 2
    assert [e["order_id"] for e in engine.ledger()["entries"]] == [b, a]
    # A read of the past follows the event times: at 900 A was delivered (800), B not yet (1000),
    # though B comes first in the ledger.
    s900 = engine.summary(as_of=900)
    assert (s900["delivered"], s900["value"]) == (1, 9000)
    assert s900["restaurant_total"] == engine.ledger()["entries"][1]["restaurant"]
    assert engine.get_order(a, as_of=900)["status"] == "delivered"
    assert engine.get_order(b, as_of=900)["status"] == "picked_up"


def test_dispatches_in_a_late_report_response_are_made_at_T_and_the_courier_leaves_its_stop_then():
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    b = place(engine, "r1", xy(0, 5), 9000, 10)[1]["order"]["order_id"]      # planned after A
    assert engine.get_order(b)["status"] == "placed"
    engine.tick(400)
    engine.report("c1", "picked_up", a, 0)
    status, body = engine.report("c1", "delivered", a, 100)
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": b}]
    assert engine.get_order(b)["dispatched_at"] == 400 and engine.max_at == 400
    assert engine.couriers["c1"]["departed_at"] == 400 and body["courier"]["location"] == xy(5, 0)
    assert engine.get_order(b)["eta"] == 400 + 20 * 5 + 20 * 5
    check_invariants(engine)


# --------------------------------------------------------------------------- J6 eta

def test_eta_waits_for_ready_at_is_floored_at_max_at_and_is_null_otherwise():
    engine = Engine(make_seed({"r1": ((0, 0), 1000)}, {"c1": (0, 10)}), policy="reference")
    o = place(engine, "r1", xy(3, 0), 9000, 0)[1]["order"]
    oid = o["order_id"]
    # leaves (0, 10) at 0: at r1 at 200, waits for ready_at 1000, 60 s on
    assert o["eta"] == engine.get_order(oid)["eta"] == engine.list_orders()["orders"][0]["eta"] == 1060
    engine.tick(1500)       # the pickup is not reported yet: made no earlier than max_at
    assert engine.get_order(oid)["eta"] == 1560
    assert engine.get_order(oid, as_of=1500)["eta"] is None and engine.get_order(oid, as_of=10)["eta"] is None
    engine.report("c1", "picked_up", oid, 1500)
    assert engine.get_order(oid)["eta"] == 1560
    engine.tick(1600)
    assert engine.get_order(oid)["eta"] == 1600
    engine.report("c1", "delivered", oid, 1600)
    assert engine.get_order(oid)["eta"] is None and engine.list_orders()["orders"][0]["eta"] is None


def replay_etas(sim):
    """J6 from the simulated couriers' own records: when and where each one set out, its route,
    the traffic table, ready_at and max_at."""
    engine = sim.engine
    table = engine._seed.get("traffic")
    out = {}
    for cid, (t, loc) in sim.left.items():
        x, y = loc["x"], loc["y"]
        for oid, action in sim.route[cid]:
            s = stop_loc(engine, oid, action)
            t = max(t + table_rate(table, t) * (abs(x - s["x"]) + abs(y - s["y"])), engine.max_at)
            if action == "pickup":
                t = max(t, engine.orders[oid]["ready_at"])
            else:
                out[oid] = t
            x, y = s["x"], s["y"]
    return out


@pytest.mark.parametrize("table", [RUSH, STEPS, None])
def test_eta_matches_an_independent_replay_on_a_followed_day(table):
    rng = random.Random(31)
    seed = random_shifts(rng, random_world(rng, 15, 10, 100, 300, caps=(1, 3), traffic=table), day=4 * 3600)
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 400, day=4 * 3600, reach=25, scheduled=0.2))
    checked = [0]

    def before(t):
        if t > engine.max_at and rng.random() < 0.2:
            expected = replay_etas(sim)
            page = engine.list_orders(limit=10 ** 6)["orders"]
            for o in page:
                if o["status"] in ("dispatched", "picked_up"):
                    assert o["eta"] == expected[o["order_id"]] == engine.get_order(o["order_id"])["eta"]
                    checked[0] += 1
                else:
                    assert o["eta"] is None

    sim.before = before
    sim.run_until(4 * 3600 + 4 * 3600)
    check_invariants(engine)
    assert checked[0] > 200


# --------------------------------------------------------------------------- J7 upgrades

def load_stage2_engine():
    """The frozen stage-2 engine, imported from stage-2/app under another package name."""
    name = "stage2_app"
    if name not in sys.modules:
        root = STAGE_DIR.parent / "stage-2" / "app"
        spec = importlib.util.spec_from_file_location(name, root / "__init__.py",
                                                      submodule_search_locations=[str(root)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return importlib.import_module(name + ".engine").Engine


def without_stage3_fields(log):
    """A log with the stage-3 and stage-4 fields taken out of order and courier objects."""
    out = []
    for entry in log:
        body = entry[-1]
        if isinstance(body, dict):
            body = dict(body)
            if "order" in body:
                body["order"] = {k: v for k, v in body["order"].items() if k not in NOT_IN_STAGE2_ORDERS}
            if "courier" in body:
                body["courier"] = {k: v for k, v in body["courier"].items() if k not in ("shift", "offline")}
        out.append(entry[:-1] + (body,))
    return out


def without_stage4_fields(log):
    """A log with the stage-4 fields taken out of order and courier objects."""
    out = []
    for entry in log:
        body = entry[-1]
        if isinstance(body, dict):
            body = dict(body)
            if "order" in body:
                body["order"] = {k: v for k, v in body["order"].items() if k not in STAGE4_ORDER_KEYS}
            if "courier" in body:
                body["courier"] = {k: v for k, v in body["courier"].items() if k != "offline"}
        out.append(entry[:-1] + (body,))
    return out


def test_a_day_without_stage_3_features_matches_the_frozen_stage_two_engine():
    Stage2Engine = load_stage2_engine()
    rng = random.Random(41)
    seed = random_world(rng, 25, 12, 50, 350, caps=(1, 4))
    orders = random_orders(rng, seed, 600, day=5 * 3600, reach=30)
    sim2 = Sim(Stage2Engine(seed, policy="reference"), orders)
    sim3 = Sim(Engine(seed, policy="reference"), orders)
    sim2.run_until(5 * 3600 + 7200)
    sim3.run_until(5 * 3600 + 7200)
    assert without_stage3_fields(sim3.log) == sim2.log
    assert sim3.engine.stats()["net_dispatches"] == 0     # L8 changed the net's choice of courier
    assert stage3_ledger(sim3.engine.ledger(limit=10 ** 9)) == sim2.engine.ledger(limit=10 ** 9)
    assert stage3_summary(sim3.engine.summary()) == sim2.engine.summary()


def test_stage_two_state_converts_and_the_day_continues():
    Stage2Engine = load_stage2_engine()
    rng = random.Random(42)
    seed = random_world(rng, 25, 12, 50, 350, caps=(1, 4))
    orders = random_orders(rng, seed, 700, day=5 * 3600, reach=30)
    sim2 = Sim(Stage2Engine(seed, policy="reference"), orders)
    sim2.run_until(2 * 3600 + 13)
    state2 = json.loads(json.dumps(sim2.engine.to_state()))
    assert state2["version"] == 2
    assert any(c["departed_at"] is not None for c in state2["couriers"])
    engine = Engine.from_state(state2)
    assert engine.policy.to_state() == state2["policy"]["state"]
    for c in state2["couriers"]:
        internal = engine.couriers[c["courier_id"]]
        assert internal["departed_at"] == c["departed_at"] and internal["shift"] is None
        assert [list(s) for s in internal["route"]] == c["route"]
    assert engine.traffic.table() == [{"from": 0, "seconds_per_block": 20}]
    assert all(o["scheduled_for"] is None for o in engine.list_orders(limit=10 ** 6)["orders"])
    assert stage3_ledger(engine.ledger(limit=10 ** 9)) == sim2.engine.ledger(limit=10 ** 9)
    assert stage3_summary(engine.summary()) == sim2.engine.summary()
    check_invariants(engine)
    sim3 = Sim(engine, orders)
    sim3.set_state(sim2.state())
    mark = len(sim2.log)
    sim2.run_until(5 * 3600 + 7200)
    sim3.run_until(5 * 3600 + 7200)
    assert engine.stats()["net_dispatches"] == sim2.engine.stats()["net_dispatches"] == 0
    assert without_stage3_fields(sim3.log) == sim2.log[mark:] and len(sim3.log) > 100
    assert stage3_summary(engine.summary()) == sim2.engine.summary()
    again = json.loads(json.dumps(engine.to_state()))
    assert again["version"] == 4 and Engine.from_state(again).to_state() == engine.to_state()


def test_version_3_state_round_trips_with_traffic_shifts_scheduled_orders_and_late_reports():
    engine = Engine(with_shifts(with_traffic(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (9, 9)}),
                                             STEPS), {"c2": (0, 3000)}), policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    place(engine, "r1", xy(3, 3), 7000, 10, scheduled_for=4000)
    engine.tick(500)
    engine.report("c1", "picked_up", a, 0)
    state = json.loads(json.dumps(engine.to_state()))
    assert state["version"] == 4 and all("eta" not in o for o in state["orders"])
    again = Engine.from_state(state)
    assert again.to_state() == engine.to_state()
    assert again.couriers["c1"]["last_report_at"] == 0
    assert code(again.report("c1", "delivered", a, -1 + 0)) == "stale_time"
    for e in (engine, again):
        assert e.report("c1", "delivered", a, 50)[0] == 200
    assert again.to_state() == engine.to_state()
    assert again.list_orders() == engine.list_orders()


# --------------------------------------------------------------------------- J9 policy

@pytest.mark.parametrize("world_seed, n_rest, n_cour, lo, hi, n_orders, span, reach, caps, table, shifts, scheduled", [
    (51, 20, 10, 0, 399, 350, 4 * 3600, 40, (1, 4), RUSH, 0.7, 0.2),
    (52, 8, 6, 150, 250, 350, 3 * 3600, 15, (1, 4), STEPS, 0.5, 0.3),     # falling rate
    (53, 5, 4, 200, 205, 250, 2 * 3600, 2, (2, 4), RUSH, 0.0, 0.3),       # long plans
    (54, 25, 12, 100, 300, 400, 4 * 3600, 30, (1, 2), RISING, 0.6, 0.1),  # monotone table
    (55, 10, 6, 150, 250, 350, 3 * 3600, 20, (1, 1), None, 0.8, 0.2),     # capacity 1
])
def test_pruned_placement_matches_unpruned_reading_in_stage_3(monkeypatch, world_seed, n_rest, n_cour, lo, hi,
                                                              n_orders, span, reach, caps, table, shifts,
                                                              scheduled):
    monkeypatch.setitem(policy_module.POLICIES, UnprunedReferencePolicy.name, UnprunedReferencePolicy)
    rng = random.Random(world_seed)
    seed = random_world(rng, n_rest, n_cour, lo, hi, caps=caps, traffic=table)
    if shifts:
        seed = random_shifts(rng, seed, share=shifts, day=span)
    orders = random_orders(rng, seed, n_orders, day=span, reach=reach, scheduled=scheduled)
    logs = []
    for name in ("reference", UnprunedReferencePolicy.name):
        sim = Sim(Engine(seed, policy=name), orders)
        sim.run_until(span + 5 * 3600)
        check_invariants(sim.engine)
        logs.append(sim.log)
    assert logs[0] == logs[1]
    accepted = sum(1 for e in logs[0] if e[0] == "order" and e[-2] == 201)
    print(f"\n[world {world_seed}] accepted {accepted} of {n_orders}")
    assert accepted > 0


def test_reference_dispatches_only_couriers_on_shift_on_a_followed_day():
    rng = random.Random(61)
    seed = random_shifts(rng, random_world(rng, 20, 12, 100, 300, caps=(1, 3), traffic=RUSH), day=4 * 3600)
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 500, day=4 * 3600, reach=25, scheduled=0.25))
    sim.run_until(4 * 3600 + 5 * 3600)
    check_invariants(engine)
    check_responses(sim.log)
    n = 0
    for entry in sim.log:
        at = entry[-3] if entry[0] == "order" else entry[1] if entry[0] == "tick" else entry[4]
        for d in entry[-1].get("dispatches", []):
            assert engine.on_shift(d["courier_id"], at)
            order = engine.orders[d["order_id"]]
            assert order["dispatched_at"] == at and at >= order["ready_at"] - 1800
            n += 1
    assert n > 100


# --------------------------------------------------------------------------- performance

@pytest.mark.parametrize("label, lo, hi, span, reach, stage3", [
    ("whole map, whole day", 0, 399, 86400, 40, False),
    ("whole map, 4 h rush", 0, 399, 4 * 3600, 40, False),
    ("100x100 city, 3 h rush", 150, 249, 3 * 3600, 20, False),
    ("20x20 city, 2 h rush", 190, 209, 2 * 3600, 5, False),
    ("100x100 city, 4 h, traffic, shifts, scheduled", 150, 249, 4 * 3600, 20, True),
    ("20x20 city, 3 h, traffic, shifts, scheduled", 190, 209, 3 * 3600, 5, True),
])
def test_request_timing_at_largest_size(label, lo, hi, span, reach, stage3):
    """200 couriers of capacity 1 to 4, 300 restaurants, 5000 orders, couriers following routes;
    stage 3: a falling and rising traffic table, shifts for half the couriers, 15% scheduled."""
    rng = random.Random(2026)
    seed = random_world(rng, 300, 200, lo, hi, caps=(1, 4), traffic=RUSH if stage3 else None)
    if stage3:
        seed = random_shifts(rng, seed, share=0.5, day=span)
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 5000, day=span, reach=reach, scheduled=0.15 if stage3 else 0.0),
              check=False)
    longest = [0]
    original_dispatch = engine.policy.dispatch

    def dispatch(at, reporter, request_at=None):
        longest[0] = max(longest[0], max(len(p) for p in engine.policy.plans.values()))
        return original_dispatch(at, reporter, request_at)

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


# =========================================================================== stage 4

EVENT_OF = {"pickup": "picked_up", "second_pickup": "second_picked_up", "dropoff": "delivered"}
ACTION_OF = {v: k for k, v in EVENT_OF.items()}


class Sim4:
    """A stage-4 stand-in for the apps: Sim's rules, plus two-restaurant orders (the courier
    waits at each restaurant for its own ready time), cancellations, couriers going offline (when
    idle at a tick, or right after a stop and before leaving) and undos (a stop report taken back
    at once, at most once per stop; the courier then sets out again from where it was)."""

    def __init__(self, engine, orders, cancels=(), offline=None, undo_share=0.0, rng_seed=0, tick_every=60):
        self.engine = engine
        self.orders = list(orders)      # (at, rid, (x, y), price, scheduled_for, second_rid)
        self.cancels = sorted(cancels)  # (at, index of an order in self.orders)
        self.offline_at = dict(offline or {})
        self.undo_share = undo_share
        self.rng = random.Random(rng_seed)
        self.tick_every = tick_every
        self.next_order = self.next_tick = self.next_cancel = self.seq = 0
        self.events = []
        self.log = []
        self.request_times = []
        self.placed = {}                # index -> order_id
        self.undone = {}
        self.route = {cid: [] for cid in engine.courier_ids}
        self.loc = {cid: dict(engine.get_courier(cid)["location"]) for cid in engine.courier_ids}
        self.pending = {}

    def state(self):
        return copy.deepcopy({k: v for k, v in self.__dict__.items()
                              if k not in ("engine", "log", "request_times")})

    def set_state(self, st):
        self.__dict__.update(copy.deepcopy(st))

    def _request(self, kind, fn, *args):
        started = time.perf_counter()
        status, body = fn(*args)
        self.request_times.append(time.perf_counter() - started)
        self.log.append((kind,) + tuple(a for a in args if not isinstance(a, Engine)) + (status, body))
        return status, body

    def _leave(self, cid, at):
        oid, action = self.route[cid][0]
        loc = self.engine.stop_location(oid, action)
        arrive = at + table_rate(self.engine._seed.get("traffic"), at) * blocks(self.loc[cid], loc)
        if action != "dropoff":
            arrive = max(arrive, self.engine.stop_ready(oid, action))
        self.seq += 1
        heapq.heappush(self.events, (arrive, self.seq, cid, EVENT_OF[action], oid))
        self.pending[cid] = True

    def _apply(self, body, touched):
        for d in body["dispatches"]:
            self.route[d["courier_id"]] += [tuple(s) for s in order_stops4(self.engine, d["order_id"])]
            touched[d["courier_id"]] = True
        for item in body.get("routes", []):
            cid = item["courier_id"]
            stops = [(s["order_id"], s["action"]) for s in item["stops"]]
            if cid in self.pending:
                assert stops and stops[0] == self.route[cid][0], ("next stop moved", cid)
            self.route[cid] = stops
            touched[cid] = True

    def _settle(self, bodies, at):
        touched = {}
        for body in bodies:
            self._apply(body, touched)
        for cid in sorted(touched):
            if cid not in self.pending and self.route[cid]:
                self._leave(cid, at)
            engine_route = [(s["order_id"], s["action"]) for s in self.engine.get_courier(cid)["route"]]
            assert engine_route == self.route[cid]

    def _go_offline(self, cid, at):
        if cid in self.offline_at and self.offline_at[cid] <= at and not self.engine.couriers[cid]["offline"]:
            status, body = self._request("report", self.engine.report, cid, "offline", None, at)
            assert status == 200, body
            return [body]
        return []

    def run_until(self, end):
        engine = self.engine
        while True:
            cands = []
            if self.events:
                cands.append((self.events[0][0], 0))
            if self.next_order < len(self.orders):
                cands.append((self.orders[self.next_order][0], 1))
            if self.next_cancel < len(self.cancels):
                cands.append((self.cancels[self.next_cancel][0], 2))
            cands.append((self.next_tick, 3))
            t, kind = min(cands)
            if t > end:
                return
            if kind == 0:
                at, _, cid, event, oid = heapq.heappop(self.events)
                del self.pending[cid]
                before = dict(self.loc[cid])
                status, body = self._request("report", engine.report, cid, event, oid, at)
                assert status == 200, body
                action = ACTION_OF[event]
                assert self.route[cid][0] == (oid, action)
                self.route[cid].pop(0)
                self.loc[cid] = dict(engine.stop_location(oid, action))
                bodies = [body]
                if (self.undo_share and (oid, action) not in self.undone
                        and self.rng.random() < self.undo_share):
                    self.undone[(oid, action)] = True
                    status, b = self._request("report", engine.report, cid, "undo", oid, at)
                    assert status == 200, b
                    bodies.append(b)
                    self.loc[cid] = before
                else:
                    bodies += self._go_offline(cid, at)
                self._settle(bodies, at)
            elif kind == 1:
                at, rid, (x, y), price, sched, second = self.orders[self.next_order]
                index = self.next_order
                self.next_order += 1
                status, body = self._request("order", place, engine, rid, xy(x, y), price, at, "u1", sched, second)
                if status == 201:
                    self.placed[index] = body["order"]["order_id"]
                    self._settle([body], at)
            elif kind == 2:
                at, index = self.cancels[self.next_cancel]
                self.next_cancel += 1
                if index in self.placed:
                    status, body = self._request("cancel", engine.cancel_order, self.placed[index], at)
                    assert status in (200, 409), body
                    if status == 200:
                        self._settle([body], at)
            else:
                status, body = self._request("tick", engine.tick, t)
                assert status == 200, body
                self.next_tick += self.tick_every
                bodies = [body]
                for cid in engine.courier_ids:
                    if not self.route[cid] and cid not in self.pending:
                        bodies += self._go_offline(cid, t)
                self._settle(bodies, t)


def order_stops4(engine, oid):
    order = engine.orders[oid]
    stops = [(oid, "pickup")]
    if order.get("second_restaurant_id") is not None:
        stops.append((oid, "second_pickup"))
    return stops + [(oid, "dropoff")]


def random_day4(rng, n_restaurants, n_couriers, n_orders, day, reach=30, lo=0, hi=399, caps=(1, 4),
                traffic=None, shifts=0.0, scheduled=0.1, two=0.2, cancel=0.1, offline=0.15):
    seed = random_world(rng, n_restaurants, n_couriers, lo, hi, caps=caps, traffic=traffic)
    if shifts:
        seed = random_shifts(rng, seed, shifts, day)
    rids = [r["restaurant_id"] for r in seed["restaurants"]]
    locs = {r["restaurant_id"]: r["location"] for r in seed["restaurants"]}
    preps = {r["restaurant_id"]: r["prep_seconds"] for r in seed["restaurants"]}
    orders = []
    for _ in range(n_orders):
        at = rng.randrange(0, day)
        rid = rng.choice(rids)
        loc = locs[rid]
        x = min(hi, max(lo, loc["x"] + rng.randrange(-reach, reach + 1)))
        y = min(hi, max(lo, loc["y"] + rng.randrange(-reach, reach + 1)))
        sched = at + preps[rid] + rng.randrange(2000, 9000) if rng.random() < scheduled else None
        second = None
        if rng.random() < two:
            near = [r for r in rids if r != rid and blocks(locs[r], loc) <= reach]
            second = rng.choice(near) if near else None
        orders.append((at, rid, (x, y), rng.randrange(2000, 100001), sched, second))
    orders.sort(key=lambda o: o[0])
    cancels = [(orders[i][0] + rng.randrange(0, 3000), i) for i in range(n_orders) if rng.random() < cancel]
    off = {c["courier_id"]: rng.randrange(0, day) for c in seed["couriers"] if rng.random() < offline}
    return seed, orders, cancels, off


STAGE4_WORLDS = [
    # world seed, restaurants, couriers, orders, day, traffic, shifts, undo share
    (401, 8, 6, 300, 3 * 3600, None, 0.0, 0.1),
    (402, 12, 8, 350, 3 * 3600, "RUSH", 0.5, 0.05),
    (403, 10, 7, 300, 2 * 3600, "FALLING", 0.3, 0.1),
    (404, 15, 10, 400, 4 * 3600, "RISING", 0.0, 0.05),
]
TABLES = {None: None, "RUSH": RUSH, "RISING": RISING,
          "FALLING": [{"from": 0, "seconds_per_block": 45}, {"from": 3000, "seconds_per_block": 20},
                      {"from": 6000, "seconds_per_block": 12}]}


def world4(world_seed, n_rest, n_cour, n_orders, day, table, shifts):
    rng = random.Random(world_seed)
    return random_day4(rng, n_rest, n_cour, n_orders, day, lo=150, hi=249, traffic=TABLES[table],
                       shifts=shifts, offline=0.3)


@pytest.mark.parametrize("world_seed,n_rest,n_cour,n_orders,day,table,shifts,undo", STAGE4_WORLDS)
def test_stage4_pruned_placement_matches_unpruned_reading(monkeypatch, world_seed, n_rest, n_cour, n_orders,
                                                          day, table, shifts, undo):
    monkeypatch.setitem(policy_module.POLICIES, UnprunedReferencePolicy.name, UnprunedReferencePolicy)
    seed, orders, cancels, off = world4(world_seed, n_rest, n_cour, n_orders, day, table, shifts)
    logs = []
    for name in ("reference", UnprunedReferencePolicy.name):
        sim = Sim4(Engine(seed, policy=name), orders, cancels, off, undo, rng_seed=world_seed)
        sim.run_until(day + 5 * 3600)
        check_invariants(sim.engine)
        check_responses(sim.log)
        logs.append(sim.log)
    assert logs[0] == logs[1]
    kinds = {}
    for entry in logs[0]:
        key = entry[0] if entry[0] != "report" else entry[2]
        kinds[key] = kinds.get(key, 0) + (1 if entry[-2] in (200, 201) else 0)
    print(f"\n[world {world_seed}] accepted {kinds}")
    for key in ("cancel", "offline", "undo", "second_picked_up"):
        assert kinds.get(key, 0) > 0, key


def test_stage4_day_round_trips_through_state_mid_day():
    seed, orders, cancels, off = world4(402, 12, 8, 350, 3 * 3600, "RUSH", 0.5)
    end = 3 * 3600 + 5 * 3600
    a = Sim4(Engine(seed, policy="reference"), orders, cancels, off, 0.1, rng_seed=7)
    a.run_until(5000)
    state = json.loads(json.dumps(a.engine.to_state()))
    assert state["version"] == 4 and any(c["undo"] for c in state["couriers"])
    b = Sim4(Engine.from_state(state), orders, cancels, off, 0.1)
    b.set_state(a.state())
    assert b.engine.to_state() == a.engine.to_state()
    mark = len(a.log)
    a.run_until(end)
    b.run_until(end)
    assert b.log == a.log[mark:] and len(b.log) > 100
    assert b.engine.to_state() == a.engine.to_state()


DETERMINISM4_SCRIPT = """
import hashlib, json, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[1] + "/tests")
import test_engine as t
seed, orders, cancels, off = t.world4(403, 10, 7, 300, 2 * 3600, "FALLING", 0.3)
sim = t.Sim4(t.Engine(seed, policy="reference"), orders, cancels, off, 0.1, rng_seed=3)
sim.run_until(2 * 3600 + 5 * 3600)
blob = json.dumps([sim.log, sim.engine.to_state()], sort_keys=True, default=str)
print(hashlib.sha256(blob.encode()).hexdigest())
"""


def test_stage4_same_calls_give_same_state_across_processes_and_hash_seeds():
    outs = []
    for hs in ("0", "1", "4242"):
        env = dict(os.environ, PYTHONHASHSEED=hs)
        env.pop("DISPATCH_POLICY", None)
        r = subprocess.run([sys.executable, "-c", DETERMINISM4_SCRIPT, str(STAGE_DIR)], env=env,
                           capture_output=True, text=True, timeout=300, cwd=str(STAGE_DIR))
        assert r.returncode == 0, r.stderr
        outs.append(r.stdout.strip())
    assert len(set(outs)) == 1 and len(outs[0]) == 64


# --------------------------------------------------------------------------- L1, L2 cancel

def test_cancel_a_placed_order_leaves_its_plan_and_is_worth_nothing():
    # c1 starts work at 1000: the order is planned for it, not dispatched.
    seed = with_shifts(make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 0)}), {"c1": (1000, 9000)})
    engine = Engine(seed, policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    assert engine.get_order(a)["status"] == "placed" and engine.policy.plans["c1"] == [(a, "pickup"), (a, "dropoff")]
    status, body = engine.cancel_order(a, 100)
    assert status == 200 and set(body) == {"order", "dispatches", "routes"}
    o = body["order"]
    assert (o["status"], o["cancelled_at"], o["courier_id"], o["eta"]) == ("cancelled", 100, None, None)
    assert engine.policy.plans["c1"] == [] and a not in engine._undispatched
    assert code(engine.cancel_order(a, 50)) == "stale_time"      # never late; before too_late
    assert code(engine.cancel_order(a, 100)) == "too_late"
    assert engine.tick(1000)[1]["dispatches"] == []
    assert engine.tick(1600 + 1801)[1]["dispatches"] == []       # past promised_by + 1800: still 0
    s = engine.summary()
    assert (s["accepted"], s["cancelled"], s["value"]) == (1, 1, 0)
    assert engine.list_orders(status="cancelled")["orders"][0]["order_id"] == a
    assert engine.list_orders(status="placed")["orders"] == []
    assert engine.get_order(a, as_of=99)["status"] == "placed" and engine.get_order(a, as_of=99)["cancelled_at"] is None
    assert engine.get_order(a, as_of=100)["status"] == "cancelled"
    assert engine.summary(as_of=99)["cancelled"] == 0 and engine.summary(as_of=100)["cancelled"] == 1
    check_invariants(engine)


def test_a_cancelled_order_counted_as_lost_before_is_valued_as_it_stood(script_engine):
    # c1 is off shift until 5000, so nothing dispatches it; the order is past promised_by + 1800.
    engine = script_engine(with_shifts(make_seed({"r1": ((0, 0), 600)}, {"c1": (0, 0)}), {"c1": (5000, 9000)}))
    b = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    promised = engine.get_order(b)["promised_by"]
    assert engine.tick(promised + 1801)[1]["dispatches"] == []
    assert engine.summary()["value"] == -4500
    assert engine.cancel_order(b, promised + 1900)[0] == 200
    assert engine.summary()["value"] == 0 and engine.summary()["cancelled"] == 1
    s = engine.summary(as_of=promised + 1850)
    assert (s["value"], s["cancelled"], s["accepted"]) == (-4500, 0, 1)
    assert engine.get_order(b, as_of=promised + 1850)["status"] == "placed"
    assert engine.policy.reports[-1] == ("cancelled", b)


def test_cancel_is_too_late_in_every_other_status():
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    assert engine.get_order(a)["status"] == "dispatched"
    assert code(engine.cancel_order(a, 0)) == "too_late"
    engine.report("c1", "picked_up", a, 0)
    assert code(engine.cancel_order(a, 0)) == "too_late"
    engine.report("c1", "delivered", a, 100)
    assert code(engine.cancel_order(a, 100)) == "too_late"
    assert engine.cancel_order("o999999", 100)[0] == 404


# --------------------------------------------------------------------------- L3 offline

def offline_day():
    # c1 (capacity 3) at r1 holds a (picked up) and b (not); c2 waits 10 blocks away.
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (10, 0)}, caps={"c1": 3})
    engine = Engine(seed, policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    a = a["order"]["order_id"]
    assert engine.report("c1", "picked_up", a, 0)[0] == 200
    b = place(engine, "r1", xy(0, 5), 9000, 10)[1]
    assert b["dispatches"] == [{"courier_id": "c1", "order_id": b["order"]["order_id"]}]
    return engine, a, b["order"]["order_id"]


def test_offline_returns_orders_with_no_pickup_and_keeps_the_others():
    engine, a, b = offline_day()
    assert code(engine.report("c1", "offline", None, 9)) == "stale_time"     # never late
    status, body = engine.report("c1", "offline", None, 20)
    assert status == 200 and body["courier"]["offline"] is True
    assert body["courier"]["order_ids"] == [a] and body["courier"]["route"] == [D(a)]
    # b went back to placed and was tried on the other couriers: c2 takes it at once.
    assert body["dispatches"] == [{"courier_id": "c2", "order_id": b}]
    assert body["routes"] == [{"courier_id": "c1", "stops": [D(a)]}, {"courier_id": "c2", "stops": [P(b), D(b)]}]
    assert engine.get_order(b)["dispatched_at"] == 20 and engine.get_order(b)["courier_id"] == "c2"
    assert engine.couriers["c1"]["departed_at"] == 20 and engine.policy.plans["c1"] == [(a, "dropoff")]
    # As of before the offline report, b was c1's; from then, c2's.
    assert (engine.get_order(b, as_of=15)["courier_id"], engine.get_order(b, as_of=15)["dispatched_at"]) == ("c1", 10)
    assert engine.get_order(b, as_of=20)["courier_id"] == "c2"
    assert engine._history[b] == [["c1", 10, 20], ["c2", 20, None]]
    assert code(engine.report("c1", "offline", None, 30)) == "wrong_state"
    assert engine.report("c1", "delivered", a, 120)[0] == 200    # it finishes its route
    assert engine.get_courier("c1")["status"] == "idle"
    check_invariants(engine)


def test_offline_body_checks_and_no_dispatch_or_net_to_an_offline_courier(script_engine):
    engine = script_engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (100, 100)}))
    assert engine.report("c1", "offline", "o000001", 0)[0] == 422
    assert engine.report("c1", "undo", None, 0)[0] == 422
    assert engine.report("c1", "offline", None, 0)[0] == 200
    assert engine.policy.reports == [("offline", "c1", [], 0)]
    o = place(engine, "r1", xy(1, 0), 5000, 0)[1]["order"]["order_id"]
    promised = engine.get_order(o)["promised_by"]
    # The net skips the offline c1 (lowest id) and uses c2.
    assert engine.tick(promised + 1)[1]["dispatches"] == [{"courier_id": "c2", "order_id": o}]
    o2 = place(engine, "r1", xy(1, 0), 5000, promised + 1)[1]["order"]["order_id"]
    engine.policy.script = [([("c1", o2)], {})]
    with pytest.raises(RuntimeError):
        engine.tick(promised + 2)


def test_rule_4_net_takes_the_lowest_courier_id(script_engine):
    engine = script_engine(make_seed({"r1": ((50, 50), 0)}, {"c2": (50, 50), "c10": (0, 0), "c3": (49, 50)}))
    o = place(engine, "r1", xy(50, 51), 5000, 0)[1]["order"]["order_id"]
    promised = engine.get_order(o)["promised_by"]
    assert engine.tick(promised + 1)[1]["dispatches"] == [{"courier_id": "c10", "order_id": o}]   # R7


def test_reference_offline_tries_left_orders_earliest_promise_first_with_the_threshold(monkeypatch):
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (100, 100)}, caps={"c1": 3})
    engine = Engine(seed, policy="reference")
    ids = [place(engine, "r1", xy(x, 0), 9000, 0)[1]["order"]["order_id"] for x in (30, 10, 20)]
    assert engine.get_courier("c1")["order_ids"] == ids
    calls = []
    real = ReferencePolicy.place

    def spy(self, order, at, threshold=True):
        calls.append((order["order_id"], threshold))
        return real(self, order, at, threshold)
    monkeypatch.setattr(ReferencePolicy, "place", spy)
    status, body = engine.report("c1", "offline", None, 5)
    assert status == 200 and body["dispatches"] == []
    assert calls == [(ids[1], True), (ids[2], True), (ids[0], True)]    # by promised_by
    assert engine.policy.unplanned() == ids and engine.policy.plans["c1"] == []    # c2 is too far
    promised = min(engine.get_order(o)["promised_by"] for o in ids)
    body = engine.tick(promised + 1)[1]
    assert body["dispatches"] == [{"courier_id": "c2", "order_id": ids[1]}]


# --------------------------------------------------------------------------- L4 undo

def test_undo_refusal_order(script_engine):
    engine = script_engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}))
    o = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    assert code(engine.report("c1", "undo", "o424242", 0)) == "wrong_state"     # no report yet
    engine.policy.script = [([("c1", o)], {})]
    engine.tick(0)
    assert engine.report("c1", "picked_up", o, 10)[0] == 200
    assert code(engine.report("c1", "undo", o, 9)) == "stale_time"     # never late
    assert code(engine.report("c1", "undo", "o424242", 10)) == "wrong_order"
    assert engine.report("c1", "undo", o, 10)[0] == 200
    assert code(engine.report("c1", "undo", o, 10)) == "wrong_state"    # the last report was an undo
    assert engine.report("c1", "picked_up", o, 10)[0] == 200
    assert engine.report("c1", "offline", None, 11)[0] == 200
    assert code(engine.report("c1", "undo", o, 11)) == "wrong_state"    # ... or offline


def undo_day(script_engine):
    # c1 (capacity 2) carries o1 and o2 from r1; c2 carries o4. o3 waits.
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0)}, caps={"c1": 2})
    engine = script_engine(seed)
    o1, o2, o3, o4 = (place(engine, "r1", d, 9000, 0)[1]["order"]["order_id"]
                      for d in (xy(5, 0), xy(0, 5), xy(3, 3), xy(2, 0)))
    engine.policy.script = [([("c1", o1), ("c1", o2), ("c2", o4)],
                             {"c1": [(o1, "pickup"), (o2, "pickup"), (o1, "dropoff"), (o2, "dropoff")]})]
    engine.tick(0)
    for cid, oid in (("c1", o1), ("c1", o2), ("c2", o4)):
        assert engine.report(cid, "picked_up", oid, 0)[0] == 200
    return engine, o1, o2, o3, o4


def test_undo_a_delivery_puts_everything_back(script_engine):
    engine, o1, o2, o3, o4 = undo_day(script_engine)
    engine.policy.script = [([("c1", o3)], {})]
    status, body = engine.report("c1", "delivered", o1, 100)      # 5 blocks, 2 on board: 25 each
    assert status == 200 and body["dispatches"] == [{"courier_id": "c1", "order_id": o3}]
    assert engine.report("c2", "delivered", o4, 110)[0] == 200
    before = json.loads(json.dumps(engine.to_state()))
    entry1 = engine.ledger()["entries"][0]
    assert entry1["order_id"] == o1 and entry1["courier"] == 625
    totals = engine.summary()["courier_total"]
    status, body = engine.report("c1", "undo", o1, 120)
    assert status == 200 and body["dispatches"] == []
    c = body["courier"]
    assert c["order_ids"] == [o1, o2] and c["delivered_count"] == 0 and c["location"] == xy(0, 0)
    assert c["route"] == [D(o1), D(o2)] and c["status"] == "to_dropoff"
    assert engine.couriers["c1"]["departed_at"] == 120
    assert engine._pay == {o1: 0, o2: 0}
    o = engine.get_order(o1)
    assert (o["status"], o["delivered_at"]) == ("picked_up", None)
    assert [e["order_id"] for e in engine.ledger()["entries"]] == [o4] and engine._ledger_pos == {o4: 0}
    assert engine.summary()["courier_total"] == totals - 625 and engine.summary()["delivered"] == 1
    # o3, dispatched in that report's response, is placed again.
    o = engine.get_order(o3)
    assert (o["status"], o["courier_id"], o["dispatched_at"]) == ("placed", None, None)
    assert engine.policy.reports[-1] == ("undo", "c1", o1, "dropoff", [o3], 120)
    # As of a time: the stop was never made; o3 was c1's in [100, 120).
    assert engine.get_order(o1, as_of=110)["delivered_at"] is None
    assert engine.get_order(o1, as_of=110)["status"] == "picked_up"
    assert engine.get_order(o3, as_of=105)["courier_id"] == "c1" and engine.get_order(o3, as_of=120)["courier_id"] is None
    assert engine.summary(as_of=115)["delivered"] == 1
    check_invariants(engine)
    # The undo record survives a state round trip: the same undo gives the same state.
    again = Engine.from_state(before)
    assert again.report("c1", "undo", o1, 120)[0] == 200
    assert again.to_state() == engine.to_state()
    # The delivery is made again later, with the same pay as before.
    assert engine.report("c1", "delivered", o1, 220)[0] == 200
    assert engine.ledger()["entries"][-1]["courier"] == 625


def test_reference_undo_tries_returned_orders_in_every_plan_including_the_couriers():
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (3, 0)}, caps={"c1": 2}), policy="reference")
    a = place(engine, "r1", xy(5, 0), 9000, 0)[1]["order"]["order_id"]
    assert engine.report("c1", "picked_up", a, 60)[0] == 200
    b = place(engine, "r1", xy(0, 5), 9000, 70)[1]
    assert b["dispatches"] == [{"courier_id": "c1", "order_id": b["order"]["order_id"]}]
    b = b["order"]["order_id"]
    status, body = engine.report("c1", "undo", a, 80)
    assert status == 200
    assert engine.get_order(a)["picked_up_at"] is None and engine.get_order(a)["status"] == "dispatched"
    assert body["courier"]["location"] == xy(3, 0) and body["courier"]["route"][0] == P(a)
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": b}]     # placed again, then taken again
    assert engine._history[b] == [["c1", 70, 80], ["c1", 80, None]]
    assert a not in engine._pay and engine.couriers["c1"]["departed_at"] == 80
    check_invariants(engine)


# --------------------------------------------------------------------------- L6 two restaurants

def test_two_restaurant_order_promise_reports_status_money_and_eta():
    seed = make_seed({"r1": ((0, 0), 300), "r2": ((10, 0), 600)}, {"c1": (0, 0)})     # capacity 1
    engine = Engine(seed, policy="reference")
    for bad in ("r1", "zz", 5):
        assert code(place(engine, "r1", xy(10, 5), 10000, 100, second=bad)) == "validation_failed"
    status, body = place(engine, "r1", xy(10, 5), 10000, 100, second="r2")
    assert status == 201
    o = body["order"]
    a = o["order_id"]
    assert (o["ready_at"], o["second_ready_at"], o["second_restaurant_id"]) == (400, 700, "r2")
    assert o["promised_by"] == 700 + 20 * 10 + 20 * 5 + 900 == 1900
    # One courier of capacity 1 takes it: the order counts once on board. Pickups r1 then r2.
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": a}]
    assert body["routes"] == [{"courier_id": "c1", "stops": [P(a), {"order_id": a, "action": "second_pickup"}, D(a)]}]
    assert o["eta"] == 800      # waits for 400 at r1 and for 700 at r2
    assert code(engine.report("c1", "second_picked_up", a, 50)) == "stale_time"   # below dispatched_at
    assert code(engine.report("c1", "second_picked_up", a, 700)) == "wrong_state"
    assert code(engine.report("c1", "picked_up", a, 399)) == "not_ready"
    assert engine.report("c1", "picked_up", a, 400)[0] == 200
    o = engine.get_order(a)
    assert (o["status"], o["picked_up_at"]) == ("dispatched", 400) and engine.get_courier("c1")["status"] == "to_pickup"
    assert code(engine.cancel_order(a, 400)) == "too_late"
    assert engine._pay == {a: 0}
    # Undo the first pickup and make it again.
    status, body = engine.report("c1", "undo", a, 410)
    assert status == 200 and engine.get_order(a)["picked_up_at"] is None and engine._pay == {}
    assert engine.report("c1", "picked_up", a, 410)[0] == 200
    assert code(engine.report("c1", "second_picked_up", a, 699)) == "not_ready"
    assert engine.report("c1", "second_picked_up", a, 700)[0] == 200
    o = engine.get_order(a)
    assert (o["status"], o["second_picked_up_at"]) == ("picked_up", 700)
    assert engine.get_courier("c1")["location"] == xy(10, 0) and engine._pay == {a: 100}
    # Undo the second pickup: still on board from the first; back at r1, setting out at 710.
    assert engine.report("c1", "undo", a, 710)[0] == 200
    o = engine.get_order(a)
    assert (o["status"], o["second_picked_up_at"]) == ("dispatched", None) and engine._pay == {a: 0}
    assert engine.get_courier("c1")["location"] == xy(0, 0) and engine.eta(a) == 710 + 200 + 100
    assert engine.get_order(a, as_of=705)["second_picked_up_at"] is None
    assert engine.report("c1", "second_picked_up", a, 910)[0] == 200
    assert engine.report("c1", "delivered", a, 1010)[0] == 200
    e = engine.ledger()["entries"][0]
    assert e == {"order_id": a, "courier_id": "c1", "restaurant_id": "r1", "price": 10000,
                 "restaurant": 3500, "courier": 750, "platform": 2250,
                 "second_restaurant_id": "r2", "second_restaurant": 3500}
    assert engine.summary()["restaurant_total"] == 7000
    assert split_price2(10002, 0, True) == (3501, 3500, 600, 2401) and split_price2(1000, 0, False) == (700, 0, 300, 0)
    check_invariants(engine)


def test_reference_places_two_pickups_next_to_each_other_in_either_order():
    # From r1 first is as good as r2 first: the tie takes r1 first.
    seed = make_seed({"r1": ((0, 0), 0), "r2": ((10, 0), 0)}, {"c1": (0, 0)})
    engine = Engine(seed, policy="reference")
    a = place(engine, "r1", xy(10, 5), 9000, 0, second="r2")[1]["order"]["order_id"]
    assert engine.policy.plans["c1"] == [(a, "pickup"), (a, "second_pickup"), (a, "dropoff")]
    # A courier west of both restaurants goes to r2 (nearer) first: r1 first would arrive at
    # 1900, 500 s late (6500 < 3/4 of 9000); r2 first arrives at 1500, 100 s late (8500).
    seed = make_seed({"r1": ((70, 0), 0), "r2": ((60, 0), 0)}, {"c1": (0, 0)})
    engine = Engine(seed, policy="reference")
    status, body = place(engine, "r1", xy(70, 5), 9000, 0, second="r2")
    a = body["order"]["order_id"]
    assert status == 201
    assert engine.policy.plans["c1"] == [(a, "second_pickup"), (a, "pickup"), (a, "dropoff")]
    assert body["routes"][0]["stops"][0] == {"order_id": a, "action": "second_pickup"}
    assert engine.get_courier("c1")["status"] == "to_pickup"


def load_stage3_engine():
    """The frozen stage-3 engine, imported from stage-3/app under another package name."""
    name = "stage3_app"
    if name not in sys.modules:
        root = STAGE_DIR.parent / "stage-3" / "app"
        spec = importlib.util.spec_from_file_location(name, root / "__init__.py",
                                                      submodule_search_locations=[str(root)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return importlib.import_module(name + ".engine").Engine


def test_a_stage_three_state_converts_and_the_day_continues():
    Stage3Engine = load_stage3_engine()
    rng = random.Random(77)
    seed = random_shifts(rng, random_world(rng, 25, 14, 50, 350, caps=(1, 4), traffic=RUSH), 0.5, 5 * 3600)
    orders = random_orders(rng, seed, 600, day=5 * 3600, reach=30, scheduled=0.15)
    sim3 = Sim(Stage3Engine(seed, policy="reference"), orders)
    sim3.run_until(2 * 3600 + 13)
    state3 = json.loads(json.dumps(sim3.engine.to_state()))
    assert state3["version"] == 3
    engine = Engine.from_state(state3)
    assert engine.policy.to_state() == state3["policy"]["state"]
    assert all(not c["offline"] and c["undo"] is None for c in engine.couriers.values())
    assert all(o[k] is None for o in engine.orders.values() for k in STAGE4_ORDER_KEYS)
    assert stage3_ledger(engine.ledger(limit=10 ** 9)) == sim3.engine.ledger(limit=10 ** 9)
    assert stage3_summary(engine.summary()) == sim3.engine.summary()
    check_invariants(engine)
    sim4 = Sim(engine, orders)
    sim4.set_state(sim3.state())
    mark = len(sim3.log)
    sim3.run_until(5 * 3600 + 7200)
    sim4.run_until(5 * 3600 + 7200)
    assert engine.stats()["net_dispatches"] == sim3.engine.stats()["net_dispatches"]
    assert without_stage4_fields(sim4.log) == sim3.log[mark:] and len(sim4.log) > 100
    assert stage3_summary(engine.summary()) == sim3.engine.summary()
    # A stage-3 state saved under stage 3's default policy: with S4-E1 registered, the stored
    # name resolves to it; a name stage 4 does not have loads under the stage-4 default (L9).
    state3["policy"]["name"] = "replan-scheduled"
    state3["policy"]["state"]["replaced"] = []
    assert Engine.from_state(state3).policy.name == "replan-scheduled"
    state3["policy"]["name"] = "idle-takes-over"
    assert Engine.from_state(state3).policy.name == policy_module.DEFAULT_POLICY
    bad = json.loads(json.dumps(engine.to_state()))
    bad["policy"]["name"] = "idle-takes-over"
    with pytest.raises(ValueError):
        Engine.from_state(bad)      # a version-4 state keeps its policy name strictly


@pytest.mark.parametrize("label,lo,hi,span,reach", [
    ("whole map, 4 h", 0, 399, 4 * 3600, 40),
    ("100x100 city, 3 h rush", 150, 249, 3 * 3600, 30),
])
def test_stage4_request_timing_at_largest_size(label, lo, hi, span, reach):
    rng = random.Random(4242)
    seed, orders, cancels, off = random_day4(rng, 300, 200, 5000, span, reach=reach, lo=lo, hi=hi,
                                             traffic=RUSH, shifts=0.5, scheduled=0.15, two=0.2,
                                             cancel=0.1, offline=0.1)
    engine = Engine(seed, policy="reference")
    sim = Sim4(engine, orders, cancels, off, 0.05, rng_seed=1)
    sim.run_until(span + 6 * 3600)
    every = sorted(sim.request_times)
    p99 = every[int(len(every) * 0.99)]
    summary = engine.summary()
    print(f"\n[stage 4, {label}] requests {len(every)}; mean {1000 * sum(every) / len(every):.2f} ms, "
          f"p99 {1000 * p99:.2f} ms, max {1000 * every[-1]:.2f} ms; accepted {summary['accepted']}, "
          f"cancelled {summary['cancelled']}, delivered {summary['delivered']}, net {engine.stats()['net_dispatches']}")
    check_invariants(engine)
    assert every[-1] < 0.25


# --------------------------------------------------------------------------- S4-E1 replan-scheduled

def replan_world4(world_seed, table=None, shifts=0.4, n_orders=300, day=3 * 3600):
    rng = random.Random(world_seed)
    return random_day4(rng, 10, 7, n_orders, day, lo=150, hi=249, traffic=TABLES[table],
                       shifts=shifts, scheduled=0.35, two=0.3, cancel=0.1, offline=0.3)


@pytest.mark.parametrize("world_seed,table,shifts", [
    (451, None, 0.0), (452, "RUSH", 0.5), (453, "FALLING", 0.3), (454, "RISING", 0.0),
])
def test_replan_scheduled_pruned_matches_unpruned_reading_stage4(monkeypatch, world_seed, table, shifts):
    monkeypatch.setitem(policy_module.POLICIES, UnprunedReplanScheduledPolicy.name,
                        UnprunedReplanScheduledPolicy)
    day = 3 * 3600
    seed, orders, cancels, off = replan_world4(world_seed, table, shifts)
    logs = []
    for name in ("replan-scheduled", UnprunedReplanScheduledPolicy.name, "reference"):
        sim = Sim4(Engine(seed, policy=name), orders, cancels, off, 0.1, rng_seed=world_seed)
        sim.run_until(day + 5 * 3600)
        check_invariants(sim.engine)
        check_responses(sim.log)
        logs.append(sim.log)
    assert logs[0] == logs[1]
    print(f"\n[world {world_seed}] replan-scheduled differs from reference: {logs[0] != logs[2]}")


def test_replan_scheduled_stage4_is_deterministic_and_its_state_round_trips():
    day = 3 * 3600
    end = day + 5 * 3600
    seed, orders, cancels, off = replan_world4(455, "RUSH", 0.5)
    a = Sim4(Engine(seed, policy="replan-scheduled"), orders, cancels, off, 0.1, rng_seed=5)
    a.run_until(end)
    b = Sim4(Engine(seed, policy="replan-scheduled"), orders, cancels, off, 0.1, rng_seed=5)
    b.run_until(end)
    assert a.log == b.log
    # mid-day state (with orders already re-placed) round-trips and the day continues the same
    x = Sim4(Engine(seed, policy="replan-scheduled"), orders, cancels, off, 0.1, rng_seed=5)
    x.run_until(5000)
    state = json.loads(json.dumps(x.engine.to_state()))
    assert state["policy"]["name"] == "replan-scheduled" and state["policy"]["state"]["replaced"]
    y = Sim4(Engine.from_state(state), orders, cancels, off, 0.1)
    y.set_state(x.state())
    assert y.engine.to_state() == x.engine.to_state()
    mark = len(x.log)
    x.run_until(end)
    y.run_until(end)
    assert y.log == x.log[mark:] and len(y.log) > 100
    assert y.engine.to_state() == x.engine.to_state()
    assert x.log == a.log


def test_replan_scheduled_stage4_moves_a_scheduled_order_when_its_window_opens():
    # As in S3-E1: S (scheduled, ready 4000, promised 5100) goes to c1 at 0 (a tie with c2,
    # whose shift starts at 2000). X (price 100000) then goes to c1 before S and pushes S to
    # 1260 s late. When S's window opens (tick at 2200) c2 makes it on time: it is moved to c2
    # and dispatched there. The reference leaves it on c1.
    seed = with_shifts(make_seed({"r1": ((0, 0), 60)}, {"c1": (0, 0), "c2": (5, 0)}),
                       {"c2": (2000, 30000)})
    tp, td = (lambda o: (o, "pickup")), (lambda o: (o, "dropoff"))
    for name, moved in (("reference", False), ("replan-scheduled", True)):
        engine = Engine(seed, policy=name)
        s = place(engine, "r1", xy(10, 0), 4000, 0, scheduled_for=4000)[1]
        assert s["dispatches"] == []
        s = s["order"]["order_id"]
        assert engine.policy.plans["c1"] == [tp(s), td(s)]
        status, body = place(engine, "r1", xy(0, 150), 100000, 100)
        x = body["order"]["order_id"]
        assert status == 201 and body["dispatches"] == [{"courier_id": "c1", "order_id": x}]
        assert engine.policy.plans["c1"] == [tp(x), td(x), tp(s), td(s)]
        assert engine.report("c1", "picked_up", x, 160)[0] == 200
        assert engine.tick(2199)[1]["dispatches"] == []       # S's window opens at 2200
        body = engine.tick(2200)[1]
        if moved:
            assert body["dispatches"] == [{"courier_id": "c2", "order_id": s}]
            assert engine.policy.plans == {"c1": [td(x)], "c2": [tp(s), td(s)]}
            assert engine.policy.to_state()["replaced"] == [s]
        else:
            assert body["dispatches"] == []
            assert engine.policy.plans == {"c1": [td(x), tp(s), td(s)], "c2": []}
        plans = copy.deepcopy(engine.policy.plans)
        engine.tick(2260)                                    # at most once: nothing moves again
        assert engine.policy.plans == plans


def test_replan_scheduled_stage4_skips_offline_couriers_and_cancelled_orders():
    # The same day with c2 offline before S's window opens: no move; and a cancelled S is
    # never a candidate.
    seed = with_shifts(make_seed({"r1": ((0, 0), 60)}, {"c1": (0, 0), "c2": (5, 0)}),
                       {"c2": (0, 30000)})
    engine = Engine(seed, policy="replan-scheduled")
    s = place(engine, "r1", xy(10, 0), 4000, 0, scheduled_for=4000)[1]["order"]["order_id"]
    owner = next(c for c, plan in engine.policy.plans.items() if (s, "pickup") in plan)
    other = "c2" if owner == "c1" else "c1"
    assert engine.report(other, "offline", None, 100)[0] == 200
    body = engine.tick(2200)[1]
    assert (s, "pickup") in engine.policy.plans[owner] and body["dispatches"] in (
        [], [{"courier_id": owner, "order_id": s}])
    engine = Engine(seed, policy="replan-scheduled")
    s = place(engine, "r1", xy(10, 0), 4000, 0, scheduled_for=4000)[1]["order"]["order_id"]
    assert engine.cancel_order(s, 100)[0] == 200
    assert engine.tick(2200)[1]["dispatches"] == []
    assert engine.policy.to_state()["replaced"] == []

