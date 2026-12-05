"""Request contract for the Dispatch HTTP service (stage 4).

Everything here is pure: JSON parsing, body and query validation, the caller
permission table and the signing of exported state documents. The HTTP layer
(server.py) calls these in the order the spec fixes (§4): token, permission,
path ids, body, repeated key, stale_time, state.
"""

import hashlib
import hmac
import json
import re

ORDER_STATUSES = ("placed", "dispatched", "picked_up", "delivered", "cancelled")
# Stop reports carry an order_id; `offline` (stage 4) must not; `undo` (stage 4) must.
STOP_EVENTS = ("picked_up", "second_picked_up", "delivered")
REPORT_EVENTS = STOP_EVENTS + ("offline", "undo")
COORD_MAX = 399
PRICE_MIN = 1000
PRICE_MAX = 100000
LIMIT_MIN = 1
LIMIT_MAX = 200
LIMIT_DEFAULT = 50
KEY_MAX = 200
CAPACITY_MIN = 1
CAPACITY_MAX = 4
CAPACITY_DEFAULT = 1
RATE_MIN = 5            # seconds_per_block of a traffic entry (stage 3)
RATE_MAX = 120
DEFAULT_RATE = 20       # without traffic a block takes 20 s all day


def default_traffic():
    return [{"from": 0, "seconds_per_block": DEFAULT_RATE}]


# Constant signing keys: export documents are only meant to round-trip through
# this service, so a fixed key is enough to reject documents it did not produce.
EXPORT_FORMAT = "dispatch-state-export/stage-4/v1"
_EXPORT_KEY = b"dispatch-stage-4/export-signing-key/efc68b44e210f01a"
# Documents exported by the frozen services of earlier stages (stage-1/, stage-2/ and
# stage-3/app/contract.py) are accepted for the upgrade: same document shape,
# each stage's marker under that stage's key only.
STAGE3_EXPORT_FORMAT = "dispatch-state-export/stage-3/v1"
_STAGE3_EXPORT_KEY = b"dispatch-stage-3/export-signing-key/5e08b1d2f7a94c36"
STAGE2_EXPORT_FORMAT = "dispatch-state-export/stage-2/v1"
_STAGE2_EXPORT_KEY = b"dispatch-stage-2/export-signing-key/c41d7e93a05b8f26"
STAGE1_EXPORT_FORMAT = "dispatch-state-export/stage-1/v1"
_STAGE1_EXPORT_KEY = b"dispatch-stage-1/export-signing-key/7f3a9c0e5b2d4861"
_EXPORT_KEYS = {EXPORT_FORMAT: _EXPORT_KEY, STAGE3_EXPORT_FORMAT: _STAGE3_EXPORT_KEY,
                STAGE2_EXPORT_FORMAT: _STAGE2_EXPORT_KEY, STAGE1_EXPORT_FORMAT: _STAGE1_EXPORT_KEY}


class ValidationError(Exception):
    """A request that fails validation: 422 validation_failed."""


# ---------------------------------------------------------------- JSON ------

def _reject_constant(name):
    raise ValueError("non-standard JSON constant %s" % name)


