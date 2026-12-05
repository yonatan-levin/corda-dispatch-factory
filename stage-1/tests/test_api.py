"""API tests for the Dispatch stage-1 service.

Two transports run the same tests:
  * in-process (default): app.server.App over a temporary data directory;
    a "restart" abandons the App without any shutdown and builds a new one
    from the same directory (what kill -9 leaves behind);
  * HTTP: set DISPATCH_URL=http://127.0.0.1:<port> to test a running container.
    The restart test also needs DISPATCH_CONTAINER=<container name>; it sends
    SIGKILL with `docker kill` and `docker start`s the same container.

Run: python -m pytest stage-1/tests/test_api.py
"""

import http.client
import itertools
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse

import pytest

STAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if STAGE_DIR not in sys.path:
    sys.path.insert(0, STAGE_DIR)

URL = os.environ.get("DISPATCH_URL")
CONTAINER = os.environ.get("DISPATCH_CONTAINER")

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
CTOK = {c["courier_id"]: c["token"] for c in SEED["couriers"]}
ORDER = {"restaurant_id": "r1", "dropoff": {"x": 30, "y": 18}, "price": 8400, "at": 3605}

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
        return self.post("/couriers/%s/reports" % cid,
                         {"event": event, "order_id": oid, "at": at},
                         CTOK[cid] if token is None else token, key)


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
                    "order_id": None, "delivered_count": 0}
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
                                "platform": 1660}], "has_more": False}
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
    status, body = svc.report("c1", "picked_up", "o-x", 999)
    assert (status, err(body)) == (409, "stale_time")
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
