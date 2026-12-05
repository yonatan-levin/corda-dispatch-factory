"""Unit tests for the stage-1 domain engine and the §12 reference policy (no HTTP)."""

import copy
import heapq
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
from app.policy import AcceptHalfPolicy, AcceptPositivePolicy, ReferencePolicy  # noqa: E402
from app.rules import late_value, split_price, travel_seconds  # noqa: E402


# --------------------------------------------------------------------------- helpers

def make_seed(restaurants, couriers, customers=("u1",)):
    """restaurants: {id: ((x, y), prep)}, couriers: {id: (x, y)}."""
    return {
        "restaurants": [
            {"restaurant_id": rid, "location": {"x": x, "y": y}, "prep_seconds": prep}
            for rid, ((x, y), prep) in restaurants.items()
        ],
        "couriers": [
            {"courier_id": cid, "location": {"x": x, "y": y}, "token": f"tok-{cid}"}
            for cid, (x, y) in couriers.items()
        ],
        "customers": [{"customer_id": u, "token": f"tok-{u}"} for u in customers],
        "ops_token": "tok-ops",
    }


def xy(x, y):
    return {"x": x, "y": y}


def place(engine, restaurant_id, dropoff, price, at, customer_id="u1"):
    return engine.place_order(customer_id, restaurant_id, dropoff, price, at)


def spec_engine(couriers=None):
    """The spec's example world: r1 at (10, 12) with 600 s prep."""
    return Engine(make_seed({"r1": ((10, 12), 600)}, couriers or {"c1": (3, 40)}), policy="reference")


class Sim:
    """A minimal stand-in for the courier, customer and ops apps of §7/§8.

    Orders arrive at their times, ticks every 60 s, and each dispatched courier reports
    picked_up at max(arrival at the restaurant, ready_at) and delivered after the ride, exactly
    as §7 describes. Every request and its response is logged so two runs can be compared.
    """

    def __init__(self, engine, orders, tick_every=60):
        self.engine = engine
        self.orders = list(orders)          # (at, restaurant_id, (x, y), price), sorted by at
        self.next_order = 0
        self.tick_every = tick_every
        self.next_tick = 0
        self.events = []                    # heap of (at, seq, courier_id, event, order_id)
        self.seq = 0
        self.log = []
        self.place_times = []

    def _follow(self, dispatches, at):
        for d in dispatches:
            cid, oid = d["courier_id"], d["order_id"]
            courier = self.engine.get_courier(cid)
            order = self.engine.get_order(oid)
            rloc = self.engine.restaurants[order["restaurant_id"]]["location"]
            pick = max(at + travel_seconds(courier["location"], rloc), order["ready_at"])
            self.seq += 1
            heapq.heappush(self.events, (pick, self.seq, cid, "picked_up", oid))

    def run_until(self, end):
        while True:
            t_order = self.orders[self.next_order][0] if self.next_order < len(self.orders) else None
            t_event = self.events[0][0] if self.events else None
            t_tick = self.next_tick
            candidates = [t for t in (t_order, t_event, t_tick) if t is not None]
            t = min(candidates)
            if t > end:
                return
            if t_event is not None and t_event == t:
                at, _, cid, event, oid = heapq.heappop(self.events)
                status, body = self.engine.report(cid, event, oid, at)
                self.log.append(("report", cid, event, oid, at, status, body))
                assert status == 200, body
                if event == "picked_up":
                    order = self.engine.get_order(oid)
                    rloc = self.engine.restaurants[order["restaurant_id"]]["location"]
                    self.seq += 1
                    heapq.heappush(self.events, (at + travel_seconds(rloc, order["dropoff"]), self.seq,
                                                 cid, "delivered", oid))
                self._follow(body["dispatches"], at)
            elif t_order is not None and t_order == t:
                at, rid, (x, y), price = self.orders[self.next_order]
                self.next_order += 1
                started = time.perf_counter()
                status, body = place(self.engine, rid, xy(x, y), price, at)
                self.place_times.append(time.perf_counter() - started)
                self.log.append(("order", rid, x, y, price, at, status, body))
                if status == 201:
                    self._follow(body["dispatches"], at)
            else:
                status, body = self.engine.tick(t)
                self.next_tick += self.tick_every
                self.log.append(("tick", t, status, body))
                assert status == 200, body
                self._follow(body["dispatches"], t)


def random_world(rng, n_restaurants, n_couriers, lo=0, hi=399, prep=(300, 1500)):
    """Restaurants and couriers uniform in the square [lo, hi]²."""
    restaurants = {
        f"r{i}": ((rng.randint(lo, hi), rng.randint(lo, hi)), rng.randrange(*prep))
        for i in range(1, n_restaurants + 1)
    }
    couriers = {f"c{i}": (rng.randint(lo, hi), rng.randint(lo, hi)) for i in range(1, n_couriers + 1)}
    return make_seed(restaurants, couriers, customers=("u1", "u2"))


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


class UnprunedReferencePolicy(ReferencePolicy):
    """§12 read literally: build every candidate queue and value it from scratch."""

    name = "unpruned-reference"

    def _queue_value(self, queue_infos, start):
        t, x, y = start
        total = 0
        for rx, ry, dx, dy, ready, prom, price, ride in queue_infos:
            if t > prom:
                return None
            pick = max(t + travel_seconds(xy(x, y), xy(rx, ry)), ready)
            arr = pick + ride
            if arr - prom > 1800:
                return None
            total += late_value(price, arr - prom)
            t, x, y = arr, dx, dy
        return total

    def place(self, order, at):
        new = self._order_info(order)
        best = None
        for cid in self.engine.courier_ids:
            start = self._next_free(cid, at)
            infos = [self._info[oid] for oid in self.queues[cid]]
            old = self._queue_value(infos, start)
            for i in range(len(infos) + 1):
                value = self._queue_value(infos[:i] + [new] + infos[i:], start)
                if value is None:
                    continue
                rise = value - old
                if best is None or rise > best[0]:
                    best = (rise, cid, i)
        if best is None or self._cannot_accept(best[0], order["price"]):
            return False
        self.queues[best[1]].insert(best[2], order["order_id"])
        self._info[order["order_id"]] = new
        return True


