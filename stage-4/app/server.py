"""HTTP service for Dispatch stage 4.

App.handle(method, path_with_query, headers, body_bytes) -> (status, headers, body)
is the whole request pipeline; the socket server below only moves bytes. Build an
App with data_dir=None for an in-process instance without persistence.

Every request that reads or changes state runs under one lock, in the order §4
fixes: token, permission, path ids, body or query, repeated key (§10), stale_time
and state (both decided by the engine). A response produced after the repeated-key
check is journalled (fdatasync) before it is returned, so it survives kill -9.

GET /console serves the operations page (console.html) without a token; the page
reads the day through the API with the token typed into it.
"""

import json
import os
import signal
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from . import contract as C
from .contract import ValidationError
from .engine import Engine
from .store import Store

JSON_HEADERS = {"Content-Type": "application/json"}
SNAPSHOT_EVERY = 250          # successful mutations between engine snapshots
MAX_BODY = 512 * 1024 * 1024  # import documents of a full day are tens of MB

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "console.html"), "rb") as _f:
    CONSOLE_PAGE = _f.read()
CONSOLE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    # The page is self-contained: inline style and script, API calls to this host only.
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; "
                                "script-src 'unsafe-inline'; connect-src 'self'; "
                                "img-src data:; base-uri 'none'; form-action 'none'; "
                                "frame-ancestors 'none'"),
}


def _response(status, obj):
    return status, JSON_HEADERS, C.dumps(obj)


def _error(status, code, message):
    return _response(status, {"error": {"code": code, "message": message}})


def _log(msg):
    sys.stderr.write("dispatch: %s\n" % msg)
    sys.stderr.flush()


# Routes: path segments -> (route name, allowed methods)
def _route(path):
    if not path.startswith("/"):
        return None
    parts = path[1:].split("/")
    try:
        parts = [unquote(p, errors="strict") for p in parts]
    except UnicodeDecodeError:
        return None
    if any(p == "" for p in parts):
        return None
    n = len(parts)
    head = parts[0]
    if head == "orders":
        if n == 1:
            return "orders", ("GET", "POST"), None
        if n == 2:
            return "order", ("GET",), parts[1]
        if n == 3 and parts[2] == "cancel":
            return "cancel", ("POST",), parts[1]
    elif head == "couriers":
        if n == 1:
            return "couriers", ("GET",), None
        if n == 2:
            return "courier", ("GET",), parts[1]
        if n == 3 and parts[2] == "reports":
            return "reports", ("POST",), parts[1]
    elif n == 1 and head == "ticks":
        return "ticks", ("POST",), None
    elif n == 1 and head == "ledger":
        return "ledger", ("GET",), None
    elif n == 1 and head == "summary":
        return "summary", ("GET",), None
    return None


def _allowed(route, method, caller, path_id):
    kind, ident = caller
    if route == "orders":
        return kind == ("customer" if method == "POST" else "ops")
    if route == "order":
        return kind in ("customer", "ops")
    if route == "cancel":
        return kind == "customer"   # L1: ops and courier tokens are 403
    if route == "courier":
        return kind == "ops" or (kind == "courier" and ident == path_id)
    if route == "reports":
        return kind == "courier" and ident == path_id
    return kind == "ops"  # couriers, ticks, ledger, summary


