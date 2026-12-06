"""GhIPSS Instant Pay (GIP) vs T24 — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="gip", title="GhIPSS Instant Pay (GIP)", icon="⚡", category="Payments & interbank",
    summary="GIP inward and outward transfers vs T24 postings, by session id.",
    status="planned",
    a=Source(label="T24", description="T24 GIP transfers (inward and outward)",
             key="SESSION_ID", amount="AMOUNT", currency="CURRENCY", branch="BRANCH_CODE"),
    b=Source(label="GIP", description="GhIPSS GIP settlement / transaction report", multiple=True,
             key="SESSION_ID", amount="AMOUNT", currency="CURRENCY",
             status="ACTION_CODE", success_statuses=("000",)),
    matching_rules=[
        "Session id (or tracking number) is the key on both sides.",
        "Inward and outward are reconciled separately; direction must agree.",
        "Only successful GIP lines should be posted; failed ones must have been reversed in T24.",
    ])
""",
    pseudo='''
def load_gip(files):
    df = pl.concat([read_table(raw, name) for name, raw in files])
    return df.with_columns(SESSION_ID=to_text_key("SESSION_ID"), DIRECTION=pl.col("TYPE").str.to_uppercase()), []

def load_t24_gip(files):
    df = read_t24_extract(files)                        # FT records with the GIP transaction type
    return df.with_columns(SESSION_ID=to_text_key("ORDERING_REF"),
                           DIRECTION=pl.when(pl.col("DEBIT_ACCOUNT").str.starts_with("GIP")).then(pl.lit("INWARD"))
                                       .otherwise(pl.lit("OUTWARD"))), []

SPEC.a.loader, SPEC.b.loader = load_t24_gip, load_gip
SPEC.status = "live"      # optional: run inward and outward as two specs
''')"""