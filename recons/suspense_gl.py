"""Suspense & internal GL accounts — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="suspense_gl", title="Other suspense GLs", icon="📒", category="Suspense GL",
    summary="Clears debits against credits inside T24 suspense / internal accounts and ages what is left open.",
    status="planned",
    a=Source(label="DR", description="Debit entries on the suspense account (T24)",
             key="CLEAR_KEY", amount="AMOUNT", currency="CURRENCY", branch="BRANCH_CODE"),
    b=Source(label="CR", description="Credit entries on the same account (T24)",
             key="CLEAR_KEY", amount="AMOUNT", currency="CURRENCY", branch="BRANCH_CODE"),
    matching_rules=[
        "One T24 statement extract is split into its debit and credit legs.",
        "Key = the reference that links a posting to its clearing entry (FT ref / narrative ref).",
        "Open items are aged by booking date; anything over the policy limit is escalated.",
    ])
""",
    pseudo='''
def split_legs(files):
    df = read_t24_statement(files).with_columns(CLEAR_KEY=to_text_key("NARRATIVE_REF"))
    return df.filter(pl.col("SIGN") == "D"), df.filter(pl.col("SIGN") == "C")

SPEC.a.loader = lambda files: (split_legs(files)[0], [])
SPEC.b.loader = lambda files: (split_legs(files)[1], [])   # same upload, used for both sides
SPEC.status = "live"
''')"""