class UnprunedAcceptPositivePolicy(UnprunedReferencePolicy):
    """E1 read literally: the unpruned search with E1's acceptance test."""

    name = "unpruned-accept-positive"
    _cannot_accept = staticmethod(AcceptPositivePolicy._cannot_accept)


class UnprunedAcceptHalfPolicy(UnprunedReferencePolicy):
    """E1b read literally: the unpruned search with E1b's acceptance test."""

    name = "unpruned-accept-half"
    _cannot_accept = staticmethod(AcceptHalfPolicy._cannot_accept)


class UnprunedLeastDelayPolicy(UnprunedReferencePolicy):
    """E2 read literally: value and end time of every candidate queue from scratch; max rise,
    then min delta_end, then courier_id, then position; then the reference acceptance test."""

    name = "unpruned-least-delay"

    def _queue_eval(self, queue_infos, start):
        t, x, y = start
        total = 0
        for rx, ry, dx, dy, ready, prom, price, ride in queue_infos:
            if t > prom:
                return None
            pick = max(t + travel_seconds(xy(x, y), xy(rx, ry)), ready)
            arr = pick + ride
            if arr - prom > 1800:
                return None
            total += late_value(price, arr - prom)
            t, x, y = arr, dx, dy
        return total, t

    def place(self, order, at):
        new = self._order_info(order)
        best = None
        for cid in self.engine.courier_ids:
            start = self._next_free(cid, at)
            infos = [self._info[oid] for oid in self.queues[cid]]
            old = self._queue_eval(infos, start)
            for i in range(len(infos) + 1):
                cand = self._queue_eval(infos[:i] + [new] + infos[i:], start)
                if cand is None:
                    continue
                rise, delta = cand[0] - old[0], cand[1] - old[1]
                if best is None or rise > best[0] or (rise == best[0] and delta < best[1]):
                    best = (rise, delta, cid, i)
        if best is None or self._cannot_accept(best[0], order["price"]):
            return False
        self.queues[best[2]].insert(best[3], order["order_id"])
        self._info[order["order_id"]] = new
        return True


class UnprunedIdleTakesOverPolicy(policy_module.IdleTakesOver, UnprunedReferencePolicy):
    """E3 with the unpruned §12 placement: checks the pruned search on E3's queue states."""

    name = "unpruned-idle-takes-over"


class UnprunedLeastDelayIdlePolicy(policy_module.IdleTakesOver, UnprunedLeastDelayPolicy):
    """E2 + E3 with the unpruned E2 placement."""

    name = "unpruned-least-delay+idle"


class UnprunedArrivalTieIdlePolicy(policy_module.IdleTakesOver, UnprunedReferencePolicy):
    """E5 read literally: every candidate queue valued from scratch; max rise, then the
    earliest arrival of the new order, then courier_id, then position; E3 dispatch."""

    name = "unpruned-idle+arrival-tie"

    def _queue_eval(self, queue_infos, start, new_index):
        t, x, y = start
        total = 0
        new_arr = None
        for k, (rx, ry, dx, dy, ready, prom, price, ride) in enumerate(queue_infos):
            if t > prom:
                return None
            pick = max(t + travel_seconds(xy(x, y), xy(rx, ry)), ready)
            arr = pick + ride
            if arr - prom > 1800:
                return None
            total += late_value(price, arr - prom)
            if k == new_index:
                new_arr = arr
            t, x, y = arr, dx, dy
        return total, new_arr

    def place(self, order, at):
        new = self._order_info(order)
        best = None
        for cid in self.engine.courier_ids:
            start = self._next_free(cid, at)
            infos = [self._info[oid] for oid in self.queues[cid]]
            old = self._queue_eval(infos, start, -1)
            for i in range(len(infos) + 1):
                cand = self._queue_eval(infos[:i] + [new] + infos[i:], start, i)
                if cand is None:
                    continue
                rise, arr = cand[0] - old[0], cand[1]
                if best is None or rise > best[0] or (rise == best[0] and arr < best[1]):
                    best = (rise, arr, cid, i)
        if best is None or self._cannot_accept(best[0], order["price"]):
            return False
        self.queues[best[2]].insert(best[3], order["order_id"])
        self._info[order["order_id"]] = new
        return True


class UnprunedIdleFullValuePolicy(policy_module.IdleTakesOver, UnprunedReferencePolicy):
    """E6 read literally: the unpruned search with E6's acceptance test; E3 dispatch."""

    name = "unpruned-idle+full-value"
    _cannot_accept = staticmethod(policy_module.IdleFullValuePolicy._cannot_accept)


# Every registered policy and its literal, unpruned reading.
UNPRUNED = {
    "idle+arrival-tie": UnprunedArrivalTieIdlePolicy,
    "idle+full-value": UnprunedIdleFullValuePolicy,
    "reference": UnprunedReferencePolicy,
    "accept-positive": UnprunedAcceptPositivePolicy,
    "accept-half": UnprunedAcceptHalfPolicy,
    "least-delay": UnprunedLeastDelayPolicy,
    "idle-takes-over": UnprunedIdleTakesOverPolicy,
    "least-delay+idle": UnprunedLeastDelayIdlePolicy,
}


def check_invariants(engine):
    """§1 rules 1-3 and 5 on a whole engine state."""
    carrying = {}
    for cid in engine.courier_ids:
        c = engine.get_courier(cid)
        if c["status"] == "idle":
            assert c["order_id"] is None
        else:
            assert c["order_id"] not in carrying.values()
            carrying[cid] = c["order_id"]
    for oid, o in engine.orders.items():
        if o["status"] in ("dispatched", "picked_up"):
            assert carrying.get(o["courier_id"]) == oid
        if o["status"] == "placed":
            assert o["courier_id"] is None and o["dispatched_at"] is None
    ledger = engine.ledger(limit=10 ** 9)["entries"]
    assert len({e["order_id"] for e in ledger}) == len(ledger)
    for e in ledger:
        assert e["restaurant"] + e["courier"] + e["platform"] == e["price"]


