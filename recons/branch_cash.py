"""Branch vault & teller cash vs T24 — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="branch_cash", title="Branch vault & teller cash", icon="💵", category="Branch & GL",
    summary="End-of-day cash counts per teller and vault vs T24 till balances, per branch.",
    status="planned",
    a=Source(label="T24", description="T24 till / vault closing balances by teller id",
             key="TILL_KEY", amount="CLOSING_BALANCE", currency="CURRENCY", branch="BRANCH_CODE"),
    b=Source(label="COUNT", description="Cash count sheets (per teller, per denomination)",
             multiple=True, key="TILL_KEY", amount="COUNTED_TOTAL", currency="CURRENCY",
             branch="BRANCH_CODE"),
    ignore_sign=False,
    matching_rules=[
        "Key = branch + till id + business date.",
        "Counted total = sum of denominations x quantity.",
        "Any difference is an overage or shortage and goes to the branch for explanation.",
    ])
""",
    pseudo='''
DENOMS = {"200": 200, "100": 100, "50": 50, "20": 20, "10": 10, "5": 5, "2": 2, "1": 1}

def load_counts(files):
    df = pl.concat([read_table(raw, name) for name, raw in files])
    df = df.with_columns(COUNTED_TOTAL=sum(to_amount(c, False).fill_null(0) * v for c, v in DENOMS.items()))
    return df.with_columns(TILL_KEY=pl.concat_str(["BRANCH_CODE", "TILL_ID", "BUSINESS_DATE"], separator="|")), []

def load_t24_tills(files):
    df = read_t24_extract(files)                         # TELLER.ID closing balances
    return df.with_columns(TILL_KEY=pl.concat_str(["BRANCH_CODE", "TILL_ID", "BUSINESS_DATE"], separator="|")), []

SPEC.a.loader, SPEC.b.loader = load_t24_tills, load_counts
SPEC.status = "live"
''')"""
