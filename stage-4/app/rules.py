"""Pure arithmetic of the spec: the map (stage-1 §3) with stage 3's traffic, the split (§9 with
stage 2's shared travel) and the value table (§9).

Every function takes and returns exact integers. Prices are positive (§6: 1,000..100,000), so
Python's floor division is the spec's floor.
"""

from bisect import bisect_right

# Seconds a block takes when the reset body carries no traffic table (§3; stage 3 "Traffic").
SECONDS_PER_BLOCK = 20
DEFAULT_TRAFFIC = ({"from": 0, "seconds_per_block": SECONDS_PER_BLOCK},)
RATE_MIN = 5
RATE_MAX = 120
# Slack added to the promise after the direct ride (§6).
PROMISE_SLACK = 900
# Lateness beyond which an order is worth minus half its price (§9).
LATE_LIMIT = 1800
# The courier's part: a base plus its share of 10 agorot per block travelled (§9, stage 2).
COURIER_BASE = 600
PAY_PER_BLOCK = 10


def blocks(a, b):
    """Manhattan distance in blocks between two {"x", "y"} locations."""
    return abs(a["x"] - b["x"]) + abs(a["y"] - b["y"])


def travel_seconds(a, b, seconds_per_block=SECONDS_PER_BLOCK):
    """Stage 3: travel_seconds(a, b, t) = rate(t) × blocks(a, b); pass rate(t) of the moment the
    courier leaves a. The default is §3's 20 s a block."""
    return seconds_per_block * blocks(a, b)


class Traffic:
    """The reset body's traffic table (J1): rate(t) is the seconds_per_block of the last entry
    whose from is at most t.

    floor_rate(t) is the lowest rate in force at any time >= t. A courier that leaves at t or
    later covers d blocks, by any path of legs, in at least floor_rate(t) × d seconds; the
    policy's pruning bounds use it. `monotone` is True when the rate never falls during the day:
    then leaving later never arrives earlier and a detour is never faster than the direct leg.
    """

    def __init__(self, table=None):
        table = DEFAULT_TRAFFIC if table is None else table
        froms = []
        rates = []
        for entry in table:
            f, r = entry["from"], entry["seconds_per_block"]
            if type(f) is not int or type(r) is not int or not RATE_MIN <= r <= RATE_MAX:
                raise ValueError("invalid traffic entry")
            if (not froms and f != 0) or (froms and f <= froms[-1]):
                raise ValueError("invalid traffic table")
            froms.append(f)
            rates.append(r)
        if not froms:
            raise ValueError("empty traffic table")
        self.froms = froms
        self.rates = rates
        floors = list(rates)
        for i in range(len(floors) - 2, -1, -1):
            if floors[i + 1] < floors[i]:
                floors[i] = floors[i + 1]
        self.floors = floors
        self.monotone = all(rates[i] <= rates[i + 1] for i in range(len(rates) - 1))
        self.constant = len(rates) == 1

    def table(self):
        return [{"from": f, "seconds_per_block": r} for f, r in zip(self.froms, self.rates)]

    def rate(self, t):
        if self.constant:
            return self.rates[0]
        i = bisect_right(self.froms, t) - 1
        return self.rates[i if i > 0 else 0]

    def floor_rate(self, t):
        if self.constant:
            return self.rates[0]
        i = bisect_right(self.froms, t) - 1
        return self.floors[i if i > 0 else 0]


def leg_share(n_blocks, n_on_board):
    """Stage 2, shared travel: each of the n orders on board when the courier leaves gets
    floor(10 × blocks / n) of the leg, whatever the rate (J2). A leg with nobody on board pays
    nothing."""
    if n_on_board <= 0:
        return 0
    return PAY_PER_BLOCK * n_blocks // n_on_board


def late_value(price, late):
    """§9 value of a delivered order that arrives `late` seconds after promised_by."""
    if late <= 0:
        return price
    if late <= LATE_LIMIT:
        return price * (LATE_LIMIT - late) // LATE_LIMIT
    return -(price // 2)


def penalty(price):
    """§9 value of an order delivered more than 1800 s late, or undelivered past that point."""
    return -(price // 2)


def split_price(price, pay):
    """§9 split of a delivered order's price: (restaurant, courier, platform).

    `pay` is the order's share of the legs it travelled, in agorot (stage 2). With capacity 1 it
    is 10 × blocks(restaurant, drop-off), stage 1's formula.
    """
    restaurant = price * 70 // 100
    courier = min(COURIER_BASE + pay, price - restaurant)
    platform = price - restaurant - courier
    return restaurant, courier, platform


def split_price2(price, pay, two_restaurants):
    """Stage 4 (L6): (restaurant, second_restaurant, courier, platform). The restaurants' 70% is
    split in two for an order from two restaurants, the second getting the floor of half; an
    order from one restaurant gets stage 2's split with second_restaurant 0."""
    restaurants = price * 70 // 100
    second = restaurants // 2 if two_restaurants else 0
    courier = min(COURIER_BASE + pay, price - restaurants)
    return restaurants - second, second, courier, price - restaurants - courier