# --------------------------------------------------------------------------- §6 times

def test_ready_at_and_promised_by_on_spec_numbers():
    engine = spec_engine(couriers={"c1": (3, 40)})
    status, body = place(engine, "r1", xy(30, 18), 8400, 3605)
    assert status == 201
    order = body["order"]
    assert order["placed_at"] == 3605
    assert order["ready_at"] == 3605 + 600 == 4205
    assert order["promised_by"] == 4205 + 20 * (20 + 6) + 900 == 5625
    assert order["customer_id"] == "u1" and order["restaurant_id"] == "r1"
    assert order["dropoff"] == xy(30, 18) and order["price"] == 8400
    assert set(order) == {"order_id", "customer_id", "restaurant_id", "dropoff", "price", "status",
                          "placed_at", "ready_at", "promised_by", "courier_id", "dispatched_at",
                          "picked_up_at", "delivered_at"}
    assert engine.order_owner(order["order_id"]) == "u1"
    assert engine.max_at == 3605


def test_travel_seconds():
    assert travel_seconds(xy(10, 12), xy(30, 18)) == 520
    assert travel_seconds(xy(0, 0), xy(399, 399)) == 20 * 798
    assert travel_seconds(xy(5, 5), xy(5, 5)) == 0


# --------------------------------------------------------------------------- §9 money and value

def test_split_on_spec_numbers():
    assert split_price(8400, 26) == (5880, 860, 1660)
    # The courier part is capped at what the restaurant leaves.
    assert split_price(1000, 100) == (700, 300, 0)
    assert split_price(1001, 0) == (700, 301, 0)


def test_split_and_ledger_through_a_delivery():
    engine = spec_engine(couriers={"c1": (10, 12)})
    status, body = place(engine, "r1", xy(30, 18), 8400, 3605)
    assert status == 201
    oid = body["order"]["order_id"]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": oid}]
    assert engine.report("c1", "picked_up", oid, 4205)[0] == 200
    status, body = engine.report("c1", "delivered", oid, 4725)
    assert status == 200
    assert body["courier"] == {"courier_id": "c1", "status": "idle", "location": xy(30, 18),
                               "order_id": None, "delivered_count": 1}
    assert engine.ledger()["entries"] == [{"order_id": oid, "courier_id": "c1", "restaurant_id": "r1",
                                           "price": 8400, "restaurant": 5880, "courier": 860,
                                           "platform": 1660}]
    summary = engine.summary()
    assert summary == {"at": 4725, "accepted": 1, "delivered": 1, "value": 8400,
                       "restaurant_total": 5880, "courier_total": 860, "platform_total": 1660}
    order = engine.get_order(oid)
    assert (order["status"], order["courier_id"], order["dispatched_at"], order["picked_up_at"],
            order["delivered_at"]) == ("delivered", "c1", 3605, 4205, 4725)


