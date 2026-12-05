"""Pure arithmetic of the spec: the map (stage-1 §3), the split (§9 with stage 2's shared travel)
and the value table (§9).

Every function takes and returns exact integers. Prices are positive (§6: 1,000..100,000), so
Python's floor division is the spec's floor.
"""

# Seconds a courier needs per block of Manhattan distance (§3).
SECONDS_PER_BLOCK = 20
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


def travel_seconds(a, b):
    """§3: travel_seconds(a, b) = 20 × (|a.x − b.x| + |a.y − b.y|)."""
    return SECONDS_PER_BLOCK * blocks(a, b)


def leg_share(n_blocks, n_on_board):
    """Stage 2, shared travel: each of the n orders on board when the courier leaves gets
    floor(10 × blocks / n) of the leg. A leg with nobody on board pays nothing."""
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
