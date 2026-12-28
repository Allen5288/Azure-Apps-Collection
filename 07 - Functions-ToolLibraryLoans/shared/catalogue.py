"""The tool library catalogue: one row per physical tool on the shelf.

Each asset is a single physical item with its own id (the label stuck on
the tool), so two identical drills are two assets, not a quantity. That
is what makes "is this drill out?" a yes/no question instead of a count
that can drift.

Money is integer cents everywhere. ``replacement_value_cents`` doubles
as the late-fee cap: a member who keeps a $60 sander for a year owes at
most what the sander costs to replace, never an open-ended bill.
"""

# Loan length and late fee are set per category, not per tool, so the
# desk volunteer only has to remember three rules. High-demand tools go
# out for a week; garden tools get a fortnight because the job usually
# waits on weather.
CATEGORIES = {
    "power_tool": {"loan_days": 7, "late_fee_cents_per_day": 200},
    "garden": {"loan_days": 14, "late_fee_cents_per_day": 100},
    "kitchen": {"loan_days": 7, "late_fee_cents_per_day": 100},
}

ASSETS = {
    "DRILL-01": {
        "name": "Cordless drill driver",
        "category": "power_tool",
        "replacement_value_cents": 14900,
    },
    "DRILL-02": {
        "name": "Cordless drill driver",
        "category": "power_tool",
        "replacement_value_cents": 14900,
    },
    "SANDER-01": {
        "name": "Orbital sander",
        "category": "power_tool",
        "replacement_value_cents": 8900,
    },
    "LADDER-01": {
        "name": "Extension ladder 4.5m",
        "category": "garden",
        "replacement_value_cents": 21900,
    },
    "HEDGE-01": {
        "name": "Hedge trimmer",
        "category": "garden",
        "replacement_value_cents": 12900,
    },
    "PRESSURE-01": {
        "name": "Pressure washer",
        "category": "garden",
        "replacement_value_cents": 24900,
    },
    "MIXER-01": {
        "name": "Stand mixer",
        "category": "kitchen",
        "replacement_value_cents": 34900,
    },
    "DEHYDRATOR-01": {
        "name": "Food dehydrator",
        "category": "kitchen",
        "replacement_value_cents": 11900,
    },
}


def get_asset(asset_id):
    """Return the catalogue row for ``asset_id`` or None."""
    if not isinstance(asset_id, str):
        return None
    return ASSETS.get(asset_id.strip().upper())


def loan_terms(asset):
    """(loan_days, late_fee_cents_per_day) for a catalogue row."""
    terms = CATEGORIES[asset["category"]]
    return terms["loan_days"], terms["late_fee_cents_per_day"]