@pytest.mark.parametrize("late, expected", [
    (-100, 9000), (0, 9000), (1, 9000 * 1799 // 1800), (900, 4500), (1800, 0), (1801, -4500),
])
def test_value_table(late, expected):
    assert late_value(9000, late) == expected


def test_value_table_odd_price_floors():
    assert late_value(1001, 1) == 1001 * 1799 // 1800 == 1000
    assert late_value(1001, 5000) == -500


@pytest.mark.parametrize("late", [0, 1, 1800, 1801])
def test_delivered_value_in_summary(late):
    engine = spec_engine(couriers={"c1": (10, 12)})
    status, body = place(engine, "r1", xy(10, 12), 9000, 0)
    order = body["order"]
    oid = order["order_id"]
    assert order["promised_by"] == 600 + 0 + 900
    assert engine.report("c1", "picked_up", oid, 600)[0] == 200
    assert engine.report("c1", "delivered", oid, order["promised_by"] + late)[0] == 200
    assert engine.summary()["value"] == late_value(9000, late)


def test_undelivered_penalty_only_past_promised_by_plus_1800_and_only_once():
    engine = spec_engine(couriers={"c1": (10, 12)})
    status, body = place(engine, "r1", xy(10, 12), 9001, 0)
    oid = body["order"]["order_id"]
    promised_by = body["order"]["promised_by"]
    assert engine.tick(promised_by + 1800)[0] == 200
    assert engine.summary()["value"] == 0
    assert engine.tick(promised_by + 1801)[0] == 200
    assert engine.summary()["value"] == -4500
    assert engine.tick(promised_by + 5000)[0] == 200
    assert engine.summary()["value"] == -4500
    # Delivering after that point does not change the order's value or count it twice.
    assert engine.report("c1", "picked_up", oid, promised_by + 5000)[0] == 200
    assert engine.report("c1", "delivered", oid, promised_by + 6000)[0] == 200
    summary = engine.summary()
    assert summary["value"] == -4500 and summary["delivered"] == 1 and summary["accepted"] == 1


# --------------------------------------------------------------------------- §3 stale_time

def test_stale_time():
    engine = spec_engine()
    assert engine.tick(100)[0] == 200
    before = engine.to_state()
    status, body = place(engine, "r1", xy(30, 18), 8400, 99)
    assert (status, body["error"]["code"]) == (409, "stale_time")
    assert set(body["error"]) == {"code", "message"}
    status, body = engine.tick(99)
    assert (status, body["error"]["code"]) == (409, "stale_time")
    assert engine.report("c1", "picked_up", "o000001", 99)[1]["error"]["code"] == "stale_time"
    assert engine.to_state() == before
    # Equal at is not stale.
    assert engine.tick(100)[0] == 200
    assert place(engine, "r1", xy(30, 18), 8400, 100)[0] == 201


def test_refusal_does_not_raise_max_at_or_consume_an_id():
    # A courier so far away that any order is more than 1800 s late: always refused.
    engine = Engine(make_seed({"r1": ((399, 399), 300)}, {"c1": (0, 0)}), policy="reference")
    status, body = place(engine, "r1", xy(399, 399), 5000, 50)
    assert (status, body["error"]["code"]) == (409, "no_capacity")
    assert engine.max_at == 0
    assert engine.summary()["accepted"] == 0
    assert engine.list_orders() == {"orders": [], "has_more": False}
    assert engine.tick(10)[0] == 200


# --------------------------------------------------------------------------- §7 reports

def test_report_refusal_order_and_no_change():
    engine = Engine(make_seed({"r1": ((10, 12), 600)}, {"c1": (10, 12), "c2": (390, 390)}),
                    policy="reference")
    oid = place(engine, "r1", xy(12, 12), 5000, 0)[1]["order"]["order_id"]
    assert engine.get_courier("c1")["order_id"] == oid
    before = engine.to_state()

    def code(*args):
        status, body = engine.report(*args)
        assert status == 409
        return body["error"]["code"]

    # Courier with no order (another courier's order), and an unknown id: wrong_order.
    assert code("c2", "picked_up", oid, 700) == "wrong_order"
    assert code("c1", "picked_up", "o999999", 700) == "wrong_order"
    # wrong_order wins over wrong_state (delivered while to_pickup, for an unknown order).
    assert code("c1", "delivered", "nope", 700) == "wrong_order"
    # Its own order but the wrong state.
    assert code("c1", "delivered", oid, 10) == "wrong_state"
    # not_ready: picked_up before ready_at.
    assert code("c1", "picked_up", oid, 599) == "not_ready"
    assert engine.to_state() == before
    # stale_time comes before all of them.
    assert engine.tick(50)[0] == 200
    before = engine.to_state()
    assert code("c1", "picked_up", "nope", 49) == "stale_time"
    assert engine.to_state() == before

    # Guards for checks the HTTP layer makes first (§4: path ids, then the body).
    assert engine.report("c9", "picked_up", oid, 600)[0] == 404
    assert engine.report("c1", "lost", oid, 600)[0] == 422
    assert engine.to_state() == before

    assert engine.report("c1", "picked_up", oid, 600)[0] == 200
    assert code("c1", "picked_up", oid, 601) == "wrong_state"
    status, body = engine.report("c1", "delivered", oid, 640)
    assert status == 200
    assert code("c1", "delivered", oid, 641) == "wrong_order"


def test_picked_up_moves_courier_to_restaurant():
    engine = Engine(make_seed({"r1": ((10, 12), 600)}, {"c1": (20, 20)}), policy="reference")
    oid = place(engine, "r1", xy(12, 12), 5000, 0)[1]["order"]["order_id"]
    courier = engine.get_courier("c1")
    assert courier == {"courier_id": "c1", "status": "to_pickup", "location": xy(20, 20),
                       "order_id": oid, "delivered_count": 0}
    status, body = engine.report("c1", "picked_up", oid, 600)
    assert status == 200 and body["dispatches"] == []
    assert body["courier"] == {"courier_id": "c1", "status": "to_dropoff", "location": xy(10, 12),
                               "order_id": oid, "delivered_count": 0}
    assert engine.get_order(oid)["status"] == "picked_up"


# --------------------------------------------------------------------------- §8 / §12 dispatching

def test_order_placed_while_courier_idle_is_dispatched_in_same_response():
    engine = spec_engine(couriers={"c1": (3, 40)})
    status, body = place(engine, "r1", xy(30, 18), 8400, 3605)
    assert status == 201
    order = body["order"]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": order["order_id"]}]
    assert order["status"] == "dispatched"
    assert order["courier_id"] == "c1" and order["dispatched_at"] == 3605
    assert engine.get_courier("c1")["status"] == "to_pickup"


def test_courier_tie_goes_to_lowest_courier_id_as_string():
    # c10 and c2 are equally placed; "c10" < "c2" as strings.
    engine = Engine(make_seed({"r1": ((100, 100), 600)}, {"c2": (100, 100), "c10": (100, 100)}),
                    policy="reference")
    status, body = place(engine, "r1", xy(110, 100), 5000, 0)
    assert body["dispatches"] == [{"courier_id": "c10", "order_id": body["order"]["order_id"]}]


def test_position_tie_goes_to_earliest_position_and_delivered_courier_is_redispatched():
    # Everything at one point, long prep: every queue order is on time, so positions tie.
    engine = Engine(make_seed({"r1": ((50, 50), 3000)}, {"c1": (50, 50)}), policy="reference")
    a = place(engine, "r1", xy(50, 50), 5000, 0)[1]
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    b = place(engine, "r1", xy(50, 50), 5000, 1)[1]
    c = place(engine, "r1", xy(50, 50), 5000, 2)[1]
    assert b["dispatches"] == [] and c["dispatches"] == []
    assert engine.policy.queues["c1"] == [c["order"]["order_id"], b["order"]["order_id"]]
    aid = a["order"]["order_id"]
    assert engine.report("c1", "picked_up", aid, 3000)[0] == 200
    status, body = engine.report("c1", "delivered", aid, 3000)
    assert status == 200
    # Idle from the delivery and dispatched again in the same response.
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": c["order"]["order_id"]}]
    assert body["courier"] == {"courier_id": "c1", "status": "to_pickup", "location": xy(50, 50),
                               "order_id": c["order"]["order_id"], "delivered_count": 1}
    assert engine.get_order(c["order"]["order_id"])["dispatched_at"] == 3000


def test_three_quarters_threshold():
    # Courier 100 blocks (2000 s) from both restaurants; the order goes from the restaurant
    # straight to its own location (no ride). late = 2000 - prep - 900.
    seed = make_seed({"rA": ((100, 0), 650), "rB": ((100, 0), 649)}, {"c1": (0, 0)})
    # prep 650: late 450, value 7200 * 1350 / 1800 = 5400 = 3/4 of 7200: accepted.
    engine = Engine(seed, policy="reference")
    status, body = place(engine, "rA", xy(100, 0), 7200, 0)
    assert status == 201
    assert body["order"]["promised_by"] == 650 + 900
    # prep 649: late 451, value 5396 < 5400: refused.
    engine = Engine(seed, policy="reference")
    status, body = place(engine, "rB", xy(100, 0), 7200, 0)
    assert (status, body["error"]["code"]) == (409, "no_capacity")


def test_accept_positive_threshold():
    # 3/4 geometry: courier 100 or 150 blocks away, no ride, so late = arrival - prep - 900.
    seed = make_seed({"rB": ((100, 0), 649), "rZ": ((150, 0), 300), "rP": ((150, 0), 301)},
                     {"c1": (0, 0)})
    # late 451 -> value 5396 < 3/4 of 7200: the reference refuses, E1 accepts and dispatches.
    assert place(Engine(seed, policy="reference"), "rB", xy(100, 0), 7200, 0)[0] == 409
    status, body = place(Engine(seed, policy="accept-positive"), "rB", xy(100, 0), 7200, 0)
    assert status == 201
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": body["order"]["order_id"]}]
    # Arrival 3000: prep 300 -> late 1800 -> value 0, a rise of 0, refused.
    status, body = place(Engine(seed, policy="accept-positive"), "rZ", xy(150, 0), 1800, 0)
    assert (status, body["error"]["code"]) == (409, "no_capacity")
    # prep 301 -> late 1799 -> value floor(1800 * 1 / 1800) = 1 > 0, accepted.
    assert place(Engine(seed, policy="accept-positive"), "rP", xy(150, 0), 1800, 0)[0] == 201


def test_accept_positive_refuses_a_negative_rise():
    # r1 at (0, 0) with no prep, one courier at the restaurant.
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), policy="accept-positive")
    a = place(engine, "r1", xy(20, 0), 100000, 0)[1]   # dispatched at once, free at 400 at (20, 0)
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    c = place(engine, "r1", xy(0, 45), 100000, 0)[1]   # queued: arrival 1700, promised 1800
    assert engine.policy.queues["c1"] == [c["order"]["order_id"]]
    # D (price 1000, ride 100, promised 1000). Before C: D on time (+1000) but C arrives at 1900,
    # 100 s late (-5556), rise -4556. After C: dispatched at 1700 > 1000, impossible.
    status, body = place(engine, "r1", xy(0, 5), 1000, 0)
    assert (status, body["error"]["code"]) == (409, "no_capacity")
    assert engine.policy.queues["c1"] == [c["order"]["order_id"]]
    assert engine.summary()["accepted"] == 2


