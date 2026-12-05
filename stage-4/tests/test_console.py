"""Browser check of the operations console (GET /console), with Playwright.

Starts the service in-process on a free local port (or uses DISPATCH_URL),
plays part of a stage-4 day through the API so that couriers carry several
orders, the orders have every status (cancelled included), some couriers have
shifts or went offline and a route shows a second pickup, then drives the page in
Chromium: nothing shown before Open, bad tokens, Open, the status filter (six
options), summary-cancelled, Refresh keeping the token and the filter, and a narrow
screen. Every request the page makes must go to the service itself.

Run: python -m pytest stage-4/tests/test_console.py
Screenshots go to DISPATCH_EVIDENCE_DIR when it is set.
"""

import os
import re
import threading

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect

import test_api as T  # noqa: E402  (transports, day generator, simulator, model)

EVIDENCE = os.environ.get("DISPATCH_EVIDENCE_DIR")
DAY_PARTS = ('[data-testid^="summary-"], [data-testid="couriers"], [data-testid="orders"], '
             '[data-testid^="courier-"], [data-testid^="order-"]')


def start_server():
    from app.server import App, Handler, Server
    httpd = Server(("127.0.0.1", 0), Handler)
    httpd.app = App(data_dir=None)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, "http://127.0.0.1:%d" % httpd.server_address[1]


@pytest.fixture(scope="module")
def service():
    if T.URL:
        yield T.URL.rstrip("/")
        return
    httpd, url = start_server()
    yield url
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(scope="module")
def day(service):
    svc = T.Svc(T.Http(service))
    # stage 3: traffic, shifts for some couriers (the shift cell with and without one),
    # scheduled orders; stage 4: cancellations, couriers going offline, undone reports and
    # two-restaurant orders
    seed, plan, _ = T.make_day(21, restaurants=6, couriers=7, customers=5, orders=150,
                               span=2 * 3600, area=50, stage4=True)
    # courier ids whose string order differs from their numeric order
    for i, c in enumerate(seed["couriers"]):
        c["courier_id"] = "c%d" % (5 * i + 1)
        c["token"] = "tok-" + c["courier_id"]
    tokens = {c["courier_id"]: c["token"] for c in seed["couriers"]}
    svc.reset(seed)
    fleet = T.Fleet(seed)
    sim = T.Sim(svc, fleet, tokens, plan, ticks=range(60, 3 * 3600, 60), verify_every=0,
                **T.stage4_events(seed, 21, 2 * 3600))
    sim.run(until=4500)

    def second_pickup_shown():
        return any(s["action"] == "second_pickup" for c in svc.get("/couriers")[1]["couriers"]
                   for s in c["route"])

    def scenario():
        return second_pickup_shown() and svc.get("/orders")[1]["has_more"]

    while not scenario() and sim.heap:  # stop where a route shows a second pickup, >50 orders
        sim.run(until=sim.heap[0][0])
    assert second_pickup_shown(), "scenario: a route with a second pickup"
    assert svc.get("/orders")[1]["has_more"], "scenario: more than 50 orders"
    assert any(len(c["order_ids"]) > 1 for c in svc.get("/couriers")[1]["couriers"]) \
        or fleet.max_held > 1, "scenario: a courier carried several orders"
    shifts = [c["shift"] for c in svc.get("/couriers")[1]["couriers"]]
    assert None in shifts and any(shifts), "scenario: couriers with and without a shift"
    assert svc.get("/summary")[1]["cancelled"] > 0, "scenario: cancelled orders"
    return svc, sim, seed


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def open_page(browser, service, **context):
    ctx = browser.new_context(**({"viewport": {"width": 1280, "height": 900}} | context))
    page = ctx.new_page()
    page.seen_urls, page.errors = [], []
    page.on("request", lambda r: page.seen_urls.append(r.url))
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.on("console", lambda m: page.errors.append(m.text)
            if m.type == "error" and not m.text.startswith("Failed to load resource") else None)
    page.goto(service + "/console")
    return ctx, page


@pytest.fixture
def page(browser, service):
    ctx, page = open_page(browser, service)
    yield page
    assert all(u.startswith(service + "/") for u in page.seen_urls), page.seen_urls
    assert not page.errors, page.errors
    ctx.close()


def tid(page, t):
    return page.locator('[data-testid="%s"]' % t)


def shot(page, name, full_page=True):
    if EVIDENCE:
        os.makedirs(EVIDENCE, exist_ok=True)
        page.screenshot(path=os.path.join(EVIDENCE, name), full_page=full_page)


def no_error_shown(page):
    e = tid(page, "console-error")
    return e.count() == 0 or not e.is_visible()


