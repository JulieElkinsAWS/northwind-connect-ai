"""Shared configuration for the Northwind Outdoors synthetic data landscape.

Everything here is deliberately tunable. The defect rates are the point of this
project: they define the "before" state that the Phase 2 data readiness
assessment scores and the Phase 5 eval harness measures improvement against.
"""

from datetime import date

# Fixed reference date so every run is reproducible. Do not use date.today().
REFERENCE_DATE = date(2026, 8, 27)

# Deterministic seed. Same seed => byte-identical output => measurable deltas.
RANDOM_SEED = 20260827

# ---------------------------------------------------------------------------
# Volumes
# ---------------------------------------------------------------------------

NUM_CUSTOMERS = 400
NUM_ORDERS = 1200
NUM_TICKETS = 300
NUM_POLICY_DOCS = 60

# ---------------------------------------------------------------------------
# Defect rates (the mess)
# ---------------------------------------------------------------------------

# Customers
RATE_DUPLICATE_IDENTITY = 0.04   # same human, two customer_ids
RATE_MISSING_EMAIL = 0.02

# Orders
RATE_ORPHAN_CUSTOMER = 0.03      # references a customer_id that does not exist
RATE_NULL_TRACKING = 0.15        # status says shipped, tracking is null
RATE_MULTI_ITEM = 0.35           # needed for the hard partial-return scenario
RATE_ALT_SHIP_TO = 0.20          # ships somewhere other than customer address

# Tickets
RATE_PII_IN_FREETEXT = 0.05      # governance finding; uses invalid test values

# ---------------------------------------------------------------------------
# Status vocabulary
# ---------------------------------------------------------------------------

# What a tool contract wants to see.
CANONICAL_STATUSES = [
    "PENDING",
    "PROCESSING",
    "SHIPPED",
    "DELIVERED",
    "CANCELLED",
    "RETURNED",
]

# What three generations of engineers actually wrote to the table. An agent
# tool cannot branch reliably on this, which is the whole lesson.
STATUS_DRIFT = {
    "PENDING": ["PENDING", "pending", "Pending", "AWAITING_PAYMENT"],
    "PROCESSING": ["PROCESSING", "processing", "In Progress", "PICKING"],
    "SHIPPED": ["SHIPPED", "shipped", "In Transit", "in_transit", "Shipped "],
    "DELIVERED": ["DELIVERED", "delivered", "Delivered", "COMPLETE"],
    "CANCELLED": ["CANCELLED", "CANCELED", "cancelled", "Void"],
    "RETURNED": ["RETURNED", "returned", "RMA_COMPLETE"],
}

# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

PRODUCT_LINES = ["tents", "packs", "sleep", "apparel", "footwear", "electronics"]

CATALOG = [
    ("NW-TNT-2P", "Ridgeline 2P Tent", "tents", 379.00, True),
    ("NW-TNT-4P", "Ridgeline 4P Tent", "tents", 529.00, True),
    ("NW-PCK-55", "Traverse 55L Pack", "packs", 249.00, True),
    ("NW-PCK-30", "Traverse 30L Daypack", "packs", 139.00, False),
    ("NW-SLP-20", "Nimbus 20F Sleeping Bag", "sleep", 289.00, True),
    ("NW-SLP-PAD", "Nimbus Insulated Pad", "sleep", 149.00, False),
    ("NW-APP-SHL", "Stormwall Hardshell", "apparel", 419.00, True),
    ("NW-APP-MID", "Thermabase Midlayer", "apparel", 129.00, False),
    ("NW-FTW-TRL", "Switchback Trail Runner", "footwear", 159.00, False),
    ("NW-FTW-BOT", "Summit GTX Boot", "footwear", 279.00, True),
    ("NW-ELC-GPS", "Wayfinder GPS Beacon", "electronics", 449.00, True),
    ("NW-ELC-LMP", "Halo Rechargeable Lantern", "electronics", 79.00, False),
]

# ---------------------------------------------------------------------------
# Output paths
# ---------------------------------------------------------------------------

OUTPUT_DIR = "seed/output"
POLICY_DIR = f"{OUTPUT_DIR}/policies"