def test_accept_half_threshold():
    # Courier 100 blocks away, no ride: late = 2000 - prep - 900.
    seed = make_seed({"rA": ((100, 0), 200), "rB": ((100, 0), 199)}, {"c1": (0, 0)})
    # prep 200 -> late 900 -> 3600, exactly half of 7200: accepted (reference refuses).
    assert place(Engine(seed, policy="accept-half"), "rA", xy(100, 0), 7200, 0)[0] == 201
    assert place(Engine(seed, policy="reference"), "rA", xy(100, 0), 7200, 0)[0] == 409
    # prep 199 -> late 901 -> 3596 < 3600: refused.
    status, body = place(Engine(seed, policy="accept-half"), "rB", xy(100, 0), 7200, 0)
    assert (status, body["error"]["code"]) == (409, "no_capacity")


def test_least_delay_prefers_the_courier_whose_queue_grows_least():
    # Both couriers deliver on time (equal rise = price). c1 is 30 blocks away, c2 is 5:
    # delta_end is 800 for c1 and 300 for c2. The reference takes the lowest id.
    seed = make_seed({"r1": ((100, 100), 0)}, {"c1": (100, 130), "c2": (100, 105)})
    for name, expected in (("reference", "c1"), ("least-delay", "c2")):
        status, body = place(Engine(seed, policy=name), "r1", xy(110, 100), 5000, 0)
        assert status == 201
        assert body["dispatches"] == [{"courier_id": expected,
                                       "order_id": body["order"]["order_id"]}], name


def test_least_delay_keeps_the_rise_first_and_the_reference_threshold():
    # c2 is nearer, but only c1 delivers on time: the larger rise wins over the smaller delay.
    seed = make_seed({"r1": ((100, 100), 0)}, {"c1": (100, 140), "c2": (100, 190)})
    status, body = place(Engine(seed, policy="least-delay"), "r1", xy(100, 100), 5000, 0)
    assert body["dispatches"][0]["courier_id"] == "c1"
    # The 3/4 test is the reference's: late 451 is refused here too.
    seed = make_seed({"rB": ((100, 0), 649)}, {"c1": (0, 0)})
    assert place(Engine(seed, policy="least-delay"), "rB", xy(100, 0), 7200, 0)[0] == 409


def test_idle_courier_takes_over_a_queued_order():
    # Both couriers at the restaurant. A goes to c1. C ties on rise between c1's queue and the
    # idle c2, so the §12 tie rule queues it behind A on c1 (cause C3).
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0)})
    ref = Engine(seed, policy="reference")
    a = place(ref, "r1", xy(10, 0), 5000, 0)[1]
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    c = place(ref, "r1", xy(0, 10), 5000, 0)[1]
    assert c["dispatches"] == [] and ref.policy.queues["c1"] == [c["order"]["order_id"]]
    # With E3 the idle c2 takes C in the same response: it arrives at 200 instead of 600.
    eng = Engine(seed, policy="idle-takes-over")
    place(eng, "r1", xy(10, 0), 5000, 0)
    c = place(eng, "r1", xy(0, 10), 5000, 0)[1]
    assert c["dispatches"] == [{"courier_id": "c2", "order_id": c["order"]["order_id"]}]
    assert eng.policy.queues == {"c1": [], "c2": []}
    check_invariants(eng)


def test_idle_take_over_needs_an_idle_courier_with_an_empty_queue():
    # B ties onto c1's queue and the idle c2 takes it over (gain 0, time saved 200 s). Then
    # nobody is idle, so the next tied order stays queued.
    seed = make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0), "c2": (0, 0)})
    eng = Engine(seed, policy="idle-takes-over")
    place(eng, "r1", xy(5, 0), 5000, 0)                    # c1, free at 100 at (5, 0)
    b = place(eng, "r1", xy(0, 5), 5000, 0)[1]             # tie -> c1's queue, then c2 takes it
    assert b["dispatches"][0]["courier_id"] == "c2"
    # Nobody is idle now; a third order queues and stays queued.
    d = place(eng, "r1", xy(3, 0), 5000, 0)[1]
    assert d["dispatches"] == []
    queued = [oid for q in eng.policy.queues.values() for oid in q]
    assert queued == [d["order"]["order_id"]]
    check_invariants(eng)