def wait_rendered(page, svc, status=""):
    """Wait until the page shows the day the API gives now, with this filter."""
    at = str(svc.get("/summary")[1]["at"])
    want = ["order-" + o["order_id"] for o in
            svc.get("/orders?limit=50" + ("&status=" + status if status else ""))[1]["orders"]]
    page.wait_for_function(
        """([at, want]) => {
             const s = document.querySelector('[data-testid="summary-at"]');
             const rows = [...document.querySelectorAll('[data-testid="orders"] > *')]
               .map(e => e.getAttribute('data-testid'));
             return s && s.textContent === at && JSON.stringify(rows) === JSON.stringify(want);
           }""", arg=[at, want], timeout=10000)


def check_day(page, svc, status=""):
    """Every testid of the spec's table against the API."""
    assert no_error_shown(page)
    s = svc.get("/summary")[1]
    for f in ("at", "accepted", "delivered", "cancelled", "value"):
        assert tid(page, "summary-" + f).inner_text() == str(s[f]), f
    couriers = svc.get("/couriers")[1]["couriers"]
    rows = page.locator('[data-testid="couriers"] > *')
    assert [rows.nth(i).get_attribute("data-testid") for i in range(rows.count())] == \
        ["courier-" + c["courier_id"] for c in couriers]
    for c in couriers:
        cid = c["courier_id"]
        assert tid(page, "courier-%s-status" % cid).inner_text() == c["status"]
        assert tid(page, "courier-%s-load" % cid).inner_text() == \
            "%d/%d" % (len(c["order_ids"]), c["capacity"])
        # stage 3: "start-end", empty for a courier without a shift
        shift = "%d-%d" % (c["shift"]["start"], c["shift"]["end"]) if c["shift"] else ""
        el = tid(page, "courier-%s-shift" % cid)
        assert (el.inner_text(), el.text_content()) == (shift, shift), cid
        route = " > ".join("%s %s" % (x["action"], x["order_id"]) for x in c["route"])
        el = tid(page, "courier-%s-route" % cid)
        assert (el.inner_text(), el.text_content()) == (route, route), cid
    orders = svc.get("/orders?limit=50" + ("&status=" + status if status else ""))[1]["orders"]
    rows = page.locator('[data-testid="orders"] > *')
    assert [rows.nth(i).get_attribute("data-testid") for i in range(rows.count())] == \
        ["order-" + o["order_id"] for o in orders]
    for o in orders:
        oid = o["order_id"]
        assert tid(page, "order-%s-status" % oid).inner_text() == o["status"]
        assert tid(page, "order-%s-courier" % oid).inner_text() == (o["courier_id"] or "")
    return len(orders)


def open_with(page, token):
    tid(page, "console-token").fill(token)
    tid(page, "console-open").click()


# ------------------------------------------------------------------ tests ----

def test_nothing_is_shown_before_open(page, day):
    assert page.locator(DAY_PARTS).count() == 0
    assert no_error_shown(page)
    assert tid(page, "orders-status").locator("option").evaluate_all(
        "os => os.map(o => o.value)") == ["", "placed", "dispatched", "picked_up", "delivered",
                                          "cancelled"]
    shot(page, "console-1-not-opened.png")
    tid(page, "console-refresh").click()
    tid(page, "orders-status").select_option("delivered")
    page.wait_for_timeout(300)
    assert page.locator(DAY_PARTS).count() == 0


def test_a_token_that_is_not_the_ops_token_shows_only_the_error(page, day):
    svc, _, seed = day
    for token in ("nope", seed["customers"][0]["token"], seed["couriers"][0]["token"], ""):
        open_with(page, token)
        expect(tid(page, "console-error")).to_be_visible()
        assert tid(page, "console-error").inner_text().strip()
        assert page.locator(DAY_PARTS).count() == 0, token
    shot(page, "console-2-error.png")
    open_with(page, T.OPS)                         # then the right token opens it
    wait_rendered(page, svc)
    check_day(page, svc)


def test_open_shows_the_day_and_the_filter_chooses_orders(page, day):
    svc = day[0]
    open_with(page, T.OPS)
    wait_rendered(page, svc)
    assert check_day(page, svc) == 50
    shot(page, "console-3-opened.png")
    shown = {}
    # a route with a second pickup reads "second_pickup o4" (check_day compares every route)
    routes = " ".join(tid(page, "courier-%s-route" % c["courier_id"]).inner_text()
                      for c in svc.get("/couriers")[1]["couriers"])
    assert re.search(r"\bsecond_pickup \S+", routes), routes
    for status in ("placed", "dispatched", "picked_up", "delivered", "cancelled", ""):
        tid(page, "orders-status").select_option(status)
        wait_rendered(page, svc, status)
        shown[status] = check_day(page, svc, status)
    assert shown["delivered"] and shown["dispatched"] + shown["picked_up"] and shown["cancelled"]
    tid(page, "orders-status").select_option("cancelled")
    wait_rendered(page, svc, "cancelled")
    shot(page, "console-4-cancelled.png")
    tid(page, "orders-status").select_option("picked_up")
    wait_rendered(page, svc, "picked_up")
    shot(page, "console-4-filtered.png")


