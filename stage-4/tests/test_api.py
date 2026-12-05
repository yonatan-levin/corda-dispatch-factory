"""API tests for the Dispatch stage-4 service.

Two transports run the same tests:
  * in-process (default): app.server.App over a temporary data directory;
    a "restart" abandons the App without any shutdown and builds a new one
    from the same directory (what kill -9 leaves behind);
  * HTTP: set DISPATCH_URL=http://127.0.0.1:<port> to test a running container.
    The restart test also needs DISPATCH_CONTAINER=<container name>; it sends
    SIGKILL with `docker kill` and `docker start`s the same container.

The upgrade tests produce real stage-1, stage-2 and stage-3 exports by running the
frozen services (../stage-1, ../stage-2 and ../stage-3, or DISPATCH_STAGE1_DIR,
DISPATCH_STAGE2_DIR and DISPATCH_STAGE3_DIR) in a subprocess.

The model (Fleet, Sim) follows the spec, not the policy: every response is checked
against the rules (dispatch validity, routes, the rule-4 net, pay and the split, the
past), and stage 4 adds cancellations, couriers going offline, undone reports,
two-restaurant orders and the dispatch history that reading the past uses (L1-L10).

Run: python -m pytest stage-4/tests/test_api.py
"""

import heapq
import http.client
import itertools
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import pytest

STAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if STAGE_DIR not in sys.path:
    sys.path.insert(0, STAGE_DIR)
STAGE1_DIR = os.environ.get("DISPATCH_STAGE1_DIR") or os.path.join(
    os.path.dirname(STAGE_DIR), "stage-1")

URL = os.environ.get("DISPATCH_URL")
CONTAINER = os.environ.get("DISPATCH_CONTAINER")
HEAVY = os.environ.get("DISPATCH_HEAVY") == "1"  # full-size day for the export burst

SEED = {
    "restaurants": [
        {"restaurant_id": "r1", "location": {"x": 10, "y": 12}, "prep_seconds": 600},
        {"restaurant_id": "r2", "location": {"x": 50, "y": 50}, "prep_seconds": 300},
    ],
    "couriers": [
        {"courier_id": "c1", "location": {"x": 3, "y": 40}, "token": "tok-c1"},
        {"courier_id": "c2", "location": {"x": 12, "y": 14}, "token": "tok-c2"},
        {"courier_id": "c3", "location": {"x": 20, "y": 20}, "token": "tok-c3"},
        {"courier_id": "c4", "location": {"x": 5, "y": 5}, "token": "tok-c4"},
        {"courier_id": "c5", "location": {"x": 15, "y": 30}, "token": "tok-c5"},
        {"courier_id": "c6", "location": {"x": 30, "y": 30}, "token": "tok-c6"},
    ],
    "customers": [
        {"customer_id": "u1", "token": "tok-u1"},
        {"customer_id": "u2", "token": "tok-u2"},
        {"customer_id": "u3", "token": "tok-u3"},
    ],
    "ops_token": "tok-ops",
}
OPS = "tok-ops"
U1, U2 = "tok-u1", "tok-u2"
ORDER = {"restaurant_id": "r1", "dropoff": {"x": 30, "y": 18}, "price": 8400, "at": 3605}

# Stage 2: couriers with and without a capacity; courier ids whose string order
# (k1 < k10 < k2 < k3) differs from both the seed order and the numeric order.
SEED2 = {
    "restaurants": [
        {"restaurant_id": "r1", "location": {"x": 10, "y": 12}, "prep_seconds": 600},
        {"restaurant_id": "r2", "location": {"x": 50, "y": 50}, "prep_seconds": 300},
    ],
    "couriers": [
        {"courier_id": "k2", "location": {"x": 12, "y": 14}, "token": "tok-k2", "capacity": 2},
        {"courier_id": "k10", "location": {"x": 60, "y": 60}, "token": "tok-k10", "capacity": 4},
        {"courier_id": "k1", "location": {"x": 3, "y": 40}, "token": "tok-k1"},
        {"courier_id": "k3", "location": {"x": 30, "y": 30}, "token": "tok-k3", "capacity": 3},
    ],
    "customers": [
        {"customer_id": "u1", "token": "tok-u1"},
        {"customer_id": "u2", "token": "tok-u2"},
        {"customer_id": "u3", "token": "tok-u3"},
    ],
    "ops_token": "tok-ops",
}
CTOK = {c["courier_id"]: c["token"] for s in (SEED, SEED2) for c in s["couriers"]}

_keys = itertools.count(1)


def new_key():
    return "k-%d-%d" % (os.getpid(), next(_keys))


# ------------------------------------------------------------ transports ----

class InProc:
    name = "inproc"

    def __init__(self, data_dir):
        from app.server import App
        self.data_dir = data_dir
        self.app = App(data_dir=data_dir)

    def call(self, method, path, body, headers):
        status, _, out = self.app.handle(method, path, headers, body)
        return status, out

    def restart(self):
        from app.server import App
        self.app.store.wait_snapshot()
        self.app = App(data_dir=self.data_dir)  # previous instance abandoned, no shutdown


class Http:
    name = "http"

    def __init__(self, url):
        u = urllib.parse.urlsplit(url)
        self.host, self.port = u.hostname, u.port or 80

    def call(self, method, path, body, headers):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            conn.request(method, path, body=body or None, headers=headers)
            r = conn.getresponse()
            return r.status, r.read()
        finally:
            conn.close()

    def restart(self):
        if not CONTAINER:
            pytest.skip("DISPATCH_CONTAINER not set")
        subprocess.run(["docker", "kill", "--signal", "KILL", CONTAINER],
                       check=True, capture_output=True)
        subprocess.run(["docker", "start", CONTAINER], check=True, capture_output=True)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                if self.call("GET", "/health", b"", {})[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise AssertionError("no healthy /health within 60 s of the restart")


class Svc:
    def __init__(self, transport):
        self.t = transport

    def raw(self, method, path, data=b"", token=None, key=None, headers=None):
        h = dict(headers or {})
        if token is not None:
            h["Authorization"] = "Bearer " + token
        if key is not None:
            h["Idempotency-Key"] = key
        if data:
            h["Content-Type"] = "application/json"
        return self.t.call(method, path, data, h)

    def req(self, method, path, body=None, token=None, key=None, headers=None):
        data = json.dumps(body).encode() if body is not None else b""
        status, out = self.raw(method, path, data, token, key, headers)
        return status, (json.loads(out) if out else None)

    def post(self, path, body, token, key=None):
        return self.req("POST", path, body, token, key if key is not None else new_key())

    def get(self, path, token=OPS):
        return self.req("GET", path, token=token)

    def reset(self, seed=SEED):
        status, out = self.req("POST", "/_test/reset", seed)
        assert status == 204, out
        return status

    def order(self, body=None, token=U1, key=None, **kw):
        b = dict(ORDER if body is None else body)
        b.update(kw)
        return self.post("/orders", b, token, key)

    def tick(self, at, key=None):
        return self.post("/ticks", {"at": at}, OPS, key)

    def report(self, cid, event, oid, at, key=None, token=None):
        body = {"event": event, "at": at} if event == "offline" else \
            {"event": event, "order_id": oid, "at": at}
        return self.post("/couriers/%s/reports" % cid, body,
                         CTOK[cid] if token is None else token, key)

    def cancel(self, oid, at, token=None, key=None):
        """Stage 4: POST /orders/{id}/cancel."""
        return self.post("/orders/%s/cancel" % urllib.parse.quote(oid, safe=""), {"at": at},
                         U1 if token is None else token, key)


@pytest.fixture
def svc(tmp_path):
    t = Http(URL) if URL else InProc(str(tmp_path / "data"))
    s = Svc(t)
    s.reset()
    return s


def err(body):
    return body["error"]["code"]


def place_dispatched(svc, at, token=U1, **kw):
    """Place an order and return (order_id, courier_id). If the policy holds
    the order, a tick at the same time is sent to collect its dispatch."""
    status, body = svc.order(token=token, at=at, **kw)
    assert status == 201, body
    oid = body["order"]["order_id"]
    if body["order"]["courier_id"] is None:
        assert svc.tick(at)[0] == 200
    o = svc.get("/orders/" + oid)[1]
    assert o["courier_id"] is not None, o
    return oid, o["courier_id"]


# ------------------------------------------------------------------ health ----

def test_health(svc):
    status, body = svc.req("GET", "/health")
    assert status == 200


# ------------------------------------------------------------ check order ----

def test_check_order_token_before_everything(svc):
    status, out = svc.raw("POST", "/orders", b"not json")
    assert (status, err(json.loads(out))) == (401, "unauthenticated")
    status, body = svc.req("POST", "/orders", {"bogus": 1}, token="nope", key="")
    assert (status, err(body)) == (401, "unauthenticated")
    status, body = svc.req("POST", "/ticks", {"at": 1}, token="nope")  # no key at all
    assert (status, err(body)) == (401, "unauthenticated")
    status, body = svc.req("POST", "/couriers/c1/reports", {"at": 1}, token=OPS)  # no key
    assert (status, err(body)) == (403, "forbidden")
    status, body = svc.req("GET", "/couriers/nobody", token="nope")
    assert (status, err(body)) == (401, "unauthenticated")
    status, body = svc.req("GET", "/summary", headers={"Authorization": "Basic tok-ops"})
    assert (status, err(body)) == (401, "unauthenticated")


def test_check_order_permission_before_path_and_body(svc):
    # courier may not place orders, even with a bad body
    status, body = svc.req("POST", "/orders", {"bogus": 1}, token=CTOK["c1"])
    assert (status, err(body)) == (403, "forbidden")
    # another courier's id (known or not) is 403: permission before path ids
    for cid in ("c2", "zzz"):
        status, body = svc.req("POST", "/couriers/%s/reports" % cid, {"x": 1},
                               token=CTOK["c1"])
        assert (status, err(body)) == (403, "forbidden")
        status, body = svc.get("/couriers/" + cid, token=CTOK["c1"])
        assert (status, err(body)) == (403, "forbidden")
    # customers and couriers may not use ops calls
    for tok in (U1, CTOK["c1"]):
        for path in ("/orders", "/ledger", "/summary"):
            assert svc.get(path, token=tok)[0] == 403
        assert svc.post("/ticks", {"at": 1}, tok)[0] == 403
    # ops may not place orders or send reports
    assert svc.order(token=OPS)[0] == 403
    assert svc.report("c1", "picked_up", "x", 1, token=OPS)[0] == 403
    # customers may not read couriers
    assert svc.get("/couriers/c1", token=U1)[0] == 403


def test_check_order_path_ids_before_body(svc):
    status, body = svc.get("/couriers/zzz")
    assert (status, err(body)) == (404, "not_found")
    status, body = svc.get("/orders/zzz")
    assert (status, err(body)) == (404, "not_found")
    status, body = svc.get("/orders/zzz", token=U1)
    assert (status, err(body)) == (404, "not_found")


def test_check_order_body_before_repeated_key_and_stale(svc):
    key = new_key()
    status, first = svc.order(key=key, at=3605)
    assert status == 201
    # same key with an invalid body: the body check comes first
    status, body = svc.order(key=key, at=3605, price=5)
    assert (status, err(body)) == (422, "validation_failed")
    # move time forward, then a repeat is recognised before stale_time
    assert svc.tick(5000)[0] == 200
    status, again = svc.order(key=key, at=3605)
    assert status == 201 and again == first
    # a new key at an old time is stale
    status, body = svc.order(at=3605)
    assert (status, err(body)) == (409, "stale_time")


# ---------------------------------------------------------------- 401/403/404

def test_customer_reads_only_own_orders(svc):
    status, body = svc.order(token=U1)
    assert status == 201
    oid = body["order"]["order_id"]
    assert svc.get("/orders/" + oid, token=U1) == (200, svc.get("/orders/" + oid)[1])
    status, body = svc.get("/orders/" + oid, token=U2)
    assert (status, err(body)) == (404, "not_found")
    assert svc.get("/orders/" + oid, token=CTOK["c1"])[0] == 403


def test_courier_reads_own_record(svc):
    status, body = svc.get("/couriers/c1", token=CTOK["c1"])
    assert status == 200
    assert body == {"courier_id": "c1", "status": "idle", "location": {"x": 3, "y": 40},
                    "order_id": None, "delivered_count": 0, "capacity": 1,
                    "order_ids": [], "route": [], "shift": None, "offline": False}
    assert svc.get("/couriers/c1") == (200, body)


def test_unknown_route_is_404(svc):
    assert svc.get("/nothing")[0] == 404
    assert svc.get("/orders/a/b")[0] == 404


# ------------------------------------------------------------------- 422 ----

@pytest.mark.parametrize("mutate", [
    lambda b: b.pop("price"),
    lambda b: b.update(price=999),
    lambda b: b.update(price=100001),
    lambda b: b.update(price=8400.0),
    lambda b: b.update(price=True),
    lambda b: b.update(price="8400"),
    lambda b: b.update(at=-1),
    lambda b: b.update(at=1.5),
    lambda b: b.update(at=None),
    lambda b: b.update(restaurant_id="nope"),
    lambda b: b.update(restaurant_id=1),
    lambda b: b.update(dropoff={"x": 400, "y": 1}),
    lambda b: b.update(dropoff={"x": -1, "y": 1}),
    lambda b: b.update(dropoff={"x": 1}),
    lambda b: b.update(dropoff={"x": 1, "y": 2, "z": 3}),
    lambda b: b.update(dropoff=[1, 2]),
    lambda b: b.update(extra=1),
    lambda b: b.update(customer_id="u1"),
])
def test_order_body_validation(svc, mutate):
    body = json.loads(json.dumps(ORDER))
    mutate(body)
    status, out = svc.post("/orders", body, U1)
    assert (status, err(out)) == (422, "validation_failed")
    assert svc.get("/summary")[1]["accepted"] == 0


@pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b"42", b'"x"', b"null",
                                 b'{"restaurant_id":"r1"', b"\xff\xfe",
                                 b'{"restaurant_id":"r1","dropoff":{"x":30,"y":18},'
                                 b'"price":8400,"at":NaN}',
                                 b'{"restaurant_id":"r1","restaurant_id":"r1",'
                                 b'"dropoff":{"x":30,"y":18},"price":8400,"at":1}'])
def test_malformed_body(svc, raw):
    status, out = svc.raw("POST", "/orders", raw, token=U1, key=new_key())
    assert (status, err(json.loads(out))) == (422, "validation_failed")


@pytest.mark.parametrize("body", [
    {"event": "arrived", "order_id": "o1", "at": 1},
    {"event": "picked_up", "order_id": 5, "at": 1},
    {"event": "picked_up", "order_id": "o1"},
    {"event": "picked_up", "order_id": "o1", "at": 1, "x": 0},
])
def test_report_body_validation(svc, body):
    status, out = svc.post("/couriers/c1/reports", body, CTOK["c1"])
    assert (status, err(out)) == (422, "validation_failed")


@pytest.mark.parametrize("body", [{}, {"at": "1"}, {"at": 1, "x": 1}, {"at": False}])
def test_tick_body_validation(svc, body):
    status, out = svc.post("/ticks", body, OPS)
    assert (status, err(out)) == (422, "validation_failed")


@pytest.mark.parametrize("path,body,token", [
    ("/orders", ORDER, U1),
    ("/ticks", {"at": 1}, OPS),
    ("/couriers/c1/reports", {"event": "picked_up", "order_id": "x", "at": 1}, "tok-c1"),
])
def test_idempotency_key_required(svc, path, body, token):
    for key in (None, "", "k" * 201):
        status, out = svc.req("POST", path, body, token=token, key=key)
        assert (status, err(out)) == (422, "validation_failed"), key
    status, out = svc.req("POST", path, body, token=token, key="k" * 200)
    assert status in (200, 201, 409)
    status, out = svc.req("POST", path, body, token=token, key="k")
    assert status in (200, 201, 409)


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "limit=abc", "limit=", "limit=1.5",
                                   "limit=true", "limit=-1",
                                   "status=bogus", "status=", "after=nope", "after=",
                                   "limit=5&limit=6"])
def test_list_orders_query_validation(svc, query):
    svc.order()
    status, out = svc.get("/orders?" + query)
    assert (status, err(out)) == (422, "validation_failed")


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "limit=x", "after=nope"])
def test_ledger_query_validation(svc, query):
    status, out = svc.get("/ledger?" + query)
    assert (status, err(out)) == (422, "validation_failed")