def test_arrival_tie_gives_a_tie_to_the_earliest_arrival_where_no_courier_is_idle():
    # rA and rB share (0, 0); rA has no prep, rB 1000 s. c1 takes A1 (free at 800 at (0, 40));
    # A2 goes to c2 (free at 200 at (10, 0)). B from rB is on time with either: c1 arrives at
    # 1700, c2 at 1100. Nobody is idle, so E3 takes nothing over.
    seed = make_seed({"rA": ((0, 0), 0), "rB": ((0, 0), 1000)}, {"c1": (0, 0), "c2": (0, 0)})
    for name, expected in (("idle-takes-over", "c1"), ("idle+arrival-tie", "c2")):
        engine = Engine(seed, policy=name)
        a1 = place(engine, "rA", xy(0, 40), 5000, 0)[1]
        assert a1["dispatches"][0]["courier_id"] == "c1"
        a2 = place(engine, "rA", xy(10, 0), 5000, 0)[1]
        assert a2["dispatches"][0]["courier_id"] == "c2"
        b = place(engine, "rB", xy(0, 5), 5000, 0)[1]
        assert b["dispatches"] == []
        assert engine.policy.queues[expected] == [b["order"]["order_id"]], name
        check_invariants(engine)


def test_full_value_accepts_only_a_rise_equal_to_the_price():
    # 3/4 geometry: courier 100 blocks away, no ride, late = 2000 - prep - 900.
    seed = make_seed({"rA": ((100, 0), 650), "rT": ((100, 0), 1100)}, {"c1": (0, 0)})
    # late 450 -> 5400 = 3/4 of 7200: E3 accepts, E6 refuses.
    assert place(Engine(seed, policy="idle-takes-over"), "rA", xy(100, 0), 7200, 0)[0] == 201
    status, body = place(Engine(seed, policy="idle+full-value"), "rA", xy(100, 0), 7200, 0)
    assert (status, body["error"]["code"]) == (409, "no_capacity")
    # late 0 -> full value: accepted.
    assert place(Engine(seed, policy="idle+full-value"), "rT", xy(100, 0), 7200, 0)[0] == 201
    # An on-time order whose every placement delays a queued order is refused.
    engine = Engine(make_seed({"r1": ((0, 0), 0)}, {"c1": (0, 0)}), policy="idle+full-value")
    assert place(engine, "r1", xy(20, 0), 100000, 0)[0] == 201
    assert place(engine, "r1", xy(0, 45), 100000, 0)[0] == 201
    status, body = place(engine, "r1", xy(0, 5), 1000, 0)   # before C: C 100 s late
    assert (status, body["error"]["code"]) == (409, "no_capacity")


@pytest.mark.parametrize("name", sorted(n for n in policy_module.POLICIES if n != "reference"))
def test_experiments_keep_invariants_and_never_need_the_net_on_a_followed_day(name):
    rng = random.Random(7)
    seed = random_world(rng, 30, 20, 100, 300)
    engine = Engine(seed, policy=name)
    sim = Sim(engine, random_orders(rng, seed, 900, day=4 * 3600))
    sim.run_until(4 * 3600 + 7200)
    check_invariants(engine)
    assert engine.stats() == {"policy": name, "net_dispatches": 0}
    summary = engine.summary()
    assert summary["accepted"] > 0 and summary["delivered"] == summary["accepted"]
    for entry in sim.log:
        ds = entry[-1].get("dispatches", [])
        assert len({d["courier_id"] for d in ds}) == len(ds)
        assert len({d["order_id"] for d in ds}) == len(ds)


def test_queue_that_dispatches_an_order_after_its_promised_by_is_excluded():
    # One courier c1 at (0, 0), busy with A until 60. B (r2 at (40, 0), no ride, price 1000,
    # promised_by 961) waits in its queue and would be picked up at 860.
    engine = Engine(make_seed({"r1": ((0, 0), 60), "r2": ((40, 0), 60)}, {"c1": (0, 0)}),
                    policy="reference")
    a = place(engine, "r1", xy(0, 0), 5000, 0)[1]
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    status, b = place(engine, "r2", xy(40, 0), 1000, 1)
    assert status == 201 and b["order"]["promised_by"] == 961
    bid = b["order"]["order_id"]
    # C: r1 to (50, 0), price 100000, promised_by 1962.
    # Before B: C arrives at 1062 (full value) but B would be dispatched at 1062 > 961, so that
    #   queue is impossible, even though B would still arrive only 301 s late (rise 99832).
    # After B: C arrives at 2660, 698 s late, worth 61222 < 3/4 of 100000.
    status, body = place(engine, "r1", xy(50, 0), 100000, 2)
    assert (status, body["error"]["code"]) == (409, "no_capacity")
    assert engine.policy.queues["c1"] == [bid]
    assert engine.summary()["accepted"] == 2


def test_rule_4_net_dispatches_overdue_order_to_idle_courier():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10), "c2": (60, 10)}),
                    policy="reference")
    a = place(engine, "r1", xy(10, 10), 5000, 0)[1]
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    b = place(engine, "r1", xy(10, 10), 5000, 1)[1]
    bid = b["order"]["order_id"]
    # c1 (free at 600, at the restaurant) and the idle c2 (1000 s away) both deliver B on time:
    # the tie goes to c1, so B waits in c1's queue.
    assert b["dispatches"] == [] and engine.policy.queues["c1"] == [bid]
    # c1 never reports. At B's promised_by nothing happens; one second later the net fires.
    promised_by = b["order"]["promised_by"]
    assert engine.tick(promised_by)[1]["dispatches"] == []
    assert engine.stats()["net_dispatches"] == 0
    status, body = engine.tick(promised_by + 1)
    assert body["dispatches"] == [{"courier_id": "c2", "order_id": bid}]
    assert engine.stats()["net_dispatches"] == 1
    assert engine.policy.queues["c1"] == []
    # c1's later delivery does not dispatch B a second time.
    aid = a["order"]["order_id"]
    assert engine.report("c1", "picked_up", aid, promised_by + 2)[0] == 200
    assert engine.report("c1", "delivered", aid, promised_by + 3)[1]["dispatches"] == []
    check_invariants(engine)