class App:
    def __init__(self, data_dir=None, recover=True):
        self.lock = threading.Lock()
        self.ready = False
        self.store = Store(data_dir) if data_dir else None
        self.replay_mismatches = 0
        # Export cache: `version` changes with every change of the exported state
        # (seed, engine, idempotency records); an export at an unchanged version
        # returns the bytes already built.
        self.version = 0
        self._export_cache = None  # (version, document bytes)
        self._set_state(None, None, {})
        if recover:
            self.recover()

    # ----------------------------------------------------------- state ----

    def _set_state(self, seed, engine, idem):
        self.seed = seed
        self.engine = engine
        self.idem = idem  # (scope, key) -> (path, digest, status, body_bytes)
        self.tokens = C.token_table(seed)
        self.prep_seconds = {r["restaurant_id"]: r["prep_seconds"]
                             for r in seed["restaurants"]} if seed else {}
        self.since_snapshot = 0
        self._changed()

    def _changed(self):
        self.version += 1
        self._export_cache = None

    def recover(self):
        with self.lock:
            if self.store is not None:
                loaded = self.store.load()
                if loaded is not None:
                    self._rebuild(*loaded)
            self.ready = True

    def _rebuild(self, base, snap, entries):
        seed = base["seed"]
        idem = {}
        for scope, key, path, digest, status, text in base["idem"]:
            idem[(scope, key)] = (path, digest, status, text.encode("utf-8"))
        engine = None
        start = 0
        if seed is not None:
            if snap is not None:
                engine = Engine.from_state(snap["engine"])
                start = snap["seq"]
            elif base["engine"] is not None:
                engine = Engine.from_state(base["engine"])
            else:
                engine = Engine(json.loads(json.dumps(seed)))
        replayed = 0
        for e in entries:
            idem[(e["c"], e["k"])] = (e["p"], e["h"], e["st"], e["r"].encode("utf-8"))
            if e["s"] > start and e["st"] in (200, 201):
                status, body = self._apply(engine, e["op"], e["a"])
                replayed += 1
                if status != e["st"] or C.dumps(body).decode("utf-8") != e["r"]:
                    self.replay_mismatches += 1
                    _log("replay mismatch at journal entry %d" % e["s"])
        self._set_state(seed, engine, idem)
        self.since_snapshot = replayed
        if self.store is not None and engine is not None and replayed > 0:
            self.store.snapshot_sync(self.store.seq, self._engine_state_bytes())
            self.since_snapshot = 0
        _log("recovered: %d journal entries, %d replayed" % (len(entries), replayed))

    @staticmethod
    def _apply(engine, op, a):
        if op == "order":
            return engine.place_order(a["customer_id"], a["restaurant_id"],
                                      a["dropoff"], a["price"], a["at"],
                                      scheduled_for=a.get("scheduled_for"),
                                      second_restaurant_id=a.get("second_restaurant_id"))
        if op == "report":
            return engine.report(a["courier_id"], a["event"], a["order_id"], a["at"])
        if op == "tick":
            return engine.tick(a["at"])
        if op == "cancel":
            return engine.cancel_order(a["order_id"], a["at"])
        raise ValueError("unknown journal op %r" % op)

    def _engine_state_bytes(self):
        return json.dumps(self.engine.to_state(), separators=(",", ":"),
                          ensure_ascii=True).encode("ascii")

    def _reload_after_failure(self):
        """An exception escaped mid-mutation: rebuild from durable state, which
        holds exactly the responses already sent."""
        if self.store is None:
            return
        try:
            self.ready = False
            self._set_state(None, None, {})
            loaded = self.store.load()
            if loaded is not None:
                self._rebuild(*loaded)
        finally:
            self.ready = True

    # ---------------------------------------------------------- handle ----

    def handle(self, method, path_with_query, headers, body_bytes):
        try:
            return self._handle(method, path_with_query, headers or {}, body_bytes or b"")
        except Exception:
            _log("internal error:\n" + traceback.format_exc())
            return _error(500, "internal_error", "internal error")

    def _handle(self, method, target, headers, body):
        path, _, query = target.partition("?")
        hdr = {}
        for k, v in headers.items():
            hdr[k.lower()] = v

        if path == "/health":
            if method != "GET":
                return _error(405, "method_not_allowed", "use GET")
            if not self.ready:
                return _error(503, "unavailable", "recovering")
            return _response(200, {"status": "ok"})
        if path == "/console":
            if method != "GET":
                return _error(405, "method_not_allowed", "use GET")
            return 200, CONSOLE_HEADERS, CONSOLE_PAGE
        if not self.ready:
            return _error(503, "unavailable", "recovering")
        if path == "/_test/reset":
            if method != "POST":
                return _error(405, "method_not_allowed", "use POST")
            return self._reset(body)
        if path == "/_test/export":
            if method != "GET":
                return _error(405, "method_not_allowed", "use GET")
            return self._export()
        if path == "/_test/import":
            if method != "POST":
                return _error(405, "method_not_allowed", "use POST")
            return self._import(body)

        found = _route(path)
        if found is None:
            return _error(404, "not_found", "no such resource")
        route, methods, path_id = found
        with self.lock:
            caller = self.tokens.get(C.bearer_token(hdr.get("authorization")))
            if caller is None:
                return _error(401, "unauthenticated", "missing or unknown token")
            if method not in methods:
                return _error(405, "method_not_allowed", "method not allowed here")
            if not _allowed(route, method, caller, path_id):
                return _error(403, "forbidden", "this caller may not make this call")
            try:
                if method == "GET":
                    return self._read(route, caller, path_id, query)
                return self._mutate(route, caller, path, path_id, hdr, body)
            except ValidationError as exc:
                return _error(422, "validation_failed", str(exc))

    # ----------------------------------------------------------- reads ----

    def _read(self, route, caller, path_id, query):
        eng = self.engine
        if route == "order":
            # Order of checks (I4): path id (unknown, or another customer's: 404),
            # then as_of (422), then an order placed after as_of (404).
            owner = eng.order_owner(path_id)
            if owner is None or (caller[0] == "customer" and owner != caller[1]):
                return _error(404, "not_found", "no such order")
            as_of = C.validate_as_of(
                C.parse_query_single(query, ("as_of",)).get("as_of"), eng.max_at)
            if as_of is None:
                return _response(200, eng.get_order(path_id))
            order = eng.get_order(path_id, as_of=as_of)
            if order is None:
                return _error(404, "not_found", "no such order at as_of %d" % as_of)
            return _response(200, order)
        if route == "summary":
            as_of = C.validate_as_of(
                C.parse_query_single(query, ("as_of",)).get("as_of"), eng.max_at)
            if as_of is None:
                return _response(200, eng.summary())
            return _response(200, eng.summary(as_of=as_of))
        if route == "courier":
            courier = eng.get_courier(path_id)
            if courier is None:
                return _error(404, "not_found", "no such courier")
            return _response(200, courier)
        if route == "couriers":
            return _response(200, eng.list_couriers())
        if route == "orders":
            q = C.parse_query_single(query, ("status", "limit", "after"))
            status = C.validate_status(q.get("status"))
            limit = C.validate_limit(q.get("limit"))
            res = eng.list_orders(status, limit, q.get("after"))
            if res is None:
                raise ValidationError("after is not a known order")
            return _response(200, res)
        if route == "ledger":
            q = C.parse_query_single(query, ("limit", "after"))
            limit = C.validate_limit(q.get("limit"))
            res = eng.ledger(limit, q.get("after"))
            if res is None:
                raise ValidationError("after is not an order in the ledger")
            return _response(200, res)
        raise AssertionError("unrouted read %r" % route)

    # ------------------------------------------------------- mutations ----

    def _mutate(self, route, caller, path, path_id, hdr, body):
        if route == "cancel":
            # L1: the path id (unknown, or another customer's order: 404) comes before the
            # body and the Idempotency-Key (422).
            owner = self.engine.order_owner(path_id)
            if owner is None or owner != caller[1]:
                return _error(404, "not_found", "no such order")
        key = C.validate_idempotency_key(hdr.get("idempotency-key"))
        doc = C.parse_json(body)
        if route == "orders":
            # scheduled_for and second_restaurant_id are checked here, with the body (J4, L6):
            # before the repeated key and before stale_time, which the engine decides.
            v = C.validate_order(doc, self.prep_seconds)
            op = "order"
            args = {"customer_id": caller[1], "restaurant_id": v["restaurant_id"],
                    "dropoff": v["dropoff"], "price": v["price"], "at": v["at"],
                    "scheduled_for": v["scheduled_for"],
                    "second_restaurant_id": v["second_restaurant_id"]}
        elif route == "cancel":
            # stale_time, then too_late: decided by the engine after the repeated key (L1).
            v = C.validate_cancel(doc)
            op = "cancel"
            args = {"customer_id": caller[1], "order_id": path_id, "at": v["at"]}
        elif route == "reports":
            v = C.validate_report(doc)
            op = "report"
            args = {"courier_id": path_id, "event": v["event"],
                    "order_id": v["order_id"], "at": v["at"]}
        else:
            v = C.validate_tick(doc)
            op = "tick"
            args = {"at": v["at"]}

        scope = C.caller_scope(caller)
        digest = C.body_digest(doc)
        prior = self.idem.get((scope, key))
        if prior is not None:
            if prior[0] == path and prior[1] == digest:
                return prior[2], JSON_HEADERS, prior[3]
            return _error(409, "idempotency_key_reuse",
                          "this Idempotency-Key was used with a different request")

        # From here on the request is recorded (or the state is reloaded on failure):
        # either way the exported state changes.
        self._changed()
        args_text = json.dumps(args, separators=(",", ":"), ensure_ascii=True)
        try:
            status, resp = self._apply(self.engine, op, json.loads(args_text))
            out = C.dumps(resp)
            if self.store is not None:
                line = ('{"s":%d,"c":%s,"k":%s,"p":%s,"h":"%s","st":%d,"op":"%s","a":%s,"r":%s}\n'
                        % (self.store.seq + 1, json.dumps(scope), json.dumps(key),
                           json.dumps(path), digest, status, op, args_text,
                           json.dumps(out.decode("utf-8")))).encode("ascii")
                self.store.append(line)
        except Exception:
            _log("mutation failed, reloading durable state:\n" + traceback.format_exc())
            self._reload_after_failure()
            raise
        self.idem[(scope, key)] = (path, digest, status, out)
        if status in (200, 201) and self.store is not None:
            self.since_snapshot += 1
            if self.since_snapshot >= SNAPSHOT_EVERY:
                if self.store.snapshot_async(self.store.seq, self._engine_state_bytes()):
                    self.since_snapshot = 0
        return status, JSON_HEADERS, out

    # ------------------------------------------------------ /_test/ ----

    def _reset(self, body):
        try:
            seed = C.validate_reset(C.parse_json(body))
        except ValidationError as exc:
            return _error(422, "validation_failed", str(exc))
        engine = Engine(json.loads(json.dumps(seed)))
        base = C.canonical({"seed": seed, "engine": None, "idem": []}).encode("ascii")
        with self.lock:
            if self.store is not None:
                self.store.begin_epoch(base)
            self._set_state(seed, engine, {})
        return 204, {}, b""

    def _payload(self):
        idem = [[scope, key, rec[0], rec[1], rec[2], rec[3].decode("utf-8")]
                for (scope, key), rec in self.idem.items()]
        return {"seed": self.seed,
                "engine": self.engine.to_state() if self.engine is not None else None,
                "idem": idem}

    def _export(self):
        with self.lock:
            cached = self._export_cache
            if cached is not None and cached[0] == self.version:
                return 200, JSON_HEADERS, cached[1]
            payload = self._payload()
            try:
                doc = C.build_export(payload)
            except TypeError:  # e.g. non-string keys: normalise through JSON once
                doc = C.build_export(json.loads(json.dumps(payload)))
            self._export_cache = (self.version, doc)
        return 200, JSON_HEADERS, doc

    def _import(self, body):
        """Import a document exported by this service or by the frozen stage-1, stage-2
        or stage-3 service, each marker checked under its own key (L9). The seed of an
        earlier stage gets the defaults (validate_stored_seed: 20 s per block all day,
        no shifts); its engine state is converted by the engine (from_state accepts
        versions 1 to 4). Idempotency records are kept byte-exact, so a response
        of an earlier stage repeats exactly as it was; the body comparison (path and
        canonical-body digest) is computed the same way in every stage. The durable
        base holds the converted state, so recovery never converts again."""
        try:
            _fmt, payload = C.open_export(C.parse_json(body))
            seed, engine_state, idem = _check_payload(payload)
        except ValidationError as exc:
            return _error(422, "validation_failed", str(exc))
        engine = None
        if seed is not None:
            try:
                engine = Engine.from_state(json.loads(json.dumps(engine_state)))
            except Exception as exc:
                return _error(422, "validation_failed", "engine state rejected: %s" % exc)
        base = C.canonical({
            "seed": seed,
            "engine": engine.to_state() if engine is not None else None,
            "idem": [[scope, key, rec[0], rec[1], rec[2], rec[3].decode("utf-8")]
                     for (scope, key), rec in idem.items()],
        }).encode("ascii")
        with self.lock:
            if self.store is not None:
                self.store.begin_epoch(base)
            self._set_state(seed, engine, idem)
        return 204, {}, b""