def _no_duplicate_keys(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate key %r" % k)
        obj[k] = v
    return obj


def parse_json(body_bytes):
    """Parse a request body strictly: UTF-8, standard JSON, no duplicate keys."""
    if not body_bytes:
        raise ValidationError("request body is empty")
    try:
        text = body_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise ValidationError("request body is not UTF-8")
    try:
        return json.loads(text, parse_constant=_reject_constant,
                          object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError) as exc:
        raise ValidationError("request body is not valid JSON: %s" % exc)


def canonical(obj):
    """Canonical JSON text: sorted keys, compact, ASCII. Used for body
    comparison of repeated keys and for the export signature."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def body_digest(obj):
    return hashlib.sha256(canonical(obj).encode("ascii")).hexdigest()


def dumps(obj):
    """Response serialisation (compact, insertion order)."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# ------------------------------------------------------------ primitives ----

def _is_int(v):
    return type(v) is int  # bool and float are not integers


def _object(v, where, fields, optional=()):
    """A JSON object with exactly `fields`, plus any of `optional`."""
    if type(v) is not dict:
        raise ValidationError("%s must be a JSON object" % where)
    for k in v:
        if k not in fields and k not in optional:
            raise ValidationError("%s has an unknown field %r" % (where, k))
    for k in fields:
        if k not in v:
            raise ValidationError("%s is missing the field %r" % (where, k))
    return v


def _string(v, where, allow_empty=False):
    if type(v) is not str:
        raise ValidationError("%s must be a string" % where)
    if not allow_empty and v == "":
        raise ValidationError("%s must not be empty" % where)
    return v


def _int_range(v, where, lo=None, hi=None):
    if not _is_int(v):
        raise ValidationError("%s must be an integer" % where)
    if lo is not None and v < lo:
        raise ValidationError("%s must be at least %d" % (where, lo))
    if hi is not None and v > hi:
        raise ValidationError("%s must be at most %d" % (where, hi))
    return v


def _location(v, where):
    _object(v, where, ("x", "y"))
    _int_range(v["x"], where + ".x", 0, COORD_MAX)
    _int_range(v["y"], where + ".y", 0, COORD_MAX)
    return {"x": v["x"], "y": v["y"]}


def _at(v):
    return _int_range(v, "at", 0)


# ----------------------------------------------------------------- reset ----

def _traffic(v):
    """Stage 3: a non-empty list of {"from", "seconds_per_block"}; the first from is 0, from
    rises strictly, seconds_per_block is 5..120."""
    if type(v) is not list or not v:
        raise ValidationError("traffic must be a non-empty list")
    out = []
    for i, e in enumerate(v):
        where = "traffic[%d]" % i
        _object(e, where, ("from", "seconds_per_block"))
        start = _int_range(e["from"], where + ".from", 0)
        if i == 0 and start != 0:
            raise ValidationError("traffic[0].from must be 0")
        if i > 0 and start <= out[-1]["from"]:
            raise ValidationError("%s.from must be greater than the previous entry's" % where)
        rate = _int_range(e["seconds_per_block"], where + ".seconds_per_block", RATE_MIN, RATE_MAX)
        out.append({"from": start, "seconds_per_block": rate})
    return out


def _shift(v, where):
    """Stage 3: {"start", "end"}, integers with 0 <= start < end."""
    _object(v, where, ("start", "end"))
    start = _int_range(v["start"], where + ".start", 0)
    end = _int_range(v["end"], where + ".end", 0)
    if not start < end:
        raise ValidationError("%s.start must be lower than its end" % where)
    return {"start": start, "end": end}


def validate_reset(body):
    """Validate a /_test/reset body and return a clean copy of it (the seed). The clean seed
    always carries traffic (default: 20 s per block all day) and every courier's capacity
    (default 1) and shift (default None: on shift all day)."""
    _object(body, "body", ("restaurants", "couriers", "customers", "ops_token"), ("traffic",))
    for name in ("restaurants", "couriers", "customers"):
        if type(body[name]) is not list:
            raise ValidationError("%s must be a list" % name)
    tokens = set()

    def token(v, where):
        _string(v, where)
        if v in tokens:
            raise ValidationError("%s repeats a token" % where)
        tokens.add(v)
        return v

    restaurants, seen = [], set()
    for i, r in enumerate(body["restaurants"]):
        where = "restaurants[%d]" % i
        _object(r, where, ("restaurant_id", "location", "prep_seconds"))
        rid = _string(r["restaurant_id"], where + ".restaurant_id")
        if rid in seen:
            raise ValidationError("%s repeats restaurant_id %r" % (where, rid))
        seen.add(rid)
        restaurants.append({
            "restaurant_id": rid,
            "location": _location(r["location"], where + ".location"),
            "prep_seconds": _int_range(r["prep_seconds"], where + ".prep_seconds", 0),
        })

    couriers, seen = [], set()
    for i, c in enumerate(body["couriers"]):
        where = "couriers[%d]" % i
        _object(c, where, ("courier_id", "location", "token"), ("capacity", "shift"))
        cid = _string(c["courier_id"], where + ".courier_id")
        if cid in seen:
            raise ValidationError("%s repeats courier_id %r" % (where, cid))
        seen.add(cid)
        couriers.append({
            "courier_id": cid,
            "location": _location(c["location"], where + ".location"),
            "token": token(c["token"], where + ".token"),
            # A courier without capacity has capacity 1; the clean seed always carries it.
            "capacity": _int_range(c["capacity"], where + ".capacity",
                                   CAPACITY_MIN, CAPACITY_MAX)
                        if "capacity" in c else CAPACITY_DEFAULT,
            # A courier without a shift is on shift all day (None).
            "shift": _shift(c["shift"], where + ".shift") if "shift" in c else None,
        })

    customers, seen = [], set()
    for i, u in enumerate(body["customers"]):
        where = "customers[%d]" % i
        _object(u, where, ("customer_id", "token"))
        uid = _string(u["customer_id"], where + ".customer_id")
        if uid in seen:
            raise ValidationError("%s repeats customer_id %r" % (where, uid))
        seen.add(uid)
        customers.append({"customer_id": uid, "token": token(u["token"], where + ".token")})

    ops = token(body["ops_token"], "ops_token")
    traffic = _traffic(body["traffic"]) if "traffic" in body else default_traffic()
    return {"restaurants": restaurants, "couriers": couriers,
            "customers": customers, "ops_token": ops, "traffic": traffic}


def validate_stored_seed(seed):
    """The seed of an export document, from this stage or an earlier one, checked and brought
    to the current shape by validate_reset: an earlier stage's seed has no traffic (20 s per
    block all day), no shifts and, from stage 1, no capacity (1). A clean stage-3 or stage-4
    seed stores a courier without a shift as "shift": null, which a reset body cannot carry."""
    if type(seed) is dict and type(seed.get("couriers")) is list:
        couriers = []
        for c in seed["couriers"]:
            if type(c) is dict and "shift" in c and c["shift"] is None:
                c = dict(c)
                del c["shift"]
            couriers.append(c)
        seed = dict(seed, couriers=couriers)
    return validate_reset(seed)


# ------------------------------------------------------------- mutations ----

def validate_order(body, prep_seconds):
    """POST /orders. prep_seconds: {restaurant_id: prep_seconds} of the known restaurants.
    `scheduled_for` (stage 3) is optional; when present it is an integer no earlier than
    at + the first restaurant's prep_seconds. `second_restaurant_id` (stage 4, L6) is optional;
    when present it is a string naming a known restaurant other than restaurant_id. Returns the
    call with scheduled_for and second_restaurant_id (None when absent)."""
    _object(body, "body", ("restaurant_id", "dropoff", "price", "at"),
            ("scheduled_for", "second_restaurant_id"))
    rid = _string(body["restaurant_id"], "restaurant_id", allow_empty=True)
    dropoff = _location(body["dropoff"], "dropoff")
    price = _int_range(body["price"], "price", PRICE_MIN, PRICE_MAX)
    at = _at(body["at"])
    scheduled_for = None
    if "scheduled_for" in body:
        scheduled_for = _int_range(body["scheduled_for"], "scheduled_for")
    second = None
    if "second_restaurant_id" in body:
        second = _string(body["second_restaurant_id"], "second_restaurant_id", allow_empty=True)
    if rid not in prep_seconds:
        raise ValidationError("restaurant_id %r is not a known restaurant" % rid)
    if second is not None:
        if second not in prep_seconds:
            raise ValidationError("second_restaurant_id %r is not a known restaurant" % second)
        if second == rid:
            raise ValidationError("second_restaurant_id must differ from restaurant_id")
    if scheduled_for is not None and scheduled_for < at + prep_seconds[rid]:
        raise ValidationError("scheduled_for must be at least at + the restaurant's prep_seconds (%d)"
                              % (at + prep_seconds[rid]))
    return {"restaurant_id": rid, "dropoff": dropoff, "price": price, "at": at,
            "scheduled_for": scheduled_for, "second_restaurant_id": second}


def validate_report(body):
    """A courier's report. Stop events (picked_up, second_picked_up, delivered) and `undo` need
    an order_id; `offline` must not carry one (L3, L4). Returns order_id None for offline."""
    _object(body, "body", ("event", "at"), ("order_id",))
    event = _string(body["event"], "event", allow_empty=True)
    if event not in REPORT_EVENTS:
        raise ValidationError("event must be one of %s" % ", ".join(REPORT_EVENTS))
    if event == "offline":
        if "order_id" in body:
            raise ValidationError("an offline report has no order_id")
        order_id = None
    else:
        if "order_id" not in body:
            raise ValidationError("body is missing the field 'order_id'")
        order_id = _string(body["order_id"], "order_id", allow_empty=True)
    at = _at(body["at"])
    return {"event": event, "order_id": order_id, "at": at}


def validate_cancel(body):
    """POST /orders/{id}/cancel (stage 4, L1): exactly {"at"}."""
    _object(body, "body", ("at",))
    return {"at": _at(body["at"])}


def validate_tick(body):
    _object(body, "body", ("at",))
    return {"at": _at(body["at"])}


def validate_idempotency_key(value):
    if value is None:
        raise ValidationError("the Idempotency-Key header is required")
    if not (1 <= len(value) <= KEY_MAX):
        raise ValidationError("the Idempotency-Key header must be 1 to %d characters" % KEY_MAX)
    return value


# ----------------------------------------------------------------- query ----

_INT_RE = re.compile(r"-?[0-9]{1,12}")


def parse_query_single(query, allowed):
    """Return {name: value} for the allowed names. A repeated allowed
    parameter is a validation failure; other parameters are ignored."""
    from urllib.parse import parse_qsl
    out = {}
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=False,
                          encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, ValueError):
        raise ValidationError("query string is not valid")
    for k, v in pairs:
        if k not in allowed:
            continue
        if k in out:
            raise ValidationError("query parameter %r is repeated" % k)
        out[k] = v
    return out