@pytest.mark.parametrize("mutate", [
    lambda s: s.pop("ops_token"),
    lambda s: s.update(extra=1),
    lambda s: s.update(ops_token=""),
    lambda s: s.update(ops_token="tok-u1"),
    lambda s: s["couriers"].append(dict(s["couriers"][0], token="other")),
    lambda s: s["customers"].append({"customer_id": "u1", "token": "zz"}),
    lambda s: s["restaurants"].append(dict(s["restaurants"][0])),
    lambda s: s["restaurants"][0].update(prep_seconds=1.0),
    lambda s: s["restaurants"][0].update(prep_seconds="600"),
    lambda s: s["restaurants"][0].update(prep_seconds=-1),
    lambda s: s["restaurants"][0].update(prep_seconds=True),
    lambda s: s["couriers"][0]["location"].update(y=True),
    lambda s: s["customers"][0].update(token="tok-c2"),
    lambda s: s["customers"][0].update(customer_id=""),
    lambda s: s["restaurants"][0]["location"].update(x=400),
    lambda s: s["restaurants"][0]["location"].update(z=1),
    lambda s: s["couriers"][0].update(courier_id=""),
    lambda s: s["couriers"][0].update(extra=True),
    lambda s: s.update(couriers={}),
    lambda s: s["couriers"][0].update(capacity=0),
    lambda s: s["couriers"][0].update(capacity=5),
    lambda s: s["couriers"][0].update(capacity="2"),
    lambda s: s["couriers"][0].update(capacity=2.0),
    lambda s: s["couriers"][0].update(capacity=2.5),
    lambda s: s["couriers"][0].update(capacity=True),
    lambda s: s["couriers"][0].update(capacity=None),
    # stage 3: traffic
    lambda s: s.update(traffic=[]),
    lambda s: s.update(traffic=None),
    lambda s: s.update(traffic=True),
    lambda s: s.update(traffic={"from": 0, "seconds_per_block": 20}),
    lambda s: s.update(traffic=[{"from": 1, "seconds_per_block": 20}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 4}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 121}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 20.0}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": True}]),
    lambda s: s.update(traffic=[{"from": False, "seconds_per_block": 20}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": "20"}]),
    lambda s: s.update(traffic=[{"from": 0}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 20, "to": 9}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 20}, {"from": 0, "seconds_per_block": 30}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 20}, {"from": 900, "seconds_per_block": 30},
                                {"from": 600, "seconds_per_block": 30}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 20}, {"from": -5, "seconds_per_block": 30}]),
    lambda s: s.update(traffic=[{"from": 0, "seconds_per_block": 20}, 5]),
    # stage 3: shifts
    lambda s: s["couriers"][0].update(shift=None),
    lambda s: s["couriers"][0].update(shift=True),
    lambda s: s["couriers"][0].update(shift="0-100"),
    lambda s: s["couriers"][0].update(shift={}),
    lambda s: s["couriers"][0].update(shift={"start": 100}),
    lambda s: s["couriers"][0].update(shift={"start": 100, "end": 100}),
    lambda s: s["couriers"][0].update(shift={"start": 200, "end": 100}),
    lambda s: s["couriers"][0].update(shift={"start": -1, "end": 100}),
    lambda s: s["couriers"][0].update(shift={"start": True, "end": 100}),
    lambda s: s["couriers"][0].update(shift={"start": 0, "end": 100.0}),
    lambda s: s["couriers"][0].update(shift={"start": 0, "end": "100"}),
    lambda s: s["couriers"][0].update(shift={"start": 0, "end": 100, "break": 50}),
    lambda s: s["couriers"][0].update(shift=[0, 100]),
])
def test_invalid_reset_changes_nothing(svc, mutate):
    status, body = svc.order()
    assert status == 201
    oid = body["order"]["order_id"]
    seed = json.loads(json.dumps(SEED))
    mutate(seed)
    status, out = svc.req("POST", "/_test/reset", seed)
    assert (status, err(out)) == (422, "validation_failed")
    assert svc.get("/orders/" + oid, token=U1)[0] == 200
    assert svc.get("/summary")[1]["accepted"] == 1


def test_reset_clears_state(svc):
    status, body = svc.order()
    oid = body["order"]["order_id"]
    svc.reset()
    assert svc.get("/orders/" + oid)[0] == 404
    assert svc.get("/summary")[1]["accepted"] == 0
    assert svc.order(at=0)[0] == 201  # highest accepted at is 0 again
    other = {"restaurants": [], "couriers": [], "customers": [], "ops_token": "new-ops"}
    svc.reset(other)
    assert svc.get("/summary")[0] == 401
    assert svc.get("/summary", token="new-ops")[0] == 200


# -------------------------------------------------------------- pagination ----

def test_list_orders_pagination_and_order(svc):
    ids = []
    for at, tok in ((100, U1), (100, U2), (200, U1), (300, U2), (300, U1)):
        status, body = svc.order(token=tok, at=at)
        assert status == 201, body
        ids.append(body["order"]["order_id"])
    expected = sorted(ids, key=lambda i: ({ids[0]: 100, ids[1]: 100, ids[2]: 200,
                                           ids[3]: 300, ids[4]: 300}[i], i))
    status, page = svc.get("/orders")
    assert status == 200 and page["has_more"] is False
    assert [o["order_id"] for o in page["orders"]] == expected
    got, after = [], None
    while True:
        q = "/orders?limit=2" + ("&after=" + urllib.parse.quote(after) if after else "")
        status, page = svc.get(q)
        assert status == 200 and len(page["orders"]) <= 2
        got += [o["order_id"] for o in page["orders"]]
        if not page["has_more"]:
            break
        after = page["orders"][-1]["order_id"]
    assert got == expected
    status, page = svc.get("/orders?limit=5")
    assert page["has_more"] is False and len(page["orders"]) == 5
    status, page = svc.get("/orders?limit=4")
    assert page["has_more"] is True
    status, page = svc.get("/orders?status=delivered")
    assert page == {"orders": [], "has_more": False}
    status, page = svc.get("/orders?status=placed&limit=200")
    assert all(o["status"] == "placed" for o in page["orders"])


def test_list_orders_after_need_not_match_status(svc):
    oid1, _ = place_dispatched(svc, 100)          # dispatched
    st, b = svc.order(at=100, token=U2)
    assert st == 201
    oid2 = b["order"]["order_id"]
    status, page = svc.get("/orders?status=placed&after=" + oid1)
    assert status == 200
    status, page = svc.get("/orders?status=delivered&after=" + oid2)
    assert (status, page) == (200, {"orders": [], "has_more": False})
    want = [o for o in svc.get("/orders")[1]["orders"][1:] if o["status"] == "dispatched"]
    status, page = svc.get("/orders?status=dispatched&after=" + oid1)
    assert page["orders"] == want


# ---------------------------------------------------- delivery and ledger ----

def deliver(svc, oid, cid, at=None):
    o = svc.get("/orders/" + oid)[1]
    t = max(o["ready_at"], at or 0)
    status, body = svc.report(cid, "picked_up", oid, t)
    assert status == 200, body
    status, body = svc.report(cid, "delivered", oid, t + 600)
    assert status == 200, body
    return t + 600


def test_delivery_and_ledger(svc):
    oid, cid = place_dispatched(svc, 3605)
    o = svc.get("/orders/" + oid)[1]
    assert (o["ready_at"], o["promised_by"]) == (4205, 5625)
    end = deliver(svc, oid, cid)
    status, led = svc.get("/ledger")
    assert status == 200
    assert led == {"entries": [{"order_id": oid, "courier_id": cid, "restaurant_id": "r1",
                                "price": 8400, "restaurant": 5880, "courier": 860,
                                "platform": 1660, "second_restaurant_id": None,
                                "second_restaurant": 0}], "has_more": False}
    assert svc.get("/ledger?after=" + oid)[1] == {"entries": [], "has_more": False}
    s = svc.get("/summary")[1]
    assert (s["at"], s["accepted"], s["delivered"]) == (end, 1, 1)
    assert (s["restaurant_total"], s["courier_total"], s["platform_total"]) == (5880, 860, 1660)
    c = svc.get("/couriers/" + cid, token=CTOK[cid])[1]
    assert c["status"] == "idle" and c["delivered_count"] == 1
    assert c["location"] == {"x": 30, "y": 18}


# ------------------------------------------------------------- retries ----

def test_replay_returns_first_response_and_changes_nothing(svc):
    key = new_key()
    st1, b1 = svc.raw("POST", "/orders", json.dumps(ORDER).encode(), token=U1, key=key)
    assert st1 == 201
    # same parsed JSON, different formatting and key order
    alt = json.dumps({"at": 3605, "price": 8400, "dropoff": {"y": 18, "x": 30},
                      "restaurant_id": "r1"}, indent=2).encode()
    st2, b2 = svc.raw("POST", "/orders", alt, token=U1, key=key)
    assert (st2, b2) == (st1, b1)
    assert svc.get("/summary")[1]["accepted"] == 1
    assert len(svc.get("/orders")[1]["orders"]) == 1


def test_replay_of_refusals(svc):
    oid, cid = place_dispatched(svc, 3605)
    other = "c1" if cid != "c1" else "c2"
    key = new_key()
    st, body = svc.report(other, "picked_up", oid, 4300, key=key)
    assert (st, err(body)) == (409, "wrong_order")
    assert svc.report(other, "picked_up", oid, 4300, key=key) == (st, body)
    # not_ready, then the same key still answers not_ready after time passes
    key2 = new_key()
    st, body = svc.report(cid, "picked_up", oid, 4000, key=key2)
    assert (st, err(body)) == (409, "not_ready")
    assert svc.tick(4300)[0] == 200
    assert svc.report(cid, "picked_up", oid, 4000, key=key2) == (st, body)
    # stale_time refusal is stored too
    key3 = new_key()
    st, body = svc.tick(4000, key=key3)
    assert (st, err(body)) == (409, "stale_time")
    assert svc.tick(4000, key=key3) == (st, body)
    assert svc.get("/summary")[1]["at"] == 4300


def test_key_reuse(svc):
    key = new_key()
    assert svc.order(key=key)[0] == 201
    status, body = svc.order(key=key, price=9000)
    assert (status, err(body)) == (409, "idempotency_key_reuse")
    # keys are scoped to the caller: the same key from another customer is new
    status, body = svc.order(key=key, token=U2)
    assert status == 201
    # a refused first response is also bound to its body
    k2 = new_key()
    assert svc.tick(1, key=k2)[1]["error"]["code"] == "stale_time"
    status, body = svc.tick(2, key=k2)
    assert (status, err(body)) == (409, "idempotency_key_reuse")
    assert svc.get("/summary")[1]["accepted"] == 2


def test_stale_time(svc):
    assert svc.tick(1000)[0] == 200
    assert svc.tick(1000)[0] == 200  # equal at is not stale
    status, body = svc.order(at=999)
    assert (status, err(body)) == (409, "stale_time")
    # stage 3 (J5, K3): a report below the highest accepted at is not stale by that alone;
    # an unknown order skips the dispatched_at rule and is wrong_order
    status, body = svc.report("c1", "picked_up", "o-x", 999)
    assert (status, err(body)) == (409, "wrong_order")
    status, body = svc.report("c1", "picked_up", "o-x", 1000)
    assert (status, err(body)) == (409, "wrong_order")
    # refusals do not raise the highest accepted at
    assert svc.report("c1", "picked_up", "o-x", 5000)[0] == 409
    assert svc.tick(1001)[0] == 200


# -------------------------------------------------------------- restart ----

def snapshot_view(svc, oids):
    return {
        "orders": svc.get("/orders?limit=200")[1],
        "ledger": svc.get("/ledger?limit=200")[1],
        "summary": svc.get("/summary")[1],
        "couriers": [svc.get("/couriers/" + c["courier_id"])[1] for c in SEED["couriers"]],
        "each": [svc.get("/orders/" + o)[1] for o in oids],
    }


def test_restart_keeps_state_and_replays(svc):
    oid1, cid1 = place_dispatched(svc, 3605)
    k_order = new_key()
    st, first = svc.order(key=k_order, at=3700, token=U2)
    assert st == 201
    end = deliver(svc, oid1, cid1)
    k_ref = new_key()
    refused = svc.report(cid1, "picked_up", "o-none", end, key=k_ref)
    assert refused[0] == 409
    before = snapshot_view(svc, [oid1, first["order"]["order_id"]])
    svc.t.restart()
    after = snapshot_view(svc, [oid1, first["order"]["order_id"]])
    assert after == before
    assert svc.order(key=k_order, at=3700, token=U2) == (201, first)
    assert svc.report(cid1, "picked_up", "o-none", end, key=k_ref) == refused
    # highest accepted at survived
    assert err(svc.order(at=end - 1)[1]) == "stale_time"
    assert svc.order(at=end)[0] == 201


@pytest.mark.skipif(bool(URL), reason="in-process only: shrinks the snapshot interval")
def test_restart_through_snapshot_and_replay(svc, monkeypatch):
    import app.server as server
    monkeypatch.setattr(server, "SNAPSHOT_EVERY", 3)
    oids = []
    at = 100
    for i in range(8):
        st, body = svc.order(token=(U1, U2)[i % 2], at=at)
        if st == 201:
            oids.append(body["order"]["order_id"])
        assert svc.tick(at + 30)[0] == 200
        at += 60
    for oid in oids[:3]:
        o = svc.get("/orders/" + oid)[1]
        if o["courier_id"]:
            at = deliver(svc, oid, o["courier_id"], at)
    before = snapshot_view(svc, oids)
    svc.t.restart()
    assert svc.t.app.replay_mismatches == 0
    assert snapshot_view(svc, oids) == before


@pytest.mark.skipif(bool(URL), reason="in-process only: writes into the data directory")
def test_restart_drops_torn_journal_tail(svc):
    st, first = svc.order()
    path = svc.t.app.store.epoch_dir + "/journal.log"
    with open(path, "ab") as f:
        f.write(b'{"s":2,"c":"customer:u1","k":"torn","p":"/ord')
    svc.t.restart()
    assert svc.get("/summary")[1]["accepted"] == 1
    st, second = svc.order(at=3700)
    assert st == 201
    svc.t.restart()
    assert svc.get("/summary")[1]["accepted"] == 2


# ------------------------------------------------------- state transfer ----

def test_export_reset_import_restores(svc):
    oid1, cid1 = place_dispatched(svc, 3605)
    k = new_key()
    st, first = svc.order(key=k, at=3700, token=U2)
    end = deliver(svc, oid1, cid1)
    k_ref = new_key()
    refused = svc.tick(end - 10, key=k_ref)
    assert err(refused[1]) == "stale_time"
    oids = [oid1, first["order"]["order_id"]]
    before = snapshot_view(svc, oids)
    status, raw = svc.raw("GET", "/_test/export")
    assert status == 200
    svc.reset()
    assert svc.get("/orders/" + oid1)[0] == 404
    status, out = svc.raw("POST", "/_test/import", raw)
    assert status == 204, out
    assert snapshot_view(svc, oids) == before
    assert svc.order(key=k, at=3700, token=U2) == (201, first)
    assert svc.tick(end - 10, key=k_ref) == refused
    assert err(svc.order(at=end - 1)[1]) == "stale_time"
    # an import survives a restart too
    if svc.t.name == "inproc" or CONTAINER:
        svc.t.restart()
        assert snapshot_view(svc, oids) == before
    # the exported document re-imports after a JSON round trip by a client
    doc = json.loads(raw)
    svc.reset()
    status, out = svc.req("POST", "/_test/import", doc)
    assert status == 204, out
    assert snapshot_view(svc, oids) == before


def test_tampered_import_rejected(svc):
    oid, _ = place_dispatched(svc, 3605)
    status, raw = svc.raw("GET", "/_test/export")
    doc = json.loads(raw)
    before = snapshot_view(svc, [oid])
    svc.reset()
    svc.order(at=10)  # some other state that must survive the failed imports
    other = snapshot_view(svc, [])

    tampered = json.loads(json.dumps(doc))
    tampered["payload"]["seed"]["ops_token"] = "stolen"
    forged_mac = json.loads(json.dumps(doc))
    forged_mac["mac"] = "0" * 64
    wrong_format = json.loads(json.dumps(doc))
    wrong_format["format"] = "something-else"
    for bad in (tampered, forged_mac, wrong_format, {"orders": []}, [], {},
                {"format": doc["format"], "mac": doc["mac"]}):
        status, out = svc.req("POST", "/_test/import", bad)
        assert (status, err(out)) == (422, "validation_failed")
    for raw_bad in (b"", b"garbage", raw[:-5]):
        status, out = svc.raw("POST", "/_test/import", raw_bad)
        assert status == 422
    assert snapshot_view(svc, []) == other
    status, out = svc.raw("POST", "/_test/import", raw)
    assert status == 204
    assert snapshot_view(svc, [oid]) == before


# ---------------------------------------------------------- concurrency ----