def test_refresh_keeps_the_token_and_the_filter(page, day):
    svc, sim, _ = day
    open_with(page, T.OPS)
    wait_rendered(page, svc)
    tid(page, "orders-status").select_option("delivered")
    wait_rendered(page, svc, "delivered")
    before = svc.get("/summary")[1]
    sim.run(until=sim.now + 900)                   # the day moves on
    assert svc.get("/summary")[1] != before
    tid(page, "console-refresh").click()
    wait_rendered(page, svc, "delivered")
    assert tid(page, "console-token").input_value() == T.OPS
    assert tid(page, "orders-status").input_value() == "delivered"
    check_day(page, svc, "delivered")
    # a refresh with a wrong token shows the error and no part of the day
    tid(page, "console-token").fill("nope")
    tid(page, "console-refresh").click()
    expect(tid(page, "console-error")).to_be_visible()
    assert page.locator(DAY_PARTS).count() == 0
    tid(page, "console-token").fill(T.OPS)
    tid(page, "console-refresh").click()
    wait_rendered(page, svc, "delivered")
    check_day(page, svc, "delivered")
    # an Open with a customer's token after a success: the error, and nothing of the day
    open_with(page, "tok-" + svc.get("/orders")[1]["orders"][0]["customer_id"])
    expect(tid(page, "console-error")).to_be_visible()
    assert page.locator(DAY_PARTS).count() == 0
    open_with(page, T.OPS)                        # the next success hides the error
    wait_rendered(page, svc, "delivered")
    check_day(page, svc, "delivered")


@pytest.mark.skipif(bool(T.URL), reason="needs a second, empty service")
def test_a_day_without_orders_reads_clearly(browser):
    """Empty lists: idle couriers with empty routes and no orders of any status."""
    httpd, url = start_server()
    try:
        svc = T.Svc(T.Http(url))
        svc.reset(T.SEED2)
        ctx, page = open_page(browser, url)
        open_with(page, T.OPS)
        wait_rendered(page, svc)
        check_day(page, svc)
        for c in T.SEED2["couriers"]:
            assert tid(page, "courier-%s-route" % c["courier_id"]).text_content() == ""
        expect(page.get_by_text("No orders yet.")).to_be_visible()
        shot(page, "console-5-empty-day.png")
        assert tid(page, "summary-cancelled").inner_text() == "0"
        for status in ("placed", "dispatched", "picked_up", "delivered", "cancelled"):
            tid(page, "orders-status").select_option(status)
            wait_rendered(page, svc, status)
            assert page.locator('[data-testid="orders"] > *').count() == 0
            expect(page.get_by_text("No %s orders." % status.replace("_", " "))).to_be_visible()
        assert all(u.startswith(url + "/") for u in page.seen_urls), page.seen_urls
        assert not page.errors, page.errors
        ctx.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.skipif(bool(T.URL), reason="needs a second service")
def test_a_negative_value_is_a_plain_integer(browser):
    httpd, url = start_server()
    try:
        svc = T.Svc(T.Http(url))
        svc.reset(T.SEED_ONE)
        status, body = svc.order(at=0)             # price 8400, promised_by 2020
        assert status == 201, body
        assert svc.tick(2020 + 1801)[0] == 200     # undelivered past its promise: -4200
        assert svc.get("/summary")[1]["value"] == -4200
        ctx, page = open_page(browser, url)
        open_with(page, T.OPS)
        wait_rendered(page, svc)
        check_day(page, svc)
        assert tid(page, "summary-value").inner_text() == "-4200"
        assert not page.errors, page.errors
        ctx.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_narrow_screen(browser, service, day):
    svc = day[0]
    ctx, page = open_page(browser, service, viewport={"width": 390, "height": 844},
                          device_scale_factor=2, is_mobile=True, has_touch=True)
    try:
        open_with(page, T.OPS)
        wait_rendered(page, svc)
        check_day(page, svc)
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        shot(page, "console-6-narrow.png")
        shot(page, "console-6-narrow-screen1.png", full_page=False)
        page.locator('[data-testid="orders"]').scroll_into_view_if_needed()
        shot(page, "console-6-narrow-orders.png", full_page=False)
        assert all(u.startswith(service + "/") for u in page.seen_urls), page.seen_urls
        assert not page.errors, page.errors
    finally:
        ctx.close()