def validate_limit(raw):
    if raw is None:
        return LIMIT_DEFAULT
    if not _INT_RE.fullmatch(raw):
        raise ValidationError("limit must be an integer")
    n = int(raw)
    if not (LIMIT_MIN <= n <= LIMIT_MAX):
        raise ValidationError("limit must be %d to %d" % (LIMIT_MIN, LIMIT_MAX))
    return n


_AS_OF_RE = re.compile(r"[0-9]{1,12}")


def validate_as_of(raw, max_at):
    """`as_of`: absent (None), or a time of the day, a decimal integer from 0 to
    the highest accepted `at`. Anything else is a validation failure."""
    if raw is None:
        return None
    if not _AS_OF_RE.fullmatch(raw):
        raise ValidationError("as_of must be a decimal integer")
    n = int(raw)
    if n > max_at:
        raise ValidationError("as_of must be from 0 to the highest accepted at (%d)" % max_at)
    return n


def validate_status(raw):
    if raw is None:
        return None
    if raw not in ORDER_STATUSES:
        raise ValidationError("status must be one of %s" % ", ".join(ORDER_STATUSES))
    return raw


# --------------------------------------------------------------- callers ----

def caller_scope(caller):
    """Idempotency keys are scoped to the caller (§10)."""
    kind, ident = caller
    return kind if ident is None else "%s:%s" % (kind, ident)