def _check_payload(payload):
    """Structure of a signed payload (defence in depth behind the signature)."""
    if type(payload) is not dict or set(payload) != {"seed", "engine", "idem"}:
        raise ValidationError("payload has the wrong fields")
    seed = payload["seed"]
    if seed is not None:
        seed = C.validate_stored_seed(seed)
        if type(payload["engine"]) is not dict:
            raise ValidationError("payload engine state is missing")
    elif payload["engine"] is not None or payload["idem"]:
        raise ValidationError("payload without a seed carries state")
    if type(payload["idem"]) is not list:
        raise ValidationError("payload idem must be a list")
    idem = {}
    for rec in payload["idem"]:
        if (type(rec) is not list or len(rec) != 6
                or not all(type(x) is str for x in (rec[0], rec[1], rec[2], rec[3], rec[5]))
                or type(rec[4]) is not int):
            raise ValidationError("payload idem record is malformed")
        idem[(rec[0], rec[1])] = (rec[2], rec[3], rec[4], rec[5].encode("utf-8"))
    return seed, payload["engine"], idem


# ------------------------------------------------- in-process entry point ----

_default_app = None
_default_lock = threading.Lock()


def handle(method, path_with_query, headers, body_bytes):
    """Module-level request handler over a shared in-process App (persistence
    off unless main() installed a persistent one)."""
    global _default_app
    if _default_app is None:
        with _default_lock:
            if _default_app is None:
                _default_app = App(data_dir=None)
    return _default_app.handle(method, path_with_query, headers, body_bytes)