def test_next_free_is_floored_at_the_pickup_step_and_at_delivery():
    # c1 at the restaurant; A rides 1000 s. Planned: pickup at 600 (ready), free at 1600.
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10)}), policy="reference")
    a = place(engine, "r1", xy(10, 60), 5000, 0)[1]["order"]["order_id"]
    assert engine.policy._next_free("c1", 0) == (1600, 10, 60)
    # c1 has not reported its pickup by 2000: it cannot pick up before 2000, so free = 3000.
    assert engine.policy._next_free("c1", 2000) == (3000, 10, 60)
    assert engine.report("c1", "picked_up", a, 2000)[0] == 200
    assert engine.policy._next_free("c1", 2000) == (3000, 10, 60)
    # Picked up and still not delivered past the planned arrival: free = at.
    assert engine.policy._next_free("c1", 3500) == (3500, 10, 60)
    # A tick that dispatches nothing still raises the highest accepted at.
    assert engine.tick(3500) == (200, {"dispatches": []})
    assert engine.max_at == 3500


def test_reference_never_needs_the_net_and_keeps_invariants_on_a_followed_day():
    rng = random.Random(7)
    seed = random_world(rng, 30, 20)
    engine = Engine(seed, policy="reference")
    sim = Sim(engine, random_orders(rng, seed, 600, day=6 * 3600))
    sim.run_until(6 * 3600 + 7200)
    check_invariants(engine)
    assert engine.stats()["net_dispatches"] == 0
    summary = engine.summary()
    assert summary["accepted"] > 0 and summary["delivered"] == summary["accepted"]
    # Every response names a courier and an order at most once.
    for entry in sim.log:
        ds = entry[-1].get("dispatches", [])
        assert len({d["courier_id"] for d in ds}) == len(ds)
        assert len({d["order_id"] for d in ds}) == len(ds)


@pytest.mark.parametrize("world_seed, n_rest, n_cour, lo, hi, n_orders, span, reach", [
    (1, 30, 12, 0, 399, 500, 6 * 3600, 40),      # spread out: short queues, many refusals
    (2, 8, 6, 150, 250, 500, 3 * 3600, 15),      # dense city: long queues, many ties
    (3, 5, 4, 200, 205, 400, 2 * 3600, 2),       # nearly one point: queues of dozens
    (4, 40, 25, 100, 300, 800, 4 * 3600, 30),
])
@pytest.mark.parametrize("policy", sorted(UNPRUNED))
def test_pruned_placement_matches_unpruned_reading(monkeypatch, policy, world_seed, n_rest, n_cour,
                                                   lo, hi, n_orders, span, reach):
    unpruned = UNPRUNED[policy]
    monkeypatch.setitem(policy_module.POLICIES, unpruned.name, unpruned)
    rng = random.Random(world_seed)
    seed = random_world(rng, n_rest, n_cour, lo, hi)
    orders = random_orders(rng, seed, n_orders, day=span, reach=reach)
    logs = []
    for name in (policy, unpruned.name):
        sim = Sim(Engine(seed, policy=name), orders)
        sim.run_until(span + 4 * 3600)
        check_invariants(sim.engine)
        logs.append(sim.log)
    assert logs[0] == logs[1]
    accepted = sum(1 for e in logs[0] if e[0] == "order" and e[-2] == 201)
    print(f"\n[{policy}, world {world_seed}] accepted {accepted} of {n_orders}")
    assert accepted > 0


def test_every_registered_policy_has_an_unpruned_cross_check():
    assert sorted(UNPRUNED) == sorted(policy_module.POLICIES)


def test_policy_env_var_selects_and_rejects(monkeypatch):
    seed = make_seed({"r1": ((10, 12), 600)}, {"c1": (3, 40)})
    monkeypatch.delenv("DISPATCH_POLICY", raising=False)
    assert Engine(seed).policy.name == "idle-takes-over"
    assert type(Engine(seed).policy) is policy_module.IdleTakesOverPolicy
    monkeypatch.setenv("DISPATCH_POLICY", "")
    assert Engine(seed).policy.name == "idle-takes-over"
    monkeypatch.setenv("DISPATCH_POLICY", "reference")
    assert Engine(seed).policy.name == "reference"
    monkeypatch.setenv("DISPATCH_POLICY", "no-such-policy")
    with pytest.raises(ValueError):
        Engine(seed)


# --------------------------------------------------------------------------- §6 lists, §9 ledger

def test_list_orders_order_filter_and_paging():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10), "c2": (12, 10)}),
                    policy="reference")
    ids = []
    for at in (0, 5, 5, 9):
        status, body = place(engine, "r1", xy(10, 10), 5000, at)
        assert status == 201
        ids.append(body["order"]["order_id"])
    assert ids == sorted(ids) == ["o000001", "o000002", "o000003", "o000004"]
    page = engine.list_orders(limit=2)
    assert [o["order_id"] for o in page["orders"]] == ids[:2] and page["has_more"] is True
    page = engine.list_orders(limit=2, after=ids[1])
    assert [o["order_id"] for o in page["orders"]] == ids[2:] and page["has_more"] is False
    assert engine.list_orders(limit=200, after=ids[-1]) == {"orders": [], "has_more": False}
    assert engine.list_orders(after="o424242") is None
    # Only the first order is dispatched (c1 wins every tie and queues the rest, §12).
    dispatched = engine.list_orders(status="dispatched")["orders"]
    placed = engine.list_orders(status="placed")["orders"]
    assert [o["order_id"] for o in dispatched] == ids[:1]
    assert [o["order_id"] for o in placed] == ids[1:]
    # `after` may name an order that the status filter excludes.
    assert [o["order_id"] for o in engine.list_orders(status="placed", after=ids[0])["orders"]] == ids[1:]
    assert engine.list_orders(status="placed", limit=2, after=ids[0])["has_more"] is True
    assert engine.list_orders(status="placed", limit=3, after=ids[0])["has_more"] is False
    assert engine.list_orders(status="delivered") == {"orders": [], "has_more": False}


