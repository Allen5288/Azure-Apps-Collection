"""Wholesale catalogue and delivery runs for the bakery case.

Prices are integer cents, GST-inclusive, because money in floats is how
a $7.80 loaf quietly becomes $7.799999. ``pack_size`` is the multiple a
cafe must order in: croissants come off the tray six at a time, so an
order for seven is a picking problem, not a rounding problem.
"""

PRODUCTS = {
    "SD-800": {"name": "Sourdough loaf 800g", "price_cents": 780, "pack_size": 2},
    "WH-700": {"name": "White sandwich loaf 700g", "price_cents": 620, "pack_size": 2},
    "GF-700": {"name": "Gluten-free loaf 700g", "price_cents": 920, "pack_size": 1},
    "CR-060": {"name": "Butter croissant", "price_cents": 340, "pack_size": 6},
    "MU-120": {"name": "Blueberry muffin", "price_cents": 390, "pack_size": 6},
    "BR-450": {"name": "Brioche bun 4-pack", "price_cents": 560, "pack_size": 2},
}

# Suburb -> delivery run. A suburb not listed is outside the delivery
# area; the bakery would rather say so at order time than at 5am.
DELIVERY_RUNS = {
    "newtown": "Inner West",
    "marrickville": "Inner West",
    "balmain": "Inner West",
    "surry hills": "City East",
    "paddington": "City East",
    "bondi": "Eastern",
    "randwick": "Eastern",
    "chatswood": "North",
    "lane cove": "North",
}

MIN_SUBTOTAL_CENTS = 4000          # $40 wholesale minimum, before delivery
FREE_DELIVERY_FROM_CENTS = 12000   # free delivery at $120+
DELIVERY_FEE_CENTS = 1200          # otherwise a flat $12
CUTOFF_HOUR = 14                   # orders close 14:00 Sydney time
MAX_DAYS_AHEAD = 14                # no booking the bake sheet a month out