# ------------------------------------------------------------- socket ----

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    server_version = "dispatch/4"
    sys_version = ""
    timeout = 600

    def _read_body(self):
        te = self.headers.get("Transfer-Encoding")
        if te and te.lower() == "chunked":
            chunks = []
            total = 0
            while True:
                size_line = self.rfile.readline(65537)
                size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline(65537) not in (b"\r\n", b"\n", b""):
                        pass
                    break
                total += size
                if total > MAX_BODY:
                    raise ValueError("body too large")
                chunks.append(self.rfile.read(size))
                self.rfile.readline(65537)
            return b"".join(chunks)
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        n = int(length)
        if n < 0 or n > MAX_BODY:
            raise ValueError("bad Content-Length")
        return self.rfile.read(n) if n else b""

    def _serve(self):
        try:
            body = self._read_body()
        except (ValueError, OSError):
            self.close_connection = True
            status, headers, out = _error(400, "bad_request", "unreadable request body")
        else:
            status, headers, out = self.server.app.handle(self.command, self.path,
                                                          self.headers, body)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if status != 204:
            self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        if status != 204 and out:
            self.wfile.write(out)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    def log_message(self, fmt, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 512


def main():
    global _default_app

    def _exit(signum, frame):
        os._exit(0)  # every acknowledged response is already durable

    signal.signal(signal.SIGTERM, _exit)
    signal.signal(signal.SIGINT, _exit)
    port = int(os.environ.get("PORT", "8080"))
    data_dir = os.environ.get("DATA_DIR", "/data")
    app = App(data_dir=data_dir, recover=False)
    _default_app = app
    httpd = Server(("0.0.0.0", port), Handler)
    httpd.app = app
    t = threading.Thread(target=httpd.serve_forever, name="http", daemon=True)
    t.start()
    _log("listening on 0.0.0.0:%d, recovering from %s" % (port, data_dir))
    app.recover()
    _log("ready")
    t.join()


if __name__ == "__main__":
    main()