def test_ledger_paging_in_delivered_report_order():
    engine = Engine(make_seed({"r1": ((10, 10), 600)}, {"c1": (10, 10), "c2": (12, 10)}),
                    policy="reference")
    # A rides 1000 s, so c1 is busy until 1600 and B (no ride) goes to the idle c2.
    a = place(engine, "r1", xy(10, 60), 5000, 0)[1]["order"]["order_id"]
    status, body = place(engine, "r1", xy(10, 10), 6000, 0)
    b = body["order"]["order_id"]
    assert body["dispatches"] == [{"courier_id": "c2", "order_id": b}]
    assert engine.report("c2", "picked_up", b, 600)[0] == 200
    assert engine.report("c1", "picked_up", a, 600)[0] == 200
    assert engine.report("c2", "delivered", b, 601)[0] == 200
    assert engine.report("c1", "delivered", a, 602)[0] == 200
    entries = engine.ledger()["entries"]
    assert [e["order_id"] for e in entries] == [b, a]
    assert engine.ledger(limit=1) == {"entries": entries[:1], "has_more": True}
    assert engine.ledger(limit=1, after=b) == {"entries": entries[1:], "has_more": False}
    assert engine.ledger(after=a) == {"entries": [], "has_more": False}
    assert engine.ledger(after="o000777") is None


def test_reads_return_copies():
    engine = spec_engine()
    oid = place(engine, "r1", xy(30, 18), 8400, 3605)[1]["order"]["order_id"]
    engine.get_order(oid)["dropoff"]["x"] = 0
    engine.get_courier("c1")["location"]["x"] = 0
    engine.list_orders()["orders"][0]["status"] = "delivered"
    assert engine.get_order(oid)["dropoff"]["x"] == 30
    assert engine.get_courier("c1")["location"]["x"] == 3
    assert engine.get_order(oid)["status"] == "dispatched"
    assert engine.get_order("nope") is None and engine.get_courier("nope") is None
    assert engine.order_owner("nope") is None


# --------------------------------------------------------------------------- state round trip

def test_state_round_trip_mid_day_gives_identical_later_behaviour():
    rng = random.Random(11)
    seed = random_world(rng, 40, 25)
    orders = random_orders(rng, seed, 900, day=8 * 3600)
    end = 8 * 3600 + 7200

    sim_a = Sim(Engine(seed, policy="reference"), orders)
    sim_a.run_until(4 * 3600 + 17)
    state = json.loads(json.dumps(sim_a.engine.to_state()))
    sim_b = Sim(Engine.from_state(state), orders)
    sim_b.next_order, sim_b.next_tick, sim_b.seq = sim_a.next_order, sim_a.next_tick, sim_a.seq
    sim_b.events = copy.deepcopy(sim_a.events)
    assert sim_b.engine.to_state() == sim_a.engine.to_state()
    assert sim_b.engine.summary() == sim_a.engine.summary()

    mark = len(sim_a.log)
    sim_a.run_until(end)
    sim_b.run_until(end)
    assert sim_a.log[mark:] == sim_b.log
    assert len(sim_b.log) > 100
    assert sim_b.engine.to_state() == sim_a.engine.to_state()
    assert sim_b.engine.summary() == sim_a.engine.summary()


def test_from_state_rejects_foreign_documents():
    for doc in ({}, {"version": 1}, {"version": 99}, [], {"version": 1, "seed": 3}):
        with pytest.raises(ValueError):
            Engine.from_state(doc)


DETERMINISM_SCRIPT = r"""
import hashlib, json, random, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import test_engine as t
rng = random.Random(5)
seed = t.random_world(rng, 25, 15)
sim = t.Sim(t.Engine(seed, policy="reference"), t.random_orders(rng, seed, 400, day=4 * 3600))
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
            env=env, capture_output=True, text=True, check=True, timeout=120,
        )
        digests.append(out.stdout.strip())
    assert len(digests[0]) == 64 and len(set(digests)) == 1


# --------------------------------------------------------------------------- performance

@pytest.mark.parametrize("policy", sorted(policy_module.POLICIES))
@pytest.mark.parametrize("label, lo, hi, span, reach", [
    ("whole map, whole day", 0, 399, 86400, 40),
    ("whole map, 4 h rush", 0, 399, 4 * 3600, 40),
    ("100x100 city, 3 h rush", 150, 249, 3 * 3600, 20),
    ("20x20 city, 2 h rush", 190, 209, 2 * 3600, 5),
])
def test_place_order_timing_at_largest_size(label, lo, hi, span, reach, policy):
    """200 couriers, 300 restaurants, 5000 orders, couriers following every dispatch."""
    rng = random.Random(2026)
    seed = random_world(rng, 300, 200, lo, hi)
    engine = Engine(seed, policy=policy)
    label = f"{policy}, {label}"
    sim = Sim(engine, random_orders(rng, seed, 5000, day=span, reach=reach))
    longest = [0]
    original_dispatch = engine.policy.dispatch

    def dispatch(at):
        longest[0] = max(longest[0], max(len(q) for q in engine.policy.queues.values()))
        return original_dispatch(at)

    engine.policy.dispatch = dispatch
    started = time.perf_counter()
    sim.run_until(span + 4 * 3600)
    total = time.perf_counter() - started
    times = sorted(sim.place_times)
    assert len(times) == 5000
    mean = sum(times) / len(times)
    p99 = times[int(0.99 * len(times))]
    worst = times[-1]
    summary = engine.summary()
    print(f"\n[{label}] place_order mean {mean * 1000:.2f} ms, p99 {p99 * 1000:.2f} ms, "
          f"max {worst * 1000:.2f} ms; day {total:.1f} s; accepted {summary['accepted']}; "
          f"delivered {summary['delivered']}; longest queue {longest[0]}")
    check_invariants(engine)
    assert engine.stats()["net_dispatches"] == 0
    assert mean < 0.05
    assert worst < 0.25