def token_table(seed):
    table = {}
    if seed is None:
        return table
    for c in seed["couriers"]:
        table[c["token"]] = ("courier", c["courier_id"])
    for u in seed["customers"]:
        table[u["token"]] = ("customer", u["customer_id"])
    table[seed["ops_token"]] = ("ops", None)
    return table


def bearer_token(value):
    if value is None:
        return None
    parts = value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip()


# ---------------------------------------------------------------- export ----

def sign_payload(canonical_payload_text, fmt=EXPORT_FORMAT):
    return hmac.new(_EXPORT_KEYS[fmt], canonical_payload_text.encode("ascii"),
                    hashlib.sha256).hexdigest()


def build_export(payload):
    """Serialise an export document: {"format", "mac", "payload"}."""
    text = canonical(payload)
    return ('{"format":%s,"mac":"%s","payload":%s}'
            % (json.dumps(EXPORT_FORMAT), sign_payload(text), text)).encode("ascii")


def open_export(doc):
    """Check an import document's marker and signature.

    Returns (format, payload); the format is EXPORT_FORMAT (this service),
    STAGE3_EXPORT_FORMAT, STAGE2_EXPORT_FORMAT or STAGE1_EXPORT_FORMAT (the frozen
    services of the earlier stages), each checked under its own key only."""
    _object(doc, "body", ("format", "mac", "payload"))
    fmt = doc["format"]
    if type(fmt) is not str or fmt not in _EXPORT_KEYS:
        raise ValidationError("not a document exported by this service")
    mac = doc["mac"]
    if type(mac) is not str or type(doc["payload"]) is not dict:
        raise ValidationError("not a document exported by this service")
    expected = sign_payload(canonical(doc["payload"]), fmt)
    if not hmac.compare_digest(mac, expected):
        raise ValidationError("document signature does not match its content")
    return fmt, doc["payload"]