def test_fifty_concurrent_requests(svc):
    results = [None] * 50
    barrier = threading.Barrier(50)

    def worker(i):
        barrier.wait()
        tok = (U1, U2, "tok-u3")[i % 3]
        results[i] = svc.order(token=tok, at=1000,
                               dropoff={"x": 10 + i, "y": 20}, key="conc-%d" % i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    accepted = [b for s, b in results if s == 201]
    assert all(s == 201 or (s == 409 and err(b) == "no_capacity") for s, b in results)
    ids = [b["order"]["order_id"] for b in accepted]
    assert len(set(ids)) == len(ids)
    s = svc.get("/summary")[1]
    assert s["accepted"] == len(accepted)
    carried = []
    for c in SEED["couriers"]:
        cr = svc.get("/couriers/" + c["courier_id"])[1]
        if cr["order_id"] is not None:
            carried.append(cr["order_id"])
            o = svc.get("/orders/" + cr["order_id"])[1]
            assert o["courier_id"] == c["courier_id"] and o["status"] == "dispatched"
    assert len(carried) == len(set(carried))
    dispatched = [o for o in svc.get("/orders?limit=200")[1]["orders"]
                  if o["courier_id"] is not None]
    assert len({o["courier_id"] for o in dispatched}) == len(dispatched)

    # 50 concurrent retries of one request: one order, 50 identical answers
    same = [None] * 50
    barrier2 = threading.Barrier(50)

    def retry(i):
        barrier2.wait()
        same[i] = svc.raw("POST", "/orders", json.dumps(dict(ORDER, at=1000)).encode(),
                          token=U1, key="same-key")

    threads = [threading.Thread(target=retry, args=(i,)) for i in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(same)) == 1
    extra = 1 if same[0][0] == 201 else 0
    assert svc.get("/summary")[1]["accepted"] == len(accepted) + extra


# =============================================================================
# Stage 2: capacity and routes, GET /couriers, as_of, the stage-1 upgrade, the
# export cache and the console page. These checks follow the stage-2 spec, not
# the policy: whichever courier the policy chooses, every response must keep
# the rules, and the money and the past must follow from what happened.
# =============================================================================

def dist(a, b):
    return abs(a["x"] - b["x"]) + abs(a["y"] - b["y"])


def expected_split(price, pay, two=False):
    """(restaurant, second_restaurant, courier, platform): §9 with stage 2's pay and stage 4's
    two-restaurant split (L6). One restaurant: second_restaurant 0, the rest unchanged."""
    restaurants = price * 70 // 100
    second = restaurants // 2 if two else 0
    courier = min(600 + pay, price - restaurants)
    return restaurants - second, second, courier, price - restaurants - courier


def value_as_of(o, t):
    """§9 value at time t of an order whose full current view is `o`. A cancelled order is
    worth 0 from its cancellation on, even if it had been counted as lost (L2)."""
    if o.get("cancelled_at") is not None and o["cancelled_at"] <= t:
        return 0
    d = o["delivered_at"]
    if d is not None and d <= t:
        late = d - o["promised_by"]
        if late <= 0:
            return o["price"]
        if late <= 1800:
            return o["price"] * (1800 - late) // 1800
        return -(o["price"] // 2)
    if t > o["promised_by"] + 1800:
        return -(o["price"] // 2)
    return 0


def order_as_of(o, t, hist=None):
    """The order as it stood at time t (Reading the past), or None if placed later. `hist`:
    its dispatch intervals [courier_id, dispatched_at, returned_at or None] (L5); without it
    the current dispatch is the only one."""
    if o["placed_at"] > t:
        return None
    v = dict(o)
    for f in ("picked_up_at", "second_picked_up_at", "delivered_at", "cancelled_at"):
        if v.get(f) is not None and v[f] > t:
            v[f] = None
    if hist is None:
        hist = [[o["courier_id"], o["dispatched_at"], None]] if o["dispatched_at"] is not None else []
    v["courier_id"] = v["dispatched_at"] = None
    for cid, d, r in hist:
        if d <= t and (r is None or t < r):
            v["courier_id"], v["dispatched_at"] = cid, d
    v["eta"] = None     # no estimate in a read of the past (stage 3)
    both = v["picked_up_at"] is not None and (
        v.get("second_restaurant_id") is None or v["second_picked_up_at"] is not None)
    v["status"] = ("cancelled" if v.get("cancelled_at") is not None else
                   "delivered" if v["delivered_at"] is not None else
                   "picked_up" if both else
                   "dispatched" if v["dispatched_at"] is not None else "placed")
    return v


def summary_as_of(orders, ledger_by_id, t):
    placed = [o for o in orders if o["placed_at"] <= t]
    done = [o for o in placed if o["delivered_at"] is not None and o["delivered_at"] <= t]
    return {"at": t, "accepted": len(placed), "delivered": len(done),
            "cancelled": sum(1 for o in placed
                             if o["cancelled_at"] is not None and o["cancelled_at"] <= t),
            "value": sum(value_as_of(o, t) for o in placed),
            "restaurant_total": sum(ledger_by_id[o["order_id"]]["restaurant"]
                                    + ledger_by_id[o["order_id"]]["second_restaurant"] for o in done),
            "courier_total": sum(ledger_by_id[o["order_id"]]["courier"] for o in done),
            "platform_total": sum(ledger_by_id[o["order_id"]]["platform"] for o in done)}


def q(s):
    return urllib.parse.quote(s, safe="")


def all_pages(svc, path, field):
    out, after = [], None
    while True:
        status, page = svc.get(path + "?limit=200" + ("&after=" + q(after) if after else ""))
        assert status == 200, page
        out += page[field]
        if not page["has_more"]:
            return out
        after = page[field][-1]["order_id"]


def full_view(svc):
    return {"summary": svc.get("/summary")[1], "couriers": svc.get("/couriers")[1],
            "orders": all_pages(svc, "/orders", "orders"),
            "ledger": all_pages(svc, "/ledger", "entries")}


def export_doc(svc):
    status, raw = svc.raw("GET", "/_test/export")
    assert status == 200, raw[:200]
    return raw


UNKNOWN = object()  # an eta the model cannot know (a courier adopted on its way)


class Fleet:
    """The spec's model of the couriers and orders. Each 200/201 response is
    applied to it (its dispatches, then its routes) and checked: dispatch room and validity
    (L7: a placed order, a courier eligible on shift and not offline, at most one courier at
    a time), route validity, the next stop of a courier on its way, the rule-4 net (L8), the
    courier record of a report, and the shared travel pay of every delivery. Stage 4 adds
    cancellations, couriers going offline, undone reports, two-restaurant orders and the
    dispatch history the past is read from (L5)."""

    def __init__(self, seed):
        self.restaurant = {r["restaurant_id"]: r["location"] for r in seed["restaurants"]}
        self.prep = {r["restaurant_id"]: r["prep_seconds"] for r in seed["restaurants"]}
        self.traffic = seed.get("traffic") or [{"from": 0, "seconds_per_block": 20}]
        self.cap, self.loc, self.held, self.route, self.count = {}, {}, {}, {}, {}
        self.shift = {}     # courier_id -> {"start", "end"} or None (stage 3)
        self.dep = {}       # courier_id -> (time, location) it set out for its first stop
        self.offline = {}   # courier_id -> True once it went offline (stage 4)
        # courier_id -> its last accepted report: an undo record of a stop report (a dict),
        # "offline" or "undo" (stage 4, L4); absent before its first report.
        self.last = {}
        self.last_report = {}
        for c in seed["couriers"]:
            cid = c["courier_id"]
            self.cap[cid] = c.get("capacity", 1)
            self.loc[cid] = dict(c["location"])
            self.shift[cid] = c.get("shift")
            self.offline[cid] = False
            self.held[cid], self.route[cid], self.count[cid] = [], [], 0
        self.max_at = 0     # the highest accepted at (T)
        self.orders = {}    # order_id -> the order's full view as it should be now
        self.hist = {}      # order_id -> [[courier_id, dispatched_at, returned_at or None]] (L5)
        self.waiting = {}   # placed (undispatched, not cancelled) order_id -> promised_by
        self.pay = {}       # order_id -> shared travel so far (agorot)
        self.split = {}     # order_id -> (restaurant, second_restaurant, courier, platform)
        self.ledger = []    # order_ids in delivery order
        self.max_held = 0
        self.shared_legs = 0
        self.events = {"cancel": 0, "too_late": 0, "offline": 0, "returned": 0, "undo": 0,
                       "two": 0, "second_pickup": 0}

    def adopt(self, svc):
        """Take over the state of a service (after an import)."""
        for c in svc.get("/couriers")[1]["couriers"]:
            cid = c["courier_id"]
            self.cap[cid], self.loc[cid] = c["capacity"], c["location"]
            self.held[cid], self.route[cid] = list(c["order_ids"]), list(c["route"])
            self.count[cid] = c["delivered_count"]
            self.shift[cid] = c["shift"]
            self.offline[cid] = c["offline"]
        self.max_at = svc.get("/summary")[1]["at"]
        for o in all_pages(svc, "/orders", "orders"):
            o = dict(o)
            o.pop("eta")
            oid = o["order_id"]
            self.orders[oid] = o
            self.pay[oid] = 0
            # L9: an imported order's dispatch history is its current dispatch
            self.hist[oid] = ([[o["courier_id"], o["dispatched_at"], None]]
                              if o["dispatched_at"] is not None else [])
            if o["status"] == "placed":
                self.waiting[oid] = o["promised_by"]
        for e in all_pages(svc, "/ledger", "entries"):
            self.ledger.append(e["order_id"])
            self.split[e["order_id"]] = (e["restaurant"], e["second_restaurant"], e["courier"],
                                         e["platform"])
        for cid in self.route:
            self.check_route(cid, self.route[cid])

    def stop_location(self, stop):
        o = self.orders[stop["order_id"]]
        if stop["action"] == "pickup":
            return self.restaurant[o["restaurant_id"]]
        if stop["action"] == "second_pickup":
            return self.restaurant[o["second_restaurant_id"]]
        return o["dropoff"]

    def ready(self, stop):
        """The ready time a courier waits for at a pickup (stage 4: each restaurant its own)."""
        o = self.orders[stop["order_id"]]
        return o["ready_at"] if stop["action"] == "pickup" else o["second_ready_at"]

    def rate(self, t):
        """Seconds per block at time t: the last traffic entry whose from is at most t."""
        r = self.traffic[0]["seconds_per_block"]
        for e in self.traffic:
            if e["from"] <= t:
                r = e["seconds_per_block"]
        return r

    def on_shift(self, cid, t):
        s = self.shift[cid]
        return s is None or s["start"] <= t < s["end"]

    def eligible(self, cid, at, T):
        """L7, L8: on shift at the request's at and at T (K1), and not offline."""
        return not self.offline[cid] and self.on_shift(cid, at) and self.on_shift(cid, T)

    @staticmethod
    def aboard(o):
        """On board from its first pickup, either one, until delivered (stage 4)."""
        return o["picked_up_at"] is not None or o.get("second_picked_up_at") is not None

    @staticmethod
    def both(o):
        return o["picked_up_at"] is not None and (
            o.get("second_restaurant_id") is None or o["second_picked_up_at"] is not None)

    def needed(self, oid):
        """The stops a held order still needs, in the order a dispatch appends them."""
        o = self.orders[oid]
        out = []
        if o["picked_up_at"] is None:
            out.append((oid, "pickup"))
        if o.get("second_restaurant_id") is not None and o["second_picked_up_at"] is None:
            out.append((oid, "second_pickup"))
        out.append((oid, "dropoff"))
        return out

    def etas(self):
        """Stage 3, Delivery estimates: every courier makes the stops of its route in turn
        from where and when it set out, each trip at the rate in force when it leaves, a stop
        no earlier than the highest accepted at, a pickup no earlier than its restaurant's
        ready time (stage 4: each of the two pickups its own)."""
        out = {}
        T = self.max_at
        for cid, r in self.route.items():
            if not r:
                continue
            if cid not in self.dep:     # adopted on its way: its departure is not visible
                for s in r:
                    out[s["order_id"]] = UNKNOWN
                continue
            t, here = self.dep[cid]
            for s in r:
                there = self.stop_location(s)
                t = max(t + self.rate(t) * dist(here, there), T)
                if s["action"] == "dropoff":
                    out[s["order_id"]] = t
                else:
                    t = max(t, self.ready(s))
                here = there
        return out

    def views(self):
        """Every order as the service should show it now (with its eta)."""
        etas = self.etas()
        return {oid: dict(o, eta=etas.get(oid)) for oid, o in self.orders.items()}

    def check_route(self, cid, stops):
        assert type(stops) is list, stops
        got = []
        for s in stops:
            assert type(s) is dict and set(s) == {"order_id", "action"}, s
            assert s["action"] in ("pickup", "second_pickup", "dropoff"), s
            got.append((s["order_id"], s["action"]))
        want = [stop for oid in self.held[cid] for stop in self.needed(oid)]
        assert sorted(got) == sorted(want) and len(set(got)) == len(got), \
            "courier %s: route %r is not the stops of %r" % (cid, stops, self.held[cid])
        for oid in self.held[cid]:
            d = got.index((oid, "dropoff"))
            for a in ("pickup", "second_pickup"):
                if (oid, a) in got:
                    assert got.index((oid, a)) < d, (cid, stops)

    def record(self, cid):
        r = self.route[cid]
        status = "idle" if not r else "to_dropoff" if r[0]["action"] == "dropoff" else "to_pickup"
        return {"courier_id": cid, "status": status,
                "location": self.loc[cid], "order_id": r[0]["order_id"] if r else None,
                "delivered_count": self.count[cid], "capacity": self.cap[cid],
                "order_ids": list(self.held[cid]), "route": list(r), "shift": self.shift[cid],
                "offline": self.offline[cid]}

    def verify(self, svc):
        status, body = svc.get("/couriers")
        assert status == 200, body
        assert body == {"couriers": [self.record(cid) for cid in sorted(self.cap)]}

    def give_back(self, cid, oid, T):
        """Stage 4: a held order with nothing picked up goes back to placed (offline, undo)."""
        o = self.orders[oid]
        assert not self.aboard(o), (cid, oid)
        o.update(status="placed", courier_id=None, dispatched_at=None)
        self.hist[oid][-1][2] = T
        self.held[cid].remove(oid)
        self.route[cid] = [s for s in self.route[cid] if s["order_id"] != oid]
        self.waiting[oid] = o["promised_by"]
        self.events["returned"] += 1

    def apply(self, at, body, reporter=None, first=None):
        """A 200/201 response: its dispatches, then its routes. `at` is the request's at;
        T, the highest accepted at after it, is the dispatch time (stage 3, Late reports).
        `first`: the stop a new route of the reporter must start with (after an undo)."""
        self.max_at = T = max(self.max_at, at)
        # On its way: every courier with a route, except the reporter of this report.
        next_stop = {cid: r[0] for cid, r in self.route.items() if r and cid != reporter}
        if first is not None:
            next_stop[reporter] = first
        was_idle = {cid for cid, r in self.route.items() if not r}
        touched = set() if reporter is None else {reporter}
        named = set()
        for d in body["dispatches"]:
            assert type(d) is dict and set(d) == {"courier_id", "order_id"}, d
            cid, oid = d["courier_id"], d["order_id"]
            assert oid not in named, "order %s named twice in one response" % oid
            named.add(oid)
            o = self.orders[oid]
            # L7: a dispatch names a placed order (never a cancelled one), at most one courier
            assert o["status"] == "placed" and o["courier_id"] is None, \
                "order %s is %s, not placed" % (oid, o["status"])
            assert len(self.held[cid]) < self.cap[cid], "courier %s has no room for %s" % (cid, oid)
            assert not self.offline[cid], "courier %s is offline" % cid
            # K1: on shift at the request's at and at the dispatch time T
            assert self.on_shift(cid, at) and self.on_shift(cid, T), \
                "courier %s is off shift at %d or %d" % (cid, at, T)
            o.update(status="dispatched", courier_id=cid, dispatched_at=T)
            del self.waiting[oid]
            self.hist[oid].append([cid, T, None])
            self.held[cid].append(oid)
            self.route[cid] = self.route[cid] + [{"order_id": oid, "action": a}
                                                 for _, a in self.needed(oid)]
            rec = self.last.get(cid)
            if type(rec) is dict:
                rec["since"].append(oid)    # L4: dispatched in that report's response or since
            self.max_held = max(self.max_held, len(self.held[cid]))
            touched.add(cid)
        seen = set()
        for item in body["routes"]:
            assert type(item) is dict and set(item) == {"courier_id", "stops"}, item
            cid = item["courier_id"]
            assert cid not in seen, "courier %s has two routes in one response" % cid
            seen.add(cid)
            self.check_route(cid, item["stops"])
            if cid in next_stop:
                assert item["stops"] and item["stops"][0] == next_stop[cid], \
                    "courier %s, on its way to %r, got the route %r" % (cid, next_stop[cid], item["stops"])
            self.route[cid] = list(item["stops"])
            touched.add(cid)
        for cid in touched:
            self.check_route(cid, self.route[cid])
            # It sets out now (T) from where it is: an idle courier given a route, or the
            # reporter leaving the stop it reported (or, offline or after an undo, its location).
            if self.route[cid] and (cid in was_idle or cid == reporter):
                self.dep[cid] = (T, dict(self.loc[cid]))
        overdue = [oid for oid, p in self.waiting.items() if p < T]
        if overdue:
            idle = [cid for cid, h in self.held.items() if not h and self.eligible(cid, at, T)]
            assert not idle, "rule 4 at %d: %r idle on shift, %r undispatched past promised_by" % (
                at, idle[:3], overdue[:3])

    def place(self, at, body):
        assert set(body) == {"order", "dispatches", "routes"}, sorted(body)
        shown = body["order"]
        oid = shown["order_id"]
        assert oid not in self.orders
        assert shown["placed_at"] == at and shown["picked_up_at"] is None
        assert shown["cancelled_at"] is None and shown["second_picked_up_at"] is None
        # ready times and promised_by from the spec (stage 3; stage 4, L6)
        sf, r1, r2 = shown["scheduled_for"], shown["restaurant_id"], shown["second_restaurant_id"]
        ready = sf if sf is not None else at + self.prep[r1]
        assert shown["ready_at"] == ready, shown
        if r2 is None:
            assert shown["second_ready_at"] is None, shown
            blocks = dist(self.restaurant[r1], shown["dropoff"])
        else:
            ready2 = sf if sf is not None else at + self.prep[r2]
            assert shown["second_ready_at"] == ready2, shown
            ready = max(ready, ready2)
            blocks = dist(self.restaurant[r1], self.restaurant[r2]) + dist(self.restaurant[r2],
                                                                           shown["dropoff"])
            self.events["two"] += 1
        assert shown["promised_by"] == ready + self.rate(ready) * blocks + 900, shown
        o = dict(shown, status="placed", courier_id=None, dispatched_at=None)
        del o["eta"]
        self.orders[oid] = o
        self.hist[oid] = []
        self.waiting[oid] = shown["promised_by"]
        self.pay[oid] = 0
        self.apply(at, body)
        want = self.views()[oid]
        if want["eta"] is UNKNOWN:
            want["eta"] = shown["eta"]
        assert shown == want, (shown, want)

    def report(self, cid, stop, at, body):
        assert set(body) == {"courier", "dispatches", "routes"}, sorted(body)
        assert self.route[cid] and self.route[cid][0] == stop, (cid, stop, self.route[cid])
        here = self.stop_location(stop)
        blocks = dist(self.loc[cid], here)
        oid = stop["order_id"]
        o = self.orders[oid]
        # What an undo of this report puts back (L4).
        rec = {"stop": dict(stop), "loc": dict(self.loc[cid]), "pay": {}, "index": None,
               "fields": {f: o[f] for f in ("status", "picked_up_at", "second_picked_up_at",
                                            "delivered_at")},
               "since": []}
        aboard = [x for x in self.held[cid] if self.aboard(self.orders[x])]
        for x in aboard:
            add = 10 * blocks // len(aboard)
            self.pay[x] += add
            rec["pay"][x] = add
        if len(aboard) > 1 and blocks:
            self.shared_legs += 1
        self.loc[cid] = dict(here)
        self.route[cid] = self.route[cid][1:]
        if stop["action"] == "pickup":
            o["picked_up_at"] = at
        elif stop["action"] == "second_pickup":
            o["second_picked_up_at"] = at
            self.events["second_pickup"] += 1
        else:
            rec["index"] = self.held[cid].index(oid)
            o.update(status="delivered", delivered_at=at)
            self.held[cid].remove(oid)
            self.count[cid] += 1
            self.ledger.append(oid)
            self.split[oid] = expected_split(o["price"], self.pay[oid],
                                             o.get("second_restaurant_id") is not None)
        if stop["action"] != "dropoff":
            o["status"] = "picked_up" if self.both(o) else "dispatched"
        self.last[cid] = rec
        self.last_report[cid] = at
        self.apply(at, body, reporter=cid)
        assert body["courier"] == self.record(cid)

    def cancel(self, at, oid, body):
        """Stage 4, L1: a placed order is cancelled and leaves its plan."""
        assert set(body) == {"order", "dispatches", "routes"}, sorted(body)
        o = self.orders[oid]
        assert o["status"] == "placed", o
        o.update(status="cancelled", cancelled_at=at)
        del self.waiting[oid]
        self.events["cancel"] += 1
        self.apply(at, body)
        assert body["order"] == self.views()[oid], (body["order"], self.views()[oid])

    def go_offline(self, cid, at, body):
        """Stage 4, L3: every held order with nothing picked up goes back to placed."""
        assert set(body) == {"courier", "dispatches", "routes"}, sorted(body)
        T = max(self.max_at, at)
        self.offline[cid] = True
        for oid in list(self.held[cid]):
            if not self.aboard(self.orders[oid]):
                self.give_back(cid, oid, T)
        self.last[cid] = "offline"
        self.events["offline"] += 1
        self.apply(at, body, reporter=cid)
        assert body["courier"] == self.record(cid)

    def undo(self, cid, oid, at, body):
        """Stage 4, L4: put back what the courier's last stop report changed."""
        assert set(body) == {"courier", "dispatches", "routes"}, sorted(body)
        rec = self.last[cid]
        assert type(rec) is dict and rec["stop"]["order_id"] == oid, rec
        T = max(self.max_at, at)
        for x in rec["since"]:
            if x in self.held[cid]:
                self.give_back(cid, x, T)
        stop = rec["stop"]
        o = self.orders[oid]
        if stop["action"] == "dropoff":
            self.held[cid].insert(rec["index"], oid)
            self.count[cid] -= 1
            self.ledger.remove(oid)
            del self.split[oid]
        o.update(rec["fields"])
        for x, add in rec["pay"].items():
            self.pay[x] -= add
        self.loc[cid] = dict(rec["loc"])
        self.route[cid] = [dict(stop)] + self.route[cid]
        self.last[cid] = "undo"
        self.events["undo"] += 1
        self.apply(at, body, reporter=cid, first=stop)
        assert body["courier"] == self.record(cid)

    def check_orders(self, got):
        """GET /orders (every page) against the model, eta included."""
        want = self.views()
        got = {o["order_id"]: o for o in got}
        for oid, w in want.items():
            if w["eta"] is UNKNOWN and oid in got:
                w["eta"] = got[oid]["eta"]
        assert got == want


EVENT = {"pickup": "picked_up", "second_pickup": "second_picked_up", "dropoff": "delivered"}


class Sim:
    """Customers' orders, ops ticks and the courier apps of the stage-2 spec
    ("What the courier apps do"), played in time order against a service. Stage 4 options:
    `cancels` (rng, share, longest delay): customers cancel a share of their orders that long
    after placing them (a refusal, too_late, once the order was dispatched); `offline`
    {courier_id: time}: the courier's app reports offline at the first moment from that time
    when the courier is idle or has just reported a stop; `undos` (rng, share): right after a
    stop report the app takes it back (at most once per stop), and the courier sets out for
    the stop again."""

    def __init__(self, svc, fleet, tokens, plan=(), ticks=(), verify_every=1, on_response=None,
                 late=None, cancels=None, offline=None, undos=None, customer_tokens=None):
        self.svc, self.fleet, self.tokens = svc, fleet, tokens
        self.heap, self.n = [], itertools.count()
        self.pending = {}   # courier_id -> the stop it is on its way to
        self.verify_every, self.on_response = verify_every, on_response
        self.responses = self.refused = self.late_reports = 0
        self.now = 0
        # Late reports (stage 3): (rng, share of stops, longest delay). Such a stop is
        # reported up to that many seconds after it was made, with the at it was made.
        self.late = late
        self.cancels, self.offline, self.undos = cancels, dict(offline or {}), undos
        self.undone = set()
        for at, token, body in plan:
            self.push(at, 1, ("order", token, body))
        for at in ticks:
            self.push(at, 2, ("tick",))

    def push(self, at, prio, ev):
        heapq.heappush(self.heap, (at, prio, next(self.n), ev))

    def leave(self, cid, at):
        """The courier leaves at `at` for the first stop of its route; the trip takes the
        rate in force when it leaves; at a pickup it waits for that restaurant's ready time."""
        stop = self.fleet.route[cid][0]
        t = at + self.fleet.rate(at) * dist(self.fleet.loc[cid], self.fleet.stop_location(stop))
        if stop["action"] != "dropoff":
            t = max(t, self.fleet.ready(stop))
        self.pending[cid] = stop
        send = t
        if self.late is not None:
            rng, share, longest = self.late
            if rng.random() < share:
                send = t + rng.randint(1, longest)
        self.push(send, 0, ("report", cid, stop, t))

    def go_offline(self, cid):
        at = self.fleet.max_at
        status, body = self.svc.report(cid, "offline", None, at, token=self.tokens[cid])
        assert status == 200, (cid, at, body)
        del self.offline[cid]
        self.fleet.go_offline(cid, at, body)

    def run(self, until=None):
        while self.heap and (until is None or self.heap[0][0] <= until):
            at, _, _, ev = heapq.heappop(self.heap)
            self.now = at
            if ev[0] == "order":
                status, body = self.svc.post("/orders", dict(ev[2], at=at), ev[1])
                if status == 409 and err(body) == "no_capacity":
                    self.refused += 1
                    continue
                assert status == 201, body
                self.fleet.place(at, body)
                if self.cancels is not None:
                    rng, share, longest = self.cancels
                    if rng.random() < share:
                        self.push(at + rng.randint(0, longest), 1,
                                  ("cancel", ev[1], body["order"]["order_id"]))
            elif ev[0] == "cancel":
                token, oid = ev[1], ev[2]
                at = max(at, self.fleet.max_at)
                status, body = self.svc.cancel(oid, at, token=token)
                if self.fleet.orders[oid]["status"] == "placed":
                    assert status == 200, (oid, at, body)
                    self.fleet.cancel(at, oid, body)
                else:
                    assert (status, err(body)) == (409, "too_late"), (oid, at, body)
                    self.fleet.events["too_late"] += 1
                    continue
            elif ev[0] == "tick":
                status, body = self.svc.post("/ticks", {"at": at}, OPS)
                assert status == 200, body
                assert set(body) == {"dispatches", "routes"}, sorted(body)
                self.fleet.apply(at, body)
                for cid in sorted(self.offline):
                    if self.offline[cid] <= at and not self.fleet.route[cid]:
                        self.go_offline(cid)
            else:
                cid, stop, made = ev[1], ev[2], ev[3]
                if made < self.fleet.max_at:
                    self.late_reports += 1
                status, body = self.svc.post("/couriers/%s/reports" % cid,
                                             {"event": EVENT[stop["action"]],
                                              "order_id": stop["order_id"], "at": made},
                                             self.tokens[cid])
                assert status == 200, (cid, stop, made, body)
                del self.pending[cid]
                self.fleet.report(cid, stop, made, body)
                done = (cid, stop["order_id"], stop["action"])
                if self.undos is not None and done not in self.undone and self.undos[0].random() < self.undos[1]:
                    # The app takes the report back; the courier sets out for the stop again.
                    self.undone.add(done)
                    at = self.fleet.max_at
                    status, body = self.svc.report(cid, "undo", stop["order_id"], at,
                                                   token=self.tokens[cid])
                    assert status == 200, (cid, stop, at, body)
                    self.fleet.undo(cid, stop["order_id"], at, body)
                elif cid in self.offline and self.offline[cid] <= self.fleet.max_at:
                    self.go_offline(cid)    # right after a stop, before it leaves
            for cid, r in self.fleet.route.items():
                if r and cid not in self.pending:
                    self.leave(cid, self.fleet.max_at)
            self.responses += 1
            if self.verify_every and self.responses % self.verify_every == 0:
                self.fleet.verify(self.svc)
            if self.on_response is not None:
                self.on_response(at)


def make_day(seed_no, restaurants, couriers, customers, orders, span, area=100, caps=(1, 4),
             stage3=False, stage4=False):
    """A synthetic day: (seed, plan of (at, customer token, order body), courier tokens).
    stage3: traffic over the day, shifts for half the couriers, a fifth of the orders
    scheduled. stage4: stage3, and a sixth of the orders from two restaurants."""
    if stage4:
        seed, plan, tokens = make_day(seed_no, restaurants, couriers, customers, orders, span,
                                      area, caps, stage3=True)
        rng = random.Random(seed_no + 2)
        ids = [r["restaurant_id"] for r in seed["restaurants"]]
        for at, _, body in plan:
            if rng.random() < 1 / 6:
                body["second_restaurant_id"] = rng.choice([r for r in ids if r != body["restaurant_id"]])
        return seed, plan, tokens
    if stage3:
        seed, plan, tokens = make_day(seed_no, restaurants, couriers, customers, orders, span,
                                      area, caps)
        rng = random.Random(seed_no + 1)
        seed["traffic"] = [{"from": 0, "seconds_per_block": 20},
                           {"from": span // 4, "seconds_per_block": 34},
                           {"from": span // 2, "seconds_per_block": 12},
                           {"from": 3 * span // 4, "seconds_per_block": 25}]
        for c in seed["couriers"][::2]:
            start = rng.randrange(0, span // 2)
            c["shift"] = {"start": start, "end": start + rng.randrange(span // 3, span)}
        prep = {r["restaurant_id"]: r["prep_seconds"] for r in seed["restaurants"]}
        for at, _, body in plan:
            if rng.random() < 0.2:
                body["scheduled_for"] = at + prep[body["restaurant_id"]] + rng.randrange(0, 3601)
        return seed, plan, tokens
    rng = random.Random(seed_no)

    def loc():
        return {"x": rng.randrange(area), "y": rng.randrange(area)}

    rs = [{"restaurant_id": "r%03d" % i, "location": loc(),
           "prep_seconds": rng.randrange(300, 1201, 60)} for i in range(restaurants)]
    cs = []
    for i in range(couriers):
        c = {"courier_id": "c%03d" % i, "location": loc(), "token": "tok-c%03d" % i}
        cap = rng.randint(*caps)
        if cap > 1 or rng.random() < 0.5:   # some capacity-1 couriers leave it out
            c["capacity"] = cap
        cs.append(c)
    us = [{"customer_id": "u%03d" % i, "token": "tok-u%03d" % i} for i in range(customers)]
    plan = []
    for _ in range(orders):
        r = rng.choice(rs)
        drop = {k: min(399, max(0, r["location"][k] + rng.randint(-25, 25))) for k in ("x", "y")}
        plan.append((rng.randrange(span), rng.choice(us)["token"],
                     {"restaurant_id": r["restaurant_id"], "dropoff": drop,
                      "price": rng.randrange(2000, 20001)}))
    plan.sort(key=lambda p: p[0])
    seed = {"restaurants": rs, "couriers": cs, "customers": us, "ops_token": OPS}
    return seed, plan, {c["courier_id"]: c["token"] for c in cs}


def stage4_events(seed, seed_no, span, cancel=0.12, offline=0.25, undo=0.08):
    """Sim options for a stage-4 day: cancellations, couriers going offline, undone reports."""
    rng = random.Random(seed_no + 3)
    off = {c["courier_id"]: rng.randrange(span // 4, span)
           for c in seed["couriers"] if rng.random() < offline}
    return {"cancels": (random.Random(seed_no + 4), cancel, 1800), "offline": off,
            "undos": (random.Random(seed_no + 5), undo)}


def check_day(svc, fleet, samples=20):
    """Orders, ledger, summary and reading the past, against the model."""
    orders = all_pages(svc, "/orders", "orders")
    fleet.check_orders(orders)
    for o in orders[::max(1, len(orders) // samples)]:   # a single order reads the same
        assert svc.get("/orders/" + q(o["order_id"])) == (200, o)
    ledger = all_pages(svc, "/ledger", "entries")
    assert [e["order_id"] for e in ledger] == fleet.ledger
    by_id = {}
    for e in ledger:
        o = fleet.orders[e["order_id"]]
        r, r2, c, p = fleet.split[o["order_id"]]
        assert e == {"order_id": o["order_id"], "courier_id": o["courier_id"],
                     "restaurant_id": o["restaurant_id"], "price": o["price"],
                     "restaurant": r, "courier": c, "platform": p,
                     "second_restaurant_id": o.get("second_restaurant_id"),
                     "second_restaurant": r2}
        by_id[o["order_id"]] = e
    status, summary = svc.get("/summary")
    t_max = summary["at"]
    assert summary == summary_as_of(orders, by_id, t_max)
    picks = orders[::max(1, len(orders) // samples)]
    # every order that was given back or cancelled, too: the past must show them as they were
    picks += [o for o in orders if o["cancelled_at"] is not None
              or len(fleet.hist.get(o["order_id"], ())) > 1][:samples]
    times = {0, t_max}
    for o in picks:
        for f in ("placed_at", "dispatched_at", "picked_up_at", "second_picked_up_at",
                  "delivered_at", "cancelled_at"):
            if o.get(f) is not None:
                times.update((o[f] - 1, o[f], o[f] + 1))
        for _, d, r in fleet.hist.get(o["order_id"], ()):
            times.update((d - 1, d, d + 1))
            if r is not None:
                times.update((r - 1, r, r + 1))
        times.update((o["promised_by"] + 1800, o["promised_by"] + 1801))
    times = sorted(t for t in times if 0 <= t <= t_max)
    for t in times[::max(1, len(times) // 60)] + [t_max]:
        assert svc.get("/summary?as_of=%d" % t) == (200, summary_as_of(orders, by_id, t)), t
    for i, o in enumerate(picks):
        token = "tok-" + o["customer_id"] if i % 2 else OPS
        end = o["delivered_at"] if o["delivered_at"] is not None else t_max
        if o["cancelled_at"] is not None:
            end = o["cancelled_at"]
        for t in (x for x in times if o["placed_at"] - 1 <= x <= end + 1):
            want = order_as_of(o, t, fleet.hist.get(o["order_id"]))
            status, body = svc.get("/orders/%s?as_of=%d" % (q(o["order_id"]), t), token=token)
            if want is None:
                assert (status, err(body)) == (404, "not_found"), (o["order_id"], t)
            else:
                assert (status, body) == (200, want), (o["order_id"], t)
    return summary


# ------------------------------------------------------------ GET /couriers ----

def test_couriers_list_is_ops_only_in_courier_id_order(svc):
    svc.reset(SEED2)
    status, body = svc.get("/couriers")
    assert status == 200 and set(body) == {"couriers"}
    assert [c["courier_id"] for c in body["couriers"]] == ["k1", "k10", "k2", "k3"]
    seeded = {c["courier_id"]: c for c in SEED2["couriers"]}
    for c in body["couriers"]:
        s = seeded[c["courier_id"]]
        assert c == {"courier_id": s["courier_id"], "status": "idle", "location": s["location"],
                     "order_id": None, "delivered_count": 0, "capacity": s.get("capacity", 1),
                     "order_ids": [], "route": [], "shift": s.get("shift"), "offline": False}
        assert svc.get("/couriers/" + s["courier_id"]) == (200, c)
        assert svc.get("/couriers/" + s["courier_id"], token=s["token"]) == (200, c)
    for tok in (U1, CTOK["k1"]):
        status, out = svc.get("/couriers", token=tok)
        assert (status, err(out)) == (403, "forbidden")
    for tok in ("nope", None):
        status, out = svc.get("/couriers", token=tok)
        assert (status, err(out)) == (401, "unauthenticated")
    status, out = svc.post("/couriers", {"at": 1}, OPS)
    assert (status, err(out)) == (405, "method_not_allowed")
    svc.reset({"restaurants": [], "couriers": [], "customers": [], "ops_token": OPS})
    assert svc.get("/couriers") == (200, {"couriers": []})


def test_responses_carry_routes(svc):
    svc.reset(SEED2)
    fleet = Fleet(SEED2)
    status, body = svc.order(at=100)
    assert status == 201, body
    fleet.place(100, body)
    status, body = svc.tick(160)
    assert status == 200, body
    fleet.apply(160, body)
    fleet.verify(svc)
    status, body = svc.tick(100)
    assert (status, set(body)) == (409, {"error"})


# ------------------------------------------------- capacity, routes, reports ----

SEED_SHARE = {
    "restaurants": [{"restaurant_id": "r1", "location": {"x": 10, "y": 12}, "prep_seconds": 600}],
    "couriers": [{"courier_id": "k3", "location": {"x": 10, "y": 12}, "token": "tok-k3",
                  "capacity": 3}],
    "customers": [{"customer_id": "u1", "token": "tok-u1"}, {"customer_id": "u2", "token": "tok-u2"},
                  {"customer_id": "u3", "token": "tok-u3"}],
    "ops_token": "tok-ops",
}


def test_one_courier_carries_several_orders_and_shares_its_travel(svc):
    svc.reset(SEED_SHARE)
    fleet = Fleet(SEED_SHARE)
    oids = []
    for tok, drop in ((U1, {"x": 13, "y": 12}), (U2, {"x": 14, "y": 19}), ("tok-u3", {"x": 5, "y": 4})):
        status, body = svc.order(at=0, token=tok, dropoff=drop)
        assert status == 201, body
        fleet.place(0, body)          # checks the next stop of the courier on its way
        oids.append(body["order"]["order_id"])
    fleet.verify(svc)
    rec = fleet.record("k3")
    assert sorted(rec["order_ids"]) == sorted(oids), rec   # scenario: all three held at once
    assert len(rec["route"]) == 6
    first = rec["route"][0]
    assert first["action"] == "pickup"
    # Refusals on routes, in order: wrong_order, wrong_state, not_ready. None changes anything.
    for oid, ev in (("zzz", "delivered"), ("zzz", "picked_up")):
        assert err(svc.report("k3", ev, oid, 0)[1]) == "wrong_order"
    for s in rec["route"][1:]:     # held, but not the first stop: wrong_state, even before ready_at
        ev = "picked_up" if s["action"] == "pickup" else "delivered"
        status, body = svc.report("k3", ev, s["order_id"], 0)
        assert (status, err(body)) == (409, "wrong_state"), s
    status, body = svc.report("k3", "delivered", first["order_id"], 0)
    assert (status, err(body)) == (409, "wrong_state")
    status, body = svc.report("k3", "picked_up", first["order_id"], 599)
    assert (status, err(body)) == (409, "not_ready")
    fleet.verify(svc)
    sim = Sim(svc, fleet, {"k3": "tok-k3"})
    sim.leave("k3", 0)
    sim.run()
    fleet.verify(svc)
    assert fleet.record("k3")["status"] == "idle" and fleet.count["k3"] == 3
    assert fleet.shared_legs >= 1   # scenario: some leg was travelled with orders sharing it
    check_day(svc, fleet)


def test_a_courier_cannot_report_another_couriers_order(svc):
    svc.reset(SEED2)
    fleet = Fleet(SEED2)
    status, body = svc.order(at=100)
    assert status == 201, body
    fleet.place(100, body)
    oid = body["order"]["order_id"]
    status, body = svc.tick(100)
    fleet.apply(100, body)
    holder = fleet.orders[oid]["courier_id"]
    assert holder is not None
    for cid in ("k1", "k10", "k2", "k3"):
        if cid != holder:
            status, out = svc.report(cid, "picked_up", oid, 2000)
            assert (status, err(out)) == (409, "wrong_order")
    fleet.verify(svc)


# ----------------------------------------------------------------- as_of ----

SEED_ONE = {
    "restaurants": [{"restaurant_id": "r1", "location": {"x": 10, "y": 12}, "prep_seconds": 600}],
    "couriers": [{"courier_id": "c1", "location": {"x": 3, "y": 40}, "token": "tok-c1"}],
    "customers": [{"customer_id": "u1", "token": "tok-u1"}, {"customer_id": "u2", "token": "tok-u2"}],
    "ops_token": "tok-ops",
}


def test_as_of_boundaries(svc):
    svc.reset(SEED_ONE)
    a, cid = place_dispatched(svc, 100)          # ready 700, promised_by 2120
    assert cid == "c1"
    # c1 leaves (3,40) at 100: 35 blocks to r1, at 800; 26 blocks to the drop-off, at 1320
    assert svc.report("c1", "picked_up", a, 800)[0] == 200
    assert svc.report("c1", "delivered", a, 1320)[0] == 200
    assert svc.tick(1400)[0] == 200
    status, body = svc.order(at=1400, token=U2, price=5001)   # ready 2000, promised_by 3420
    assert status == 201, body
    b = body["order"]["order_id"]
    if body["order"]["courier_id"] is None:
        assert svc.tick(1400)[0] == 200
    assert svc.tick(5220)[0] == 200
    assert svc.tick(5221)[0] == 200

    def order(oid, t, token=OPS):
        return svc.get("/orders/%s?as_of=%d" % (oid, t), token=token)

    for tok in (OPS, U1):
        status, out = order(a, 99, tok)
        assert (status, err(out)) == (404, "not_found")
    for t, status_, disp, pick, deliv in ((100, "dispatched", 100, None, None),
                                         (799, "dispatched", 100, None, None),
                                         (800, "picked_up", 100, 800, None),
                                         (1319, "picked_up", 100, 800, None),
                                         (1320, "delivered", 100, 800, 1320),
                                         (5221, "delivered", 100, 800, 1320)):
        for tok in (OPS, U1):
            status, o = order(a, t, tok)
            assert status == 200, o
            assert (o["status"], o["courier_id"], o["dispatched_at"], o["picked_up_at"],
                    o["delivered_at"], o["placed_at"]) == (status_, "c1", disp, pick, deliv, 100), t
    assert order(b, 1399)[0] == 404
    assert order(b, 1399, U2)[0] == 404
    status, o = order(b, 1400, U2)
    assert (status, o["status"], o["courier_id"]) == (200, "dispatched", "c1")

    def summary(t):
        status, s = svc.get("/summary?as_of=%d" % t)
        assert status == 200, s
        return s

    zero = {"restaurant_total": 0, "courier_total": 0, "platform_total": 0, "cancelled": 0}
    assert summary(0) == dict(zero, at=0, accepted=0, delivered=0, value=0)
    assert summary(99) == dict(zero, at=99, accepted=0, delivered=0, value=0)
    assert summary(100) == dict(zero, at=100, accepted=1, delivered=0, value=0)
    assert summary(1319) == dict(zero, at=1319, accepted=1, delivered=0, value=0)
    paid = {"restaurant_total": 5880, "courier_total": 860, "platform_total": 1660, "cancelled": 0}
    assert summary(1320) == dict(paid, at=1320, accepted=1, delivered=1, value=8400)
    assert summary(1400) == dict(paid, at=1400, accepted=2, delivered=1, value=8400)
    # b is undelivered: no penalty at promised_by + 1800, the penalty one second later
    assert summary(5220) == dict(paid, at=5220, accepted=2, delivered=1, value=8400)
    assert summary(5221) == dict(paid, at=5221, accepted=2, delivered=1, value=8400 - 2500)
    assert svc.get("/summary")[1] == summary(5221)
    status, out = svc.get("/summary?as_of=5222")
    assert (status, err(out)) == (422, "validation_failed")


def test_as_of_check_order(svc):
    oid, cid = place_dispatched(svc, 100)
    max_at = svc.get("/summary")[1]["at"]
    assert max_at == 100
    for raw in ("", "-1", "abc", "1.5", "1e2", "+5", " 5", "5 ", "5_0", "0x10", "101",
                "99999999999999999999", "١٠", "５"):
        a = "as_of=" + q(raw)
        for tok in (OPS, U1):
            status, out = svc.get("/orders/%s?%s" % (oid, a), token=tok)
            assert (status, err(out)) == (422, "validation_failed"), (raw, tok)
        status, out = svc.get("/summary?" + a)
        assert (status, err(out)) == (422, "validation_failed"), raw
    status, out = svc.get("/summary?as_of=1&as_of=1")
    assert (status, err(out)) == (422, "validation_failed")
    # the token, then permission, then the path id, then as_of
    assert err(svc.get("/orders/%s?as_of=x" % oid, token="nope")[1]) == "unauthenticated"
    assert err(svc.get("/summary?as_of=x", token="nope")[1]) == "unauthenticated"
    assert err(svc.get("/orders/%s?as_of=x" % oid, token=CTOK["c1"])[1]) == "forbidden"
    for tok in (U1, CTOK["c1"]):
        assert err(svc.get("/summary?as_of=x", token=tok)[1]) == "forbidden"
    for tok in (OPS, U1):
        assert err(svc.get("/orders/zzz?as_of=x", token=tok)[1]) == "not_found"
    assert err(svc.get("/orders/%s?as_of=x" % oid, token=U2)[1]) == "not_found"
    # valid: 0 and the highest accepted at
    assert err(svc.get("/orders/%s?as_of=0" % oid)[1]) == "not_found"   # placed later
    status, past = svc.get("/orders/%s?as_of=100" % oid)
    status_now, now = svc.get("/orders/" + oid)
    assert (status, past) == (status_now, dict(now, eta=None))     # eta is null in as_of
    assert svc.get("/summary?as_of=100") == svc.get("/summary")


# ---------------------------------------------------------------- stage 3 ----

SEED_T = {
    "restaurants": [{"restaurant_id": "r1", "location": {"x": 0, "y": 0}, "prep_seconds": 600}],
    "couriers": [{"courier_id": "c1", "location": {"x": 10, "y": 0}, "token": "tok-c1"}],
    "customers": [{"customer_id": "u1", "token": "tok-u1"}, {"customer_id": "u2", "token": "tok-u2"}],
    "ops_token": "tok-ops",
    "traffic": [{"from": 0, "seconds_per_block": 20}, {"from": 1000, "seconds_per_block": 40}],
}
BODY_T = {"restaurant_id": "r1", "dropoff": {"x": 0, "y": 30}, "price": 9000}


def test_traffic_eta_and_late_reports(svc):
    svc.reset(SEED_T)
    status, body = svc.post("/orders", dict(BODY_T, at=100), U1)
    assert status == 201, body
    o = body["order"]
    oid = o["order_id"]
    # ready 700; promise at the rate in force at ready_at: 700 + 20 * 30 + 900
    assert (o["ready_at"], o["promised_by"], o["scheduled_for"]) == (700, 2200, None)
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": oid}]
    # c1 leaves (10,0) at 100: r1 at 300, waits for 700, leaves at the rate of 700 (20)
    assert (o["status"], o["eta"]) == ("dispatched", 1300)
    assert svc.get("/orders/" + oid)[1]["eta"] == 1300
    assert svc.tick(1200)[0] == 200
    # the pickup is not reported: made no earlier than 1200, then 30 blocks at 40 s
    assert svc.get("/orders/" + oid)[1]["eta"] == 2400
    for t in (100, 700, 1200):
        assert svc.get("/orders/%s?as_of=%d" % (oid, t))[1]["eta"] is None
    # late pickup report (at 700 < 1200): takes effect at 700, c1 leaves r1 at 1200
    status, body = svc.report("c1", "picked_up", oid, 700)
    assert status == 200, body
    assert body["courier"]["location"] == {"x": 0, "y": 0}
    assert body["courier"]["route"] == [{"order_id": oid, "action": "dropoff"}]
    got = svc.get("/orders/" + oid)[1]
    assert (got["status"], got["picked_up_at"], got["eta"]) == ("picked_up", 700, 2400)
    assert svc.get("/summary")[1]["at"] == 1200                # max_at unchanged
    assert err(svc.report("c1", "delivered", oid, 699)[1]) == "stale_time"   # before its last report
    assert svc.tick(2000)[0] == 200
    assert svc.get("/orders/" + oid)[1]["eta"] == max(1200 + 40 * 30, 2000)
    # late delivery report at 1500: value from delivered_at (on time), eta gone
    status, body = svc.report("c1", "delivered", oid, 1500)
    assert status == 200, body
    got = svc.get("/orders/" + oid)[1]
    assert (got["status"], got["delivered_at"], got["eta"]) == ("delivered", 1500, None)
    summary = svc.get("/summary")[1]
    assert (summary["at"], summary["delivered"], summary["value"]) == (2000, 1, 9000)
    assert svc.get("/summary?as_of=1499")[1]["delivered"] == 0
    assert svc.get("/summary?as_of=1500")[1]["value"] == 9000
    assert [e["order_id"] for e in svc.get("/ledger")[1]["entries"]] == [oid]


def test_late_report_refusals(svc):
    far = {"courier_id": "c9", "location": {"x": 399, "y": 399}, "token": "tok-c9"}
    svc.reset(dict(SEED_T, couriers=SEED_T["couriers"] + [far]))
    oid = svc.post("/orders", dict(BODY_T, at=100), U1)[1]["order"]["order_id"]
    assert svc.get("/orders/" + oid)[1]["courier_id"] == "c1"
    assert svc.tick(900)[0] == 200
    # K3: picked_up earlier than the order's dispatched_at (100) is stale_time, also from a
    # courier that does not hold it; an unknown order skips that rule (wrong_order)
    assert err(svc.report("c1", "picked_up", oid, 99)[1]) == "stale_time"
    assert err(svc.report("c9", "picked_up", oid, 99, token="tok-c9")[1]) == "stale_time"
    assert err(svc.report("c9", "picked_up", oid, 800, token="tok-c9")[1]) == "wrong_order"
    assert err(svc.report("c9", "picked_up", "nope", 0, token="tok-c9")[1]) == "wrong_order"
    # a late picked_up before ready_at (700) is not_ready
    assert err(svc.report("c1", "picked_up", oid, 650)[1]) == "not_ready"
    assert svc.report("c1", "picked_up", oid, 700)[0] == 200
    # G4: ticks and orders below the highest accepted at stay stale_time
    assert err(svc.tick(899)[1]) == "stale_time"
    assert err(svc.post("/orders", dict(BODY_T, at=899), U1)[1]) == "stale_time"


@pytest.mark.parametrize("value", [True, False, None, 700.0, "700", [700], {"at": 700}, 699, 0])
def test_scheduled_for_validation(svc, value):
    svc.reset(SEED_T)
    status, out = svc.post("/orders", dict(BODY_T, at=100, scheduled_for=value), U1)
    assert (status, err(out)) == (422, "validation_failed")
    assert svc.get("/summary")[1]["accepted"] == 0


def test_scheduled_orders(svc):
    svc.reset(SEED_T)
    # exactly at + prep_seconds is allowed: ready_at = scheduled_for
    status, body = svc.post("/orders", dict(BODY_T, at=100, scheduled_for=700), U1)
    assert status == 201, body
    assert (body["order"]["scheduled_for"], body["order"]["ready_at"]) == (700, 700)
    svc.reset(SEED_T)
    status, body = svc.post("/orders", dict(BODY_T, at=200, scheduled_for=5000), U1)
    assert status == 201, body
    o = body["order"]
    # promised from ready_at at the rate in force then (40): 5000 + 40 * 30 + 900
    assert (o["ready_at"], o["promised_by"], o["scheduled_for"]) == (5000, 7100, 5000)
    # not dispatched earlier than 1800 s before ready_at
    assert body["dispatches"] == [] and (o["status"], o["eta"]) == ("placed", None)
    assert svc.tick(3199)[1]["dispatches"] == []
    body = svc.tick(3200)[1]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": o["order_id"]}]
    # leaves at 3200 at 40 s per block: r1 at 3600, waits for 5000, dropoff 5000 + 1200
    assert svc.get("/orders/" + o["order_id"])[1]["eta"] == 6200
    # check order: the body (scheduled_for) before the repeated key and before stale_time
    key = new_key()     # its first response is stored, whatever it is (c1 may have no room)
    assert svc.post("/orders", dict(BODY_T, at=3300, scheduled_for=4000), U1, key=key)[0] in (201, 409)
    status, out = svc.post("/orders", dict(BODY_T, at=3300, scheduled_for=3899), U1, key=key)
    assert (status, err(out)) == (422, "validation_failed")
    status, out = svc.post("/orders", dict(BODY_T, at=100, scheduled_for=699), U1)
    assert (status, err(out)) == (422, "validation_failed")
    status, out = svc.post("/orders", dict(BODY_T, at=100, scheduled_for=700), U1)
    assert (status, err(out)) == (409, "stale_time")


SEED_S = {
    "restaurants": [{"restaurant_id": "r1", "location": {"x": 0, "y": 0}, "prep_seconds": 600}],
    "couriers": [{"courier_id": "c1", "location": {"x": 10, "y": 0}, "token": "tok-c1",
                  "shift": {"start": 3000, "end": 6000}},
                 {"courier_id": "c2", "location": {"x": 300, "y": 300}, "token": "tok-c2",
                  "capacity": 2}],
    "customers": [{"customer_id": "u1", "token": "tok-u1"}],
    "ops_token": "tok-ops",
}


def test_shifts(svc):
    svc.reset(SEED_S)
    status, body = svc.get("/couriers")
    assert [(c["courier_id"], c["shift"]) for c in body["couriers"]] == [
        ("c1", {"start": 3000, "end": 6000}), ("c2", None)]
    assert svc.get("/couriers/c1")[1]["shift"] == {"start": 3000, "end": 6000}
    assert svc.get("/couriers/c2", token=CTOK["c2"])[1]["shift"] is None
    # c1 is off shift at 2500: not dispatched; on shift at 3000
    status, body = svc.post("/orders", dict(BODY_T, at=2500), U1)
    assert status == 201, body
    o = body["order"]
    assert all(d["courier_id"] != "c1" for d in body["dispatches"])
    if not body["dispatches"]:
        assert (o["status"], o["eta"]) == ("placed", None)
        body = svc.tick(3000)[1]
        assert body["dispatches"] == [{"courier_id": "c1", "order_id": o["order_id"]}]
        # leaves (10,0) at 3000: r1 at 3200 (ready 3100), dropoff 3200 + 600
        assert svc.get("/orders/" + o["order_id"])[1]["eta"] == 3800
    status, body = svc.report("c1", "picked_up", o["order_id"], 3200)
    assert status == 200 and body["courier"]["shift"] == {"start": 3000, "end": 6000}


# ------------------------------------------------------------- whole days ----

def test_stage3_day_keeps_every_rule(svc):
    seed, plan, tokens = make_day(29, restaurants=8, couriers=8, customers=5, orders=140,
                                  span=3 * 3600, area=60, stage3=True)
    svc.reset(seed)
    fleet = Fleet(seed)
    sim = Sim(svc, fleet, tokens, plan, ticks=range(60, 5 * 3600, 60),
              late=(random.Random(3), 0.25, 900))
    sim.run()
    assert sim.late_reports > 0     # scenario: late reports were made
    assert any(o["scheduled_for"] is not None for o in fleet.orders.values())
    check_day(svc, fleet)


def test_stage2_day_keeps_every_rule(svc):
    seed, plan, tokens = make_day(7, restaurants=8, couriers=6, customers=5, orders=120,
                                  span=3 * 3600, area=60)
    svc.reset(seed)
    fleet = Fleet(seed)
    sim = Sim(svc, fleet, tokens, plan, ticks=range(60, 4 * 3600, 60))
    sim.run()
    assert fleet.max_held >= 2      # scenario: the day carried several orders at once
    check_day(svc, fleet)


@pytest.mark.parametrize("late", [False, True])
def test_stage4_day_keeps_every_rule(svc, late):
    """Stage 4: cancellations, couriers going offline, undone reports and two-restaurant
    orders on a day with traffic, shifts and scheduled orders (and, in the second run, late
    reports of either pickup); every response, the day and its past against the model."""
    span = 3 * 3600
    seed, plan, tokens = make_day(41, restaurants=8, couriers=8, customers=5, orders=150,
                                  span=span, area=60, stage4=True)
    svc.reset(seed)
    fleet = Fleet(seed)
    sim = Sim(svc, fleet, tokens, plan, ticks=range(60, 5 * 3600, 60),
              late=(random.Random(7), 0.2, 600) if late else None,
              **stage4_events(seed, 41, span))
    sim.run()
    ev = fleet.events
    print("\n[stage-4 day] %r, refused %d, late reports %d" % (ev, sim.refused, sim.late_reports))
    # scenario: every stage-4 event happened, with effects
    for k in ("cancel", "too_late", "offline", "returned", "undo", "two", "second_pickup"):
        assert ev[k] > 0, k
    # an order given back went to another courier afterwards
    assert any(len(h) > 1 and h[-1][0] != h[0][0] for h in fleet.hist.values()), \
        "scenario: an order dispatched again to another courier"
    if late:
        assert sim.late_reports > 0
    check_day(svc, fleet)


def late_reports(level):
    return (random.Random(5), 0.25, 900) if level == 3 else None


def level_day(seed_no, level, **kw):
    """make_day for a stage-2, -3 or -4 day."""
    return make_day(seed_no, stage3=level >= 3, stage4=level == 4, **kw)


def level_sim(svc, fleet, seed, tokens, plan, ticks, level, seed_no, span, **kw):
    events = stage4_events(seed, seed_no, span) if level == 4 else {}
    return Sim(svc, fleet, tokens, plan, ticks=ticks, late=late_reports(level), **events, **kw)


@pytest.mark.parametrize("level", [2, 3, 4])
def test_restart_mid_day(svc, monkeypatch, level):
    if svc.t.name == "http" and not CONTAINER:
        pytest.skip("DISPATCH_CONTAINER not set")
    if svc.t.name == "inproc":
        import app.server as server
        monkeypatch.setattr(server, "SNAPSHOT_EVERY", 25)   # snapshot, then journal replay
    seed, plan, tokens = level_day(11, level, restaurants=6, couriers=5, customers=4, orders=90,
                                   span=2 * 3600, area=50)
    svc.reset(seed)
    fleet = Fleet(seed)
    sim = level_sim(svc, fleet, seed, tokens, plan, range(60, 3 * 3600, 60), level, 11, 2 * 3600)
    sim.run(until=3600)
    before, exported = full_view(svc), export_doc(svc)
    svc.t.restart()
    if svc.t.name == "inproc":
        assert svc.t.app.replay_mismatches == 0
    assert full_view(svc) == before
    assert export_doc(svc) == exported
    sim.run()                     # the routes and the plans survived: the day goes on
    check_day(svc, fleet)
    assert full_view(svc) == uninterrupted(seed, plan, tokens, range(60, 3 * 3600, 60), level, 11)


def uninterrupted(seed, plan, tokens, ticks, level=2, seed_no=0):
    """The same day on a separate in-process service, without restart or transfer."""
    twin = Svc(InProc(None))
    twin.reset(seed)
    level_sim(twin, Fleet(seed), seed, tokens, plan, ticks, level, seed_no, 2 * 3600,
              verify_every=0).run()
    return full_view(twin)


@pytest.mark.parametrize("level", [2, 3, 4])
def test_export_and_import_mid_day(svc, level):
    """G8: departure state, pay so far, plans and routes survive an export and
    an import in the middle of legs; the day ends as it does without them."""
    seed, plan, tokens = level_day(17, level, restaurants=6, couriers=5, customers=4, orders=90,
                                   span=2 * 3600, area=50)
    svc.reset(seed)
    fleet = Fleet(seed)
    sim = level_sim(svc, fleet, seed, tokens, plan, range(60, 3 * 3600, 60), level, 17, 2 * 3600)
    t = 1800
    while True:   # stop where an order on board has already earned pay on a shared leg
        sim.run(until=t)
        aboard = [x for c in fleet.held for x in fleet.held[c]
                  if fleet.orders[x]["picked_up_at"] is not None]
        if any(fleet.pay[x] for x in aboard) or not sim.heap:
            break
        t += 60
    assert any(fleet.pay[x] for x in aboard), "scenario: an order mid-leg with pay so far"
    before, raw = full_view(svc), export_doc(svc)
    svc.reset(SEED2)
    status, out = svc.raw("POST", "/_test/import", raw)
    assert status == 204, out
    assert full_view(svc) == before and export_doc(svc) == raw
    sim.run()
    check_day(svc, fleet)
    assert full_view(svc) == uninterrupted(seed, plan, tokens, range(60, 3 * 3600, 60), level, 17)


# ---------------------------------------------------------------- stage 4 ----

# r1 and r2 ten blocks apart; c1 (capacity 2) next to r1; c2 far away and on shift only late in
# the day, so every early dispatch goes to c1.
SEED4 = {
    "restaurants": [{"restaurant_id": "r1", "location": {"x": 0, "y": 0}, "prep_seconds": 600},
                    {"restaurant_id": "r2", "location": {"x": 10, "y": 0}, "prep_seconds": 300}],
    "couriers": [{"courier_id": "c1", "location": {"x": 0, "y": 5}, "token": "tok-c1", "capacity": 2},
                 {"courier_id": "c2", "location": {"x": 300, "y": 300}, "token": "tok-c2",
                  "shift": {"start": 50000, "end": 60000}}],
    "customers": [{"customer_id": "u1", "token": "tok-u1"}, {"customer_id": "u2", "token": "tok-u2"}],
    "ops_token": OPS,
}
BODY4 = {"restaurant_id": "r1", "dropoff": {"x": 0, "y": 10}, "price": 9000}


def cancel_path(oid):
    return "/orders/%s/cancel" % q(oid)


def test_cancel_check_order(svc):
    svc.reset(SEED4)
    status, body = svc.order(dict(BODY4, at=100, scheduled_for=20000))     # its window is closed
    assert status == 201, body
    o = body["order"]
    oid = o["order_id"]
    assert (o["status"], o["cancelled_at"], o["second_restaurant_id"], o["second_ready_at"],
            o["second_picked_up_at"]) == ("placed", None, None, None, None)
    path = cancel_path(oid)
    # 401, then 403 (ops and courier tokens), then 404 (unknown, another customer's), all
    # before the body and the Idempotency-Key
    assert err(svc.req("POST", path, {})[1]) == "unauthenticated"
    for tok in (OPS, "tok-c1"):
        assert err(svc.req("POST", path, {}, token=tok)[1]) == "forbidden"
    for p, tok in ((cancel_path("nope"), U1), (path, U2)):
        status, out = svc.req("POST", p, {}, token=tok)
        assert (status, err(out)) == (404, "not_found"), (p, tok)
    assert err(svc.req("GET", path, token=U1)[1]) == "method_not_allowed"
    # 422: the Idempotency-Key, then the body
    status, out = svc.req("POST", path, {"at": 200}, token=U1)
    assert (status, err(out)) == (422, "validation_failed")
    for bad in ({}, {"at": -1}, {"at": "200"}, {"at": 200.0}, {"at": True}, {"at": None},
                {"at": 200, "reason": "x"}, [], 200):
        status, out = svc.post(path, bad, U1)
        assert (status, err(out)) == (422, "validation_failed"), bad
    # then the repeated key, then stale_time (a cancel is never late), then too_late
    assert svc.tick(500)[0] == 200
    key = new_key()
    stale = svc.cancel(oid, 400, key=key)
    assert stale[0] == 409 and err(stale[1]) == "stale_time"
    assert svc.cancel(oid, 400, key=key) == stale                       # a stored refusal
    assert err(svc.cancel(oid, 401, key=key)[1]) == "idempotency_key_reuse"
    assert svc.get("/orders/" + oid)[1]["status"] == "placed"
    key = new_key()
    status, body = svc.cancel(oid, 600, key=key)
    assert status == 200 and set(body) == {"order", "dispatches", "routes"}, body
    assert body["order"] == dict(o, status="cancelled", cancelled_at=600, eta=None)
    raw = svc.raw("POST", path, b'{"at": 600}', token=U1, key=key)
    assert raw == svc.raw("POST", path, b'{"at":600}', token=U1, key=key)   # the stored bytes
    assert json.loads(raw[1]) == body
    assert err(svc.cancel(oid, 600)[1]) == "too_late"                   # cancelled already
    assert err(svc.cancel(oid, 700)[1]) == "too_late"
    # a dispatched order cannot be cancelled
    status, body = svc.order(dict(BODY4, at=700))
    assert status == 201 and body["dispatches"] == [
        {"courier_id": "c1", "order_id": body["order"]["order_id"]}], body
    assert err(svc.cancel(body["order"]["order_id"], 700)[1]) == "too_late"


def test_cancelled_orders_in_reads_and_the_past(svc):
    svc.reset(SEED4)
    oid = svc.order(dict(BODY4, at=100, scheduled_for=20000))[1]["order"]["order_id"]
    other = svc.order(dict(BODY4, at=150, scheduled_for=21000))[1]["order"]["order_id"]
    assert svc.cancel(oid, 600)[0] == 200
    status, page = svc.get("/orders?status=cancelled")
    assert status == 200 and [o["order_id"] for o in page["orders"]] == [oid]
    assert [o["order_id"] for o in svc.get("/orders?status=placed")[1]["orders"]] == [other]
    assert svc.get("/orders?status=bogus")[0] == 422
    s = svc.get("/summary")[1]
    assert (s["accepted"], s["cancelled"], s["delivered"], s["value"]) == (2, 1, 0, 0)
    assert svc.get("/summary?as_of=599")[1]["cancelled"] == 0
    assert svc.get("/summary?as_of=600")[1]["cancelled"] == 1
    past = svc.get("/orders/%s?as_of=599" % oid)[1]
    assert (past["status"], past["cancelled_at"]) == ("placed", None)
    now = svc.get("/orders/%s?as_of=600" % oid, token=U1)[1]
    assert (now["status"], now["cancelled_at"], now["eta"]) == ("cancelled", 600, None)


SEED_ONE4 = dict(SEED4, couriers=[dict(SEED4["couriers"][0], capacity=1)])


def test_a_cancelled_order_is_worth_nothing_even_after_it_was_lost(svc):
    svc.reset(SEED_ONE4)
    a = svc.order(dict(BODY4, at=0, price=8000))[1]
    assert a["dispatches"] == [{"courier_id": "c1", "order_id": a["order"]["order_id"]}]
    status, b = svc.order(dict(BODY4, at=10, price=6000))       # planned after A; c1 holds A
    assert status == 201 and b["order"]["courier_id"] is None, b
    b = b["order"]
    lost = b["promised_by"] + 1801
    assert svc.tick(lost)[1]["dispatches"] == []                 # no idle courier on shift
    assert svc.get("/summary")[1]["value"] == -(8000 // 2) - (6000 // 2)
    assert svc.cancel(b["order_id"], lost + 10)[0] == 200
    assert svc.get("/summary")[1]["value"] == -(8000 // 2)        # B is worth 0 now
    s = svc.get("/summary?as_of=%d" % lost)[1]                   # as it stood then
    assert (s["value"], s["cancelled"]) == (-(8000 // 2) - (6000 // 2), 0)
    past = svc.get("/orders/%s?as_of=%d" % (b["order_id"], lost))[1]
    assert (past["status"], past["cancelled_at"]) == ("placed", None)


@pytest.mark.parametrize("body", [
    {"event": "offline", "order_id": "x", "at": 1},
    {"event": "offline", "order_id": None, "at": 1},
    {"event": "offline", "at": -1},
    {"event": "offline", "at": "1"},
    {"event": "offline"},
    {"event": "offline", "at": 1, "extra": 1},
    {"event": "undo", "at": 1},
    {"event": "undo", "order_id": None, "at": 1},
    {"event": "undo", "order_id": 5, "at": 1},
    {"event": "second_picked_up", "at": 1},
    {"event": "second_picked_up", "order_id": 7, "at": 1},
    {"event": "cancel", "order_id": "x", "at": 1},
    {"event": "Offline", "at": 1},
])
def test_stage4_report_body_validation(svc, body):
    status, out = svc.post("/couriers/c1/reports", body, "tok-c1")
    assert (status, err(out)) == (422, "validation_failed"), body


@pytest.mark.parametrize("second", ["r1", "zz", "", None, 5, ["r2"], {"id": "r2"}, True])
def test_second_restaurant_validation(svc, second):
    svc.reset(SEED4)
    body = dict(BODY4, at=100, second_restaurant_id=second)
    status, out = svc.order(body)
    assert (status, err(out)) == (422, "validation_failed"), second
    # body validation comes before the repeated key and before stale_time (L6)
    key = new_key()
    assert svc.order(dict(BODY4, at=100), key=key)[0] == 201
    assert err(svc.order(dict(body, at=100), key=key)[1]) == "validation_failed"
    assert svc.tick(500)[0] == 200
    assert err(svc.order(dict(body, at=10))[1]) == "validation_failed"
    assert svc.get("/summary")[1]["accepted"] == 1


def test_scheduled_two_restaurant_order_bound_uses_the_first_restaurant(svc):
    svc.reset(SEED4)
    # r2 (prep 300) first, r1 (prep 600) second: the earliest scheduled_for is at + 300 (L6)
    body = dict(BODY4, restaurant_id="r2", second_restaurant_id="r1", at=1000)
    assert err(svc.order(dict(body, scheduled_for=1299))[1]) == "validation_failed"
    status, out = svc.order(dict(body, scheduled_for=1300))
    assert status == 201, out
    o = out["order"]
    assert (o["ready_at"], o["second_ready_at"], o["scheduled_for"]) == (1300, 1300, 1300)
    # promised_by: ready + r2 -> r1 (10 blocks) + r1 -> dropoff (10 blocks) + 900
    assert o["promised_by"] == 1300 + 20 * 10 + 20 * 10 + 900


def test_offline(svc):
    svc.reset(SEED4)
    a = svc.order(dict(BODY4, at=0))[1]
    b = svc.order(dict(BODY4, at=10, dropoff={"x": 0, "y": 20}))[1]
    a, b = a["order"]["order_id"], b["order"]["order_id"]
    c1 = svc.get("/couriers/c1")[1]
    assert sorted(c1["order_ids"]) == sorted([a, b]) and c1["offline"] is False
    # G4: second_picked_up for a held one-restaurant order is wrong_state; not held, wrong_order
    assert err(svc.report("c1", "second_picked_up", a, 600)[1]) == "wrong_state"
    assert err(svc.report("c1", "second_picked_up", "nope", 600)[1]) == "wrong_order"
    assert svc.report("c1", "picked_up", a, 600)[0] == 200
    status, out = svc.post("/couriers/c1/reports", {"event": "offline", "order_id": b, "at": 700},
                           "tok-c1")
    assert (status, err(out)) == (422, "validation_failed")
    assert err(svc.report("c1", "offline", None, 599)[1]) == "stale_time"      # never late
    status, body = svc.report("c1", "offline", None, 700)
    assert status == 200 and set(body) == {"courier", "dispatches", "routes"}, body
    c = body["courier"]
    assert (c["offline"], c["order_ids"], c["route"]) == (
        True, [a], [{"order_id": a, "action": "dropoff"}])
    assert body["dispatches"] == []         # c1 is offline, c2 is not on shift
    ob = svc.get("/orders/" + b)[1]
    assert (ob["status"], ob["courier_id"], ob["dispatched_at"]) == ("placed", None, None)
    assert svc.get("/couriers/c1")[1] == c
    assert err(svc.report("c1", "offline", None, 700)[1]) == "wrong_state"     # a second one
    assert err(svc.report("c1", "undo", a, 700)[1]) == "wrong_state"           # last was offline
    # it still reports the stops of the order it kept
    status, body = svc.report("c1", "delivered", a, 900)
    assert status == 200 and body["courier"]["offline"] is True
    assert body["courier"]["status"] == "idle"
    # B is overdue, but no courier may take it: c1 is offline, c2 off shift (L8)
    assert svc.tick(ob["promised_by"] + 1)[1]["dispatches"] == []
    # the past: B was with c1 from 10 (placed and dispatched) until 700
    assert svc.get("/orders/%s?as_of=9" % b)[0] == 404
    for t, cid in ((10, "c1"), (699, "c1"), (700, None), (900, None)):
        past = svc.get("/orders/%s?as_of=%d" % (b, t))[1]
        assert past["courier_id"] == cid, (t, past)
        assert past["status"] == ("dispatched" if cid else "placed"), (t, past)
        assert past["dispatched_at"] == (10 if cid else None), (t, past)


def test_undo(svc):
    svc.reset(SEED4)
    a = svc.order(dict(BODY4, at=0))[1]["order"]["order_id"]
    assert err(svc.report("c1", "undo", a, 10)[1]) == "wrong_state"            # no report yet
    status, body = svc.report("c1", "picked_up", a, 600)
    assert status == 200 and body["courier"]["location"] == {"x": 0, "y": 0}
    # B is dispatched to c1 after that report: an undo gives it back
    status, body = svc.order(dict(BODY4, at=610, dropoff={"x": 0, "y": 20}))
    b = body["order"]["order_id"]
    assert body["dispatches"] == [{"courier_id": "c1", "order_id": b}], body
    assert err(svc.report("c1", "undo", a, 500)[1]) == "stale_time"            # never late
    assert err(svc.report("c1", "undo", b, 620)[1]) == "wrong_order"
    status, body = svc.report("c1", "undo", a, 620)
    assert status == 200 and set(body) == {"courier", "dispatches", "routes"}, body
    c = body["courier"]
    assert c["location"] == {"x": 0, "y": 5}                     # where it was before
    assert c["route"][0] == {"order_id": a, "action": "pickup"} and c["order_ids"][0] == a
    oa, ob = svc.get("/orders/" + a)[1], svc.get("/orders/" + b)[1]
    assert (oa["status"], oa["picked_up_at"]) == ("dispatched", None)
    # B went back to placed; the policy may dispatch it again in this very response
    if ob["status"] == "dispatched":
        assert {"courier_id": ob["courier_id"], "order_id": b} in body["dispatches"]
        assert ob["dispatched_at"] == 620
    else:
        assert (ob["status"], ob["courier_id"], b in c["order_ids"]) == ("placed", None, False)
    hist = svc.get("/orders/%s?as_of=615" % b)[1]                # with c1 from 610 to 620
    assert (hist["courier_id"], hist["dispatched_at"]) == ("c1", 610)
    assert err(svc.report("c1", "undo", a, 620)[1]) == "wrong_state"           # last was undo
    assert err(svc.report("c1", "undo", "nope", 620)[1]) == "wrong_state"      # before wrong_order
    # the pickup again, the route up to A's delivery, then an undo of the delivery
    assert svc.get("/couriers/c1")[1]["route"][0] == {"order_id": a, "action": "pickup"}

    def follow_until(stop):
        """Report c1's stops in route order until `stop`; return what c1 was just before."""
        while True:
            before = svc.get("/couriers/c1")[1]
            s = before["route"][0]
            o = svc.get("/orders/" + s["order_id"])[1]
            t = svc.get("/summary")[1]["at"] + 100
            if s["action"] == "pickup":
                t = max(t, o["ready_at"])
            ev = {"pickup": "picked_up", "dropoff": "delivered"}[s["action"]]
            status, body = svc.report("c1", ev, s["order_id"], t)
            assert status == 200, body
            if s == stop:
                return t, before

    done_at, before = follow_until({"order_id": a, "action": "dropoff"})
    ledger = svc.get("/ledger")[1]["entries"]
    assert ledger[-1]["order_id"] == a
    status, body = svc.report("c1", "undo", a, done_at + 5)
    assert status == 200, body
    c = body["courier"]
    # held again in its place, the count back down, where it was before the report
    assert c["order_ids"] == before["order_ids"]
    assert c["delivered_count"] == before["delivered_count"]
    assert c["location"] == before["location"]
    assert c["route"][0] == {"order_id": a, "action": "dropoff"}
    oa = svc.get("/orders/" + a)[1]
    assert (oa["status"], oa["delivered_at"]) == ("picked_up", None)
    assert svc.get("/ledger")[1]["entries"] == ledger[:-1]
    assert svc.get("/summary")[1]["delivered"] == len(ledger) - 1
    # in the past the delivery was never made
    assert svc.get("/orders/%s?as_of=%d" % (a, done_at))[1]["delivered_at"] is None
    # delivered again: back in the ledger
    status, body = svc.report("c1", "delivered", a, done_at + 300)
    assert status == 200 and svc.get("/ledger")[1]["entries"][-1]["order_id"] == a


def test_two_restaurant_order(svc):
    svc.reset(SEED4)
    body = dict(BODY4, at=0, dropoff={"x": 10, "y": 10}, price=10000, second_restaurant_id="r2")
    status, out = svc.order(body)
    assert status == 201, out
    o = out["order"]
    oid = o["order_id"]
    # ready_at 600 (r1), second_ready_at 300 (r2); promised_by from the later one
    assert (o["ready_at"], o["second_ready_at"], o["second_restaurant_id"]) == (600, 300, "r2")
    assert o["promised_by"] == 600 + 20 * 10 + 20 * 10 + 900
    assert o["second_picked_up_at"] is None and o["status"] == "dispatched"
    route = svc.get("/couriers/c1")[1]["route"]
    assert sorted(s["action"] for s in route) == ["dropoff", "pickup", "second_pickup"]
    assert route[-1] == {"order_id": oid, "action": "dropoff"}
    first, second = route[0], route[1]
    ev = {"pickup": "picked_up", "second_pickup": "second_picked_up"}
    # G4: the pickup that is not the route's head is wrong_state
    t_late = max(o["ready_at"], o["second_ready_at"])
    assert err(svc.report("c1", ev[second["action"]], oid, t_late)[1]) == "wrong_state"
    # each pickup waits for its own restaurant's ready time
    early = (o["ready_at"] if first["action"] == "pickup" else o["second_ready_at"]) - 1
    assert err(svc.report("c1", ev[first["action"]], oid, early)[1]) == "not_ready"
    t1 = early + 1
    status, body = svc.report("c1", ev[first["action"]], oid, t1)
    assert status == 200, body
    assert body["courier"]["status"] == "to_pickup"
    got = svc.get("/orders/" + oid)[1]
    assert got["status"] == "dispatched"          # one pickup reported: not picked_up yet
    assert err(svc.cancel(oid, t1)[1]) == "too_late"
    # ... and a courier going offline keeps it, with its remaining stops
    status, body = svc.report("c1", "offline", None, t1)
    assert status == 200 and body["courier"]["order_ids"] == [oid], body
    assert body["courier"]["route"][0] == second and body["courier"]["offline"] is True
    assert svc.get("/orders/" + oid)[1]["courier_id"] == "c1"
    t2 = max(t1, o["ready_at"] if second["action"] == "pickup" else o["second_ready_at"]) + 200
    status, body = svc.report("c1", ev[second["action"]], oid, t2)
    assert status == 200, body
    got = svc.get("/orders/" + oid)[1]
    assert got["status"] == "picked_up" and got["picked_up_at"] is not None
    assert got["second_picked_up_at"] is not None
    assert body["courier"]["location"] == svc.get("/couriers/c1")[1]["location"]
    t3 = t2 + 400
    status, body = svc.report("c1", "delivered", oid, t3)
    assert status == 200, body
    entry = svc.get("/ledger")[1]["entries"][0]
    # pay: the order is on board from its first pickup, over the 10 blocks between the two
    # restaurants and the 10 blocks to the dropoff: 200 agorot
    assert entry == {"order_id": oid, "courier_id": "c1", "restaurant_id": "r1", "price": 10000,
                     "restaurant": 3500, "courier": 800, "platform": 2200,
                     "second_restaurant_id": "r2", "second_restaurant": 3500}
    assert svc.get("/summary")[1]["restaurant_total"] == 7000
    # the past: one pickup made, then both
    past = svc.get("/orders/%s?as_of=%d" % (oid, t1))[1]
    assert past["status"] == "dispatched"
    assert svc.get("/orders/%s?as_of=%d" % (oid, t2))[1]["status"] == "picked_up"


# ------------------------------------------------------ stage-1 upgrade ----

STAGE1_SCRIPT = r'''
import heapq, itertools, json, sys
args = json.loads(sys.stdin.read())
sys.path.insert(0, args["stage1_dir"])
from app.server import App

app = App(data_dir=None)
calls = []


def call(method, path, token=None, key=None, body=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    if key is not None:
        headers["Idempotency-Key"] = key
    data = json.dumps(body).encode() if body is not None else b""
    status, _, out = app.handle(method, path, headers, data)
    if key is not None:
        calls.append({"path": path, "token": token, "key": key, "body": body,
                      "status": status, "response": out.decode("utf-8")})
    return status, (json.loads(out) if out else None)


def dist(a, b):
    return abs(a["x"] - b["x"]) + abs(a["y"] - b["y"])


seed = args["seed"]
ops = seed["ops_token"]
assert call("POST", "/_test/reset", body=seed)[0] == 204
rest = {r["restaurant_id"]: r["location"] for r in seed["restaurants"]}
ctok = {c["courier_id"]: c["token"] for c in seed["couriers"]}
loc = {c["courier_id"]: c["location"] for c in seed["couriers"]}
orders, pending, heap, n, keys = {}, {}, [], itertools.count(), itertools.count(1)
for at, token, body in args["plan"]:
    heapq.heappush(heap, (at, 1, next(n), ["order", token, body]))
for at in args["ticks"]:
    heapq.heappush(heap, (at, 2, next(n), ["tick"]))


def dispatched(at, body):
    for x in body["dispatches"]:
        cid, o = x["courier_id"], orders[x["order_id"]]
        t = max(at + 20 * dist(loc[cid], rest[o["restaurant_id"]]), o["ready_at"])
        pending[cid] = ["picked_up", o["order_id"], t]
        heapq.heappush(heap, (t, 0, next(n), ["report", cid, "picked_up", o["order_id"]]))


def all_kinds():
    kinds = {"idle" if c not in pending else pending[c][0] for c in ctok}
    return kinds == {"idle", "picked_up", "delivered"}


last = 0
while heap and (heap[0][0] <= args["cut"] or not all_kinds()):
    at, _, _, ev = heapq.heappop(heap)
    last = at
    key = "s1-%d" % next(keys)
    if ev[0] == "order":
        st, body = call("POST", "/orders", ev[1], key, dict(ev[2], at=at))
        if st == 201:
            orders[body["order"]["order_id"]] = body["order"]
            dispatched(at, body)
    elif ev[0] == "tick":
        st, body = call("POST", "/ticks", ops, key, {"at": at})
        assert st == 200, body
        dispatched(at, body)
    else:
        cid, event, oid = ev[1], ev[2], ev[3]
        st, body = call("POST", "/couriers/%s/reports" % cid, ctok[cid], key,
                        {"event": event, "order_id": oid, "at": at})
        assert st == 200, body
        o = orders[oid]
        if event == "picked_up":
            loc[cid] = rest[o["restaurant_id"]]
            t = at + 20 * dist(loc[cid], o["dropoff"])
            pending[cid] = ["delivered", oid, t]
            heapq.heappush(heap, (t, 0, next(n), ["report", cid, "delivered", oid]))
        else:
            loc[cid] = o["dropoff"]
            del pending[cid]
        dispatched(at, body)
# stored refusals are completed responses too
call("POST", "/ticks", ops, "s1-stale", {"at": 0})
first = sorted(ctok)[0]
call("POST", "/couriers/%s/reports" % first, ctok[first], "s1-wrong",
     {"event": "picked_up", "order_id": "nope", "at": last})


def pages(path, field):
    out, after = [], None
    while True:
        st, page = call("GET", path + "?limit=200" + ("&after=" + after if after else ""), ops)
        out += page[field]
        if not page["has_more"]:
            return out
        after = page[field][-1]["order_id"]


st, _, export = app.handle("GET", "/_test/export", {}, b"")
assert st == 200
sys.stdout.write(json.dumps({
    "export": export.decode("ascii"), "calls": calls, "last": last, "pending": pending,
    "couriers": {cid: call("GET", "/couriers/" + cid, ops)[1] for cid in ctok},
    "orders": pages("/orders", "orders"), "ledger": pages("/ledger", "entries"),
    "summary": call("GET", "/summary", ops)[1]}))
'''


def stage1_day(seed, plan, ticks, cut):
    """Play a day on the FROZEN stage-1 service (in a subprocess: both stages'
    packages are named `app`) and return its export, its completed responses
    and its views at the end."""
    if not os.path.isfile(os.path.join(STAGE1_DIR, "app", "server.py")):
        pytest.skip("frozen stage-1 service not found at %s" % STAGE1_DIR)
    env = {k: v for k, v in os.environ.items() if k != "DISPATCH_POLICY"}
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", STAGE1_SCRIPT],
                          input=json.dumps({"stage1_dir": STAGE1_DIR, "seed": seed,
                                            "plan": plan, "ticks": list(ticks),
                                            "cut": cut}).encode(),
                          capture_output=True, env=env, timeout=600)
    assert proc.returncode == 0, proc.stderr.decode()[-4000:]
    return json.loads(proc.stdout)


def stage1_seed_and_plan(seed_no, **kw):
    seed, plan, tokens = make_day(seed_no, caps=(1, 1), **kw)
    for c in seed["couriers"]:
        c.pop("capacity", None)     # a stage-1 reset has no capacity
    return seed, plan, tokens


LATER_ORDER_FIELDS = ("scheduled_for", "eta", "cancelled_at", "second_restaurant_id",
                      "second_ready_at", "second_picked_up_at")


def assert_same_day(svc, old, shifts=False):
    """The imported day reads as the earlier stage left it. Later stages add scheduled_for
    and eta (stage 3; eta worked out now), cancelled_at and the second_* fields (stage 4), all
    null for an imported order; the couriers' shift (null before stage 3) and offline (false);
    the summary's cancelled (0) and the ledger's second-restaurant fields (null, 0) (L9)."""
    orders = all_pages(svc, "/orders", "orders")
    assert [o["order_id"] for o in orders] == [o["order_id"] for o in old["orders"]]
    for o, was in zip(orders, old["orders"]):
        assert set(o) == set(was) | set(LATER_ORDER_FIELDS), sorted(o)
        assert {k: o[k] for k in was} == was, (o, was)
        for k in LATER_ORDER_FIELDS:
            if k not in was and k != "eta":
                assert o[k] is None, (k, o)
        assert (o["eta"] is None) == (o["status"] not in ("dispatched", "picked_up")), o
    assert all_pages(svc, "/ledger", "entries") == [
        dict(e, second_restaurant_id=None, second_restaurant=0) for e in old["ledger"]]
    assert svc.get("/summary")[1] == dict(old["summary"], cancelled=0)
    for c in svc.get("/couriers")[1]["couriers"]:
        assert c["offline"] is False
        if not shifts:
            assert c["shift"] is None


def run_frozen(script, stage_dir, args):
    """Run a script against a FROZEN earlier stage in a subprocess (every stage's package is
    named `app`) and return its JSON output."""
    if not os.path.isfile(os.path.join(stage_dir, "app", "server.py")):
        pytest.skip("frozen service not found at %s" % stage_dir)
    env = {k: v for k, v in os.environ.items() if k not in ("DISPATCH_POLICY", "DISPATCH_URL",
                                                            "DISPATCH_CONTAINER")}
    # -B: nothing is written into the frozen stage's directories
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", script],
                          input=json.dumps(dict(args, stage_dir=stage_dir)).encode(),
                          capture_output=True, env=env, timeout=600)
    assert proc.returncode == 0, proc.stderr.decode()[-4000:]
    return json.loads(proc.stdout)


# The frozen stage-2 service plays a day with its own test model (stage-2/tests/test_api.py:
# Fleet, Sim, make_day), every keyed call recorded, cut while couriers are on their way.
STAGE2_SCRIPT = r'''
import json, sys
args = json.loads(sys.stdin.read())
sys.path.insert(0, args["stage_dir"] + "/tests")
import test_api as T

calls = []
raw = T.Svc.raw


def recording(self, method, path, data=b"", token=None, key=None, headers=None):
    status, out = raw(self, method, path, data, token=token, key=key, headers=headers)
    if key is not None:
        calls.append({"path": path, "token": token, "key": key, "body": json.loads(data),
                      "status": status, "response": out.decode("utf-8")})
    return status, out


T.Svc.raw = recording
seed, plan, tokens = T.make_day(*args["day"], **args["day_kw"])
svc = T.Svc(T.InProc(None))
svc.reset(seed)
fleet = T.Fleet(seed)
sim = T.Sim(svc, fleet, tokens, plan, ticks=range(60, args["end"], 60))
sim.run(until=args["cut"])
# stored refusals are completed responses too
svc.post("/ticks", {"at": 0}, T.OPS, key="s2-stale")
first = sorted(tokens)[0]
svc.post("/couriers/%s/reports" % first, {"event": "picked_up", "order_id": "nope", "at": sim.now},
         tokens[first], key="s2-wrong")
pending = sorted([at, ev[1], ev[2]] for at, _, _, ev in sim.heap if ev[0] == "report")
rest = sorted([at, ev[0], ev[1:]] for at, _, _, ev in sim.heap if ev[0] != "report")
sys.stdout.write(json.dumps({
    "seed": seed, "plan": plan, "tokens": tokens, "export": T.export_doc(svc).decode("ascii"),
    "calls": calls, "now": sim.now, "pending": pending, "max_held": fleet.max_held,
    "pay": fleet.pay,
    "couriers": svc.get("/couriers")[1]["couriers"],
    "orders": T.all_pages(svc, "/orders", "orders"), "ledger": T.all_pages(svc, "/ledger", "entries"),
    "summary": svc.get("/summary")[1]}))
'''

STAGE2_DIR = os.environ.get("DISPATCH_STAGE2_DIR") or os.path.join(
    os.path.dirname(STAGE_DIR), "stage-2")


def repeat_calls(svc, calls):
    """Every response completed before the export is repeated exactly."""
    for c in calls:
        status, got = svc.raw("POST", c["path"], json.dumps(c["body"]).encode(),
                              token=c["token"], key=c["key"])
        assert (status, got.decode("utf-8")) == (c["status"], c["response"]), c["key"]


def test_upgrade_from_a_stage2_export(svc):
    s2 = run_frozen(STAGE2_SCRIPT, STAGE2_DIR, {
        "day": [23, 6, 5, 4, 90], "day_kw": {"span": 2 * 3600, "area": 50},
        "end": 3 * 3600, "cut": 3000})
    assert s2["max_held"] >= 2 and s2["pending"]        # scenario: shared routes, on the way
    raw = s2["export"].encode("ascii")
    assert json.loads(raw)["format"] == "dispatch-state-export/stage-2/v1"
    status, out = svc.raw("POST", "/_test/import", raw)
    assert status == 204, out
    repeat_calls(svc, s2["calls"])
    order_calls = [c for c in s2["calls"] if c["path"] == "/orders" and c["status"] == 201]
    c = order_calls[0]
    status, out = svc.post(c["path"], dict(c["body"], price=c["body"]["price"] + 1), c["token"],
                           key=c["key"])
    assert (status, err(out)) == (409, "idempotency_key_reuse")
    assert_same_day(svc, s2)
    for c in svc.get("/couriers")[1]["couriers"]:
        old = next(x for x in s2["couriers"] if x["courier_id"] == c["courier_id"])
        assert c == dict(old, shift=None, offline=False)
    # the day continues in stage 4, the couriers on their way reporting as stage 2 sent them
    seed = s2["seed"]
    fleet = Fleet(seed)
    fleet.adopt(svc)
    # travel pay the orders aboard earned on stage-2 legs, as stage 2's own model counted it
    fleet.pay.update({oid: s2["pay"][oid] for oid in fleet.pay if oid in s2["pay"]})
    sim = Sim(svc, fleet, s2["tokens"], [tuple(p) for p in s2["plan"] if p[0] > s2["now"]],
              ticks=range((s2["now"] // 60 + 1) * 60, 3 * 3600, 60))
    for t, cid, stop in s2["pending"]:
        assert fleet.route[cid][0] == stop
        sim.pending[cid] = stop
        sim.push(t, 0, ("report", cid, stop, t))
    sim.run()
    check_day(svc, fleet)
    repeat_calls(svc, s2["calls"])
    raw3 = export_doc(svc)
    assert json.loads(raw3)["format"] == "dispatch-state-export/stage-4/v1"
    before = full_view(svc)
    svc.reset(SEED2)
    status, out = svc.raw("POST", "/_test/import", raw3)
    assert status == 204, out
    assert full_view(svc) == before
    repeat_calls(svc, s2["calls"])
    if svc.t.name == "inproc" or CONTAINER:
        svc.t.restart()
        assert full_view(svc) == before
        repeat_calls(svc, s2["calls"])


# The frozen stage-3 service (its default policy, replan-scheduled, stored in its export) plays
# a day with traffic, shifts and scheduled orders with its own test model, every keyed call
# recorded, cut while couriers are on their way.
STAGE3_SCRIPT = STAGE2_SCRIPT.replace('key="s2-stale"', 'key="s3-stale"').replace(
    'key="s2-wrong"', 'key="s3-wrong"').replace(
    'pending = sorted([at, ev[1], ev[2]] for', 'pending = sorted([at, ev[1], ev[2], ev[3]] for')

STAGE3_DIR = os.environ.get("DISPATCH_STAGE3_DIR") or os.path.join(
    os.path.dirname(STAGE_DIR), "stage-3")


def test_upgrade_from_a_stage3_export(svc):
    span = 2 * 3600
    s3 = run_frozen(STAGE3_SCRIPT, STAGE3_DIR, {
        "day": [31, 6, 6, 4, 100], "day_kw": {"span": span, "area": 50, "stage3": True},
        "end": 3 * 3600, "cut": 3000})
    assert s3["max_held"] >= 2 and s3["pending"]        # scenario: shared routes, on the way
    assert any(o["scheduled_for"] is not None for o in s3["orders"])
    assert any(c["shift"] is not None for c in s3["couriers"])
    raw = s3["export"].encode("ascii")
    doc = json.loads(raw)
    assert doc["format"] == "dispatch-state-export/stage-3/v1"
    # the frozen stage-3 default: an unregistered policy name loads under stage 4's (L9 amended)
    assert doc["payload"]["engine"]["policy"]["name"] == "replan-scheduled"
    status, out = svc.raw("POST", "/_test/import", raw)
    assert status == 204, out
    repeat_calls(svc, s3["calls"])
    c = [c for c in s3["calls"] if c["path"] == "/orders" and c["status"] == 201][0]
    status, out = svc.post(c["path"], dict(c["body"], price=c["body"]["price"] + 1), c["token"],
                           key=c["key"])
    assert (status, err(out)) == (409, "idempotency_key_reuse")
    assert_same_day(svc, s3, shifts=True)
    for c in svc.get("/couriers")[1]["couriers"]:
        old = next(x for x in s3["couriers"] if x["courier_id"] == c["courier_id"])
        assert c == dict(old, offline=False)
    # the day continues in stage 4 with cancellations, couriers going offline and undone
    # reports; the couriers on their way report as stage 3 sent them
    seed = s3["seed"]
    fleet = Fleet(seed)
    fleet.adopt(svc)
    fleet.pay.update({oid: s3["pay"][oid] for oid in fleet.pay if oid in s3["pay"]})
    # the rest of the day's orders, every third from two restaurants (M1: stage-4 traffic)
    ids = [r["restaurant_id"] for r in seed["restaurants"]]
    rest = []
    for i, (at, token, body) in enumerate(p for p in s3["plan"] if p[0] > s3["now"]):
        if i % 3 == 0:
            body = dict(body, second_restaurant_id=next(r for r in ids if r != body["restaurant_id"]))
        rest.append((at, token, body))
    sim = Sim(svc, fleet, s3["tokens"], rest,
              ticks=range((s3["now"] // 60 + 1) * 60, 3 * 3600, 60),
              **stage4_events(seed, 31, span, cancel=0.3, offline=0.6, undo=0.15))
    for t, cid, stop, made in s3["pending"]:
        assert fleet.route[cid][0] == stop
        sim.pending[cid] = stop
        sim.push(t, 0, ("report", cid, stop, made))
    sim.run()
    ev = fleet.events
    assert ev["cancel"] and ev["undo"] and ev["offline"] and ev["second_pickup"], ev
    check_day(svc, fleet)
    repeat_calls(svc, s3["calls"])
    raw4 = export_doc(svc)
    assert json.loads(raw4)["format"] == "dispatch-state-export/stage-4/v1"
    before = full_view(svc)
    svc.reset(SEED2)
    status, out = svc.raw("POST", "/_test/import", raw4)
    assert status == 204, out
    assert full_view(svc) == before
    repeat_calls(svc, s3["calls"])
    if svc.t.name == "inproc" or CONTAINER:
        svc.t.restart()
        assert full_view(svc) == before
        repeat_calls(svc, s3["calls"])


def test_upgrade_from_a_stage1_export(svc):
    seed, plan, tokens = stage1_seed_and_plan(5, restaurants=5, couriers=6, customers=4,
                                              orders=80, span=3 * 3600, area=50)
    s1 = stage1_day(seed, [p for p in plan if p[0] <= 5400], range(60, 5401, 60), cut=4800)
    last = s1["last"]
    raw = s1["export"].encode("ascii")
    status, out = svc.raw("POST", "/_test/import", raw)
    assert status == 204, out

    def repeats():
        """Every response completed before the export is repeated exactly."""
        for c in s1["calls"]:
            status, got = svc.raw("POST", c["path"], json.dumps(c["body"]).encode(),
                                  token=c["token"], key=c["key"])
            assert (status, got.decode("utf-8")) == (c["status"], c["response"]), c["key"]

    repeats()
    # stage-1 keys keep stage-1's comparison of body and path: a different body, or the
    # same key on another path (a percent-encoded variant of the same courier), is reuse
    for c in s1["calls"]:
        if c["path"] == "/orders":
            other = dict(c["body"], price=c["body"]["price"] + 1)
            status, out = svc.post(c["path"], other, c["token"], key=c["key"])
            assert (status, err(out)) == (409, "idempotency_key_reuse"), c["key"]
            break
    for c in s1["calls"]:
        if c["path"].startswith("/couriers/"):
            cid = c["path"].split("/")[2]
            variant = "/couriers/%s/reports" % "".join("%%%02X" % b for b in cid.encode())
            status, out = svc.post(variant, c["body"], c["token"], key=c["key"])
            assert (status, err(out)) == (409, "idempotency_key_reuse"), c["key"]
            break
    for c in s1["calls"]:
        if c["path"] == "/ticks" and c["status"] == 200:
            status, out = svc.post(c["path"], {"at": c["body"]["at"] + 1}, c["token"], key=c["key"])
            assert (status, err(out)) == (409, "idempotency_key_reuse"), c["key"]
            break
    # the day as stage 1 left it: no order scheduled, no courier with a shift
    assert_same_day(svc, s1)
    kinds = set()
    for c in svc.get("/couriers")[1]["couriers"]:
        old = s1["couriers"][c["courier_id"]]
        assert {k: c[k] for k in old} == old and c["capacity"] == 1
        oid = old["order_id"]
        kinds.add(old["status"])
        if old["status"] == "idle":
            assert (c["order_ids"], c["route"]) == ([], [])
        elif old["status"] == "to_pickup":
            assert (c["order_ids"], c["route"]) == ([oid], [{"order_id": oid, "action": "pickup"},
                                                            {"order_id": oid, "action": "dropoff"}])
        else:
            assert (c["order_ids"], c["route"]) == ([oid], [{"order_id": oid, "action": "dropoff"}])
    assert kinds == {"idle", "to_pickup", "to_dropoff"}, kinds   # scenario precondition
    assert [c["courier_id"] for c in svc.get("/couriers")[1]["couriers"]] == sorted(s1["couriers"])

    # the day continues in stage 2: the couriers on their way report as stage 1 sent them
    fleet = Fleet(seed)
    fleet.adopt(svc)
    sim = Sim(svc, fleet, tokens, [p for p in plan if p[0] > last],
              ticks=range((last // 60 + 1) * 60, 4 * 3600, 60))
    for cid, (event, oid, t) in sorted(s1["pending"].items()):
        stop = {"order_id": oid, "action": "pickup" if event == "picked_up" else "dropoff"}
        assert fleet.route[cid][0] == stop
        sim.pending[cid] = stop
        sim.push(t, 0, ("report", cid, stop, t))
    sim.run()
    check_day(svc, fleet)
    repeats()
    # this stage's own export, after the upgrade
    raw2 = export_doc(svc)
    assert json.loads(raw2)["format"] != json.loads(raw)["format"]
    before = full_view(svc)
    svc.reset(SEED2)
    status, out = svc.raw("POST", "/_test/import", raw2)
    assert status == 204, out
    assert full_view(svc) == before
    repeats()
    if svc.t.name == "inproc" or CONTAINER:
        svc.t.restart()
        assert full_view(svc) == before
        repeats()


def test_upgrade_rejects_altered_stage1_documents(svc):
    seed, plan, _ = stage1_seed_and_plan(3, restaurants=3, couriers=3, customers=2,
                                         orders=15, span=3600, area=40)
    s1 = stage1_day(seed, plan, range(60, 3601, 60), cut=1800)
    doc = json.loads(s1["export"])
    svc.reset(SEED2)
    assert svc.order(at=50)[0] == 201
    stage2_format = json.loads(export_doc(svc))["format"]
    before = full_view(svc)
    tampered = json.loads(s1["export"])
    tampered["payload"]["seed"]["ops_token"] = "stolen"
    relabelled = dict(doc, format=stage2_format)          # stage-1 MAC under the stage-2 marker
    own = json.loads(export_doc(svc))
    own_as_stage1 = dict(own, format=doc["format"])       # stage-3 MAC under the stage-1 marker
    own_as_stage2 = dict(own, format="dispatch-state-export/stage-2/v1")
    own_as_stage3 = dict(own, format="dispatch-state-export/stage-3/v1")
    for bad in (tampered, relabelled, own_as_stage1, own_as_stage2, own_as_stage3,
                dict(doc, mac="0" * 64)):
        status, out = svc.req("POST", "/_test/import", bad)
        assert (status, err(out)) == (422, "validation_failed")
        assert full_view(svc) == before
    status, out = svc.req("POST", "/_test/import", doc)    # after a client's JSON round trip
    assert status == 204, out
    assert svc.get("/summary")[1] == dict(s1["summary"], cancelled=0)


# --------------------------------------------------------- export cache ----

def assert_export_current(svc):
    """GET /_test/export shows the state as it is now: the same bytes twice, the
    bytes a fresh build gives (in-process), and a separate service that imports
    them shows the same day."""
    raw = export_doc(svc)
    assert export_doc(svc) == raw
    if svc.t.name == "inproc":
        from app import contract as C
        assert raw == C.build_export(json.loads(json.dumps(svc.t.app._payload())))
    other = Svc(InProc(None))
    status, out = other.raw("POST", "/_test/import", raw)
    assert status == 204, out
    assert full_view(other) == full_view(svc)
    return raw


def test_export_follows_every_change(svc):
    svc.reset(SEED2)
    seen = [assert_export_current(svc)]

    def changed():
        raw = assert_export_current(svc)
        assert raw != seen[-1]
        seen.append(raw)

    def same():
        assert export_doc(svc) == seen[-1]

    key = new_key()
    status, body = svc.order(at=100, key=key)
    assert status == 201, body
    changed()
    oid = body["order"]["order_id"]
    assert svc.order(at=100, key=key)[0] == 201                         # a repeat
    same()
    assert err(svc.order(at=100, key=key, price=9000)[1]) == "idempotency_key_reuse"
    same()
    assert svc.order(at=100, price=5)[0] == 422
    assert svc.order(at=100, token="nope")[0] == 401
    assert svc.order(at=100, token=OPS)[0] == 403
    for path in ("/summary", "/couriers", "/orders", "/ledger", "/orders/" + oid,
                 "/summary?as_of=50", "/couriers/k1"):
        assert svc.get(path)[0] == 200
    assert svc.raw("GET", "/console")[0] == 200
    same()
    assert svc.tick(160)[0] == 200
    changed()
    assert err(svc.tick(150)[1]) == "stale_time"                         # a stored refusal
    changed()
    assert err(svc.report("k1", "picked_up", "zzz", 160)[1]) == "wrong_order"
    changed()
    # orders, reports and ticks of a short day, with the export checked after each
    fleet = Fleet(SEED2)
    fleet.adopt(svc)
    plan = [(200 + 40 * i, (U1, U2)[i % 2], {"restaurant_id": ("r1", "r2")[i % 2],
                                            "dropoff": {"x": 20 + i, "y": 30}, "price": 6000})
            for i in range(6)]
    sim = Sim(svc, fleet, {c["courier_id"]: c["token"] for c in SEED2["couriers"]}, plan,
              ticks=range(180, 3600, 600), on_response=lambda at: changed())
    for cid, r in fleet.route.items():
        if r:   # left idle when its first order was dispatched
            sim.leave(cid, fleet.orders[r[0]["order_id"]]["dispatched_at"])
    sim.run()
    assert sum(fleet.count.values()) >= 1
    # stage 4: cancellations, two-restaurant orders, undone reports, a courier going offline
    tokens2 = {c["courier_id"]: c["token"] for c in SEED2["couriers"]}
    t0 = fleet.max_at + 60
    # every third order is scheduled far ahead: placed (cancellable) until its window opens
    plan4 = [(t0 + 40 * i, (U1, U2)[i % 2],
              dict({"restaurant_id": ("r1", "r2")[i % 2], "dropoff": {"x": 25 + i, "y": 30},
                    "price": 7000}, **({"second_restaurant_id": "r1"} if i % 2 else {}),
                   **({"scheduled_for": t0 + 40 * i + 6000} if i % 3 == 0 else {})))
             for i in range(9)]
    sim4 = Sim(svc, fleet, tokens2, plan4, ticks=range(t0, t0 + 4 * 3600, 600),
               on_response=lambda at: changed(), cancels=(random.Random(1), 0.5, 200),
               undos=(random.Random(2), 0.5), offline={"k3": t0 + 900})
    sim4.run()
    ev = fleet.events
    assert ev["cancel"] and ev["undo"] and ev["offline"] and ev["second_pickup"], ev
    # stored stage-4 refusals change the export too
    done = fleet.ledger[-1]
    owner = U1 if fleet.orders[done]["customer_id"] == "u1" else U2
    assert err(svc.cancel(done, fleet.max_at, token=owner)[1]) == "too_late"
    changed()
    assert err(svc.report("k3", "offline", None, fleet.max_at)[1]) == "wrong_state"
    changed()
    assert err(svc.report("k3", "undo", done, fleet.max_at)[1]) == "wrong_state"
    changed()
    # an import replaces the state; the export is then that state
    earlier = seen[3]
    status, out = svc.raw("POST", "/_test/import", earlier)
    assert status == 204, out
    assert assert_export_current(svc) == earlier
    seen.append(earlier)
    svc.reset(SEED2)
    changed()
    if svc.t.name == "inproc" or CONTAINER:
        svc.order(at=10)
        changed()
        svc.t.restart()
        same()


def burst(calls):
    """Start the zero-argument callables together; (result, seconds) in input order."""
    barrier = threading.Barrier(len(calls))

    def run(f):
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        t0 = time.perf_counter()
        r = f()
        return r, time.perf_counter() - t0

    with ThreadPoolExecutor(max_workers=len(calls)) as ex:
        return list(ex.map(run, calls))


def test_ten_exports_and_forty_reads_in_flight(svc):
    """Reviwer's stage-1 pattern: 10 exports + 40 list reads in flight, from a
    cold export cache. DISPATCH_HEAVY=1 plays a full-size day first (300
    restaurants, 200 couriers, 5,000 orders) and holds each request to 1 s."""
    if HEAVY:
        seed, plan, tokens = make_day(99, restaurants=300, couriers=200, customers=120,
                                      orders=5000, span=12 * 3600, area=200)
        ticks, every = range(60, 13 * 3600, 60), 0
    else:
        seed, plan, tokens = make_day(13, restaurants=10, couriers=8, customers=6,
                                      orders=150, span=3 * 3600, area=60)
        ticks, every = range(60, 4 * 3600, 60), 25
    svc.reset(seed)
    fleet = Fleet(seed)
    sim = Sim(svc, fleet, tokens, plan, ticks=ticks, verify_every=every)
    t0 = time.perf_counter()
    sim.run()
    played = time.perf_counter() - t0
    fleet.verify(svc)
    assert svc.tick(sim.now + 60)[0] == 200          # the export cache is cold now
    res = burst([lambda: svc.raw("GET", "/_test/export")] * 10 +
                [lambda: svc.raw("GET", "/orders?limit=200", token=OPS)] * 40)
    exports = {r[1] for r, _ in res[:10]}
    assert all(r[0] == 200 for r, _ in res) and len(exports) == 1
    assert exports == {export_doc(svc)}
    slowest = max(s for _, s in res)
    sys.stderr.write("\n[burst] %s: %d orders accepted, %d responses played in %.1f s; "
                     "export %d bytes; slowest of 10 exports + 40 reads %.3f s\n"
                     % (svc.t.name, len(fleet.orders), sim.responses, played,
                        len(next(iter(exports))), slowest))
    if HEAVY:
        assert slowest <= 1.0


# ---------------------------------------------------------------- console ----

def test_console_page_is_served_self_contained(svc):
    status, out = svc.raw("GET", "/console")              # no token needed
    assert status == 200
    html = out.decode("utf-8")
    for tid in ("console-token", "console-open", "console-refresh", "console-error",
                "orders-status"):
        assert html.count('data-testid="%s"' % tid) == 1, tid
    assert re.findall(r'<option value="([^"]*)"', html) == ["", "placed", "dispatched",
                                                            "picked_up", "delivered", "cancelled"]
    refs = re.findall(r'\b(?:src|href|action)\s*=\s*["\']([^"\']*)', html)
    assert all(r.startswith("data:") for r in refs), refs
    assert not re.search(r"https?:|@import|url\(", html, re.I)
    assert svc.raw("GET", "/console?x=1")[0] == 200
    status, out = svc.raw("POST", "/console", b"{}")
    assert (status, err(json.loads(out))) == (405, "method_not_allowed")
    if svc.t.name == "inproc":
        _, headers, _ = svc.t.app.handle("GET", "/console", {}, b"")
        assert headers["Content-Type"].startswith("text/html")
        assert "default-src 'none'" in headers["Content-Security-Policy"]
