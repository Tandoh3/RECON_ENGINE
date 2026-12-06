"""AT Money OVA vs T24 — PLANNED (reuses the MTN OVA pattern)."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="at_ova", title="AT Money OVA", icon="📲", category="Mobile money (OVA)",
    summary="T24 mobile-money postings vs AT Money wallet statements.",
    status="planned",
    a=Source(label="T24", description="T24 OVA extract for the AT settlement account",
             key="TRANSACTION_REF", amount="AMOUNT", currency="CURRENCY", branch="BRANCH_CODE"),
    b=Source(label="AT", description="AT Money partner statement", multiple=True,
             key="REFERENCE", amount="AMOUNT", currency="CURRENCY",
             status="STATUS", success_statuses=("SUCCESSFUL", "COMPLETED"), fee="FEE"),
    matching_rules=[
        "Same pattern as MTN OVA: reuse load_t24, write an AT loader.",
        "T24 reference number matched to the AT reference.",
        "Exact amount, or exact amount + fee. Status must be successful or completed.",
    ])
""",
    pseudo='''
from recons.mtn_ova import load_t24, t24_date

def load_at(files):
    df = pl.concat([read_table(raw, name) for name, raw in files])
    df = drop_empty_rows(df).rename({"Transaction Reference": "REFERENCE", ...}, strict=False)
    return df.with_columns(REFERENCE=to_int_key("REFERENCE")), []

SPEC.a.loader, SPEC.a.date = load_t24, t24_date
SPEC.b.loader, SPEC.b.date = load_at, lambda df, p="": parse_datetime(df, f"{p}DATE")
SPEC.status = "live"
''')"""
