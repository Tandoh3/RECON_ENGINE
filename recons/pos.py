"""POS acquiring vs T24 merchant settlement — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="pos", title="POS acquiring", icon="💳", category="Cards & channels",
    summary="Acquiring switch POS transactions vs merchant settlement credits in T24.",
    status="planned",
    a=Source(label="T24", description="T24 merchant settlement credits",
             key="BATCH_KEY", amount="AMOUNT", currency="CURRENCY", branch="BRANCH_CODE"),
    b=Source(label="ACQ", description="Acquirer settlement file (per merchant, per batch)",
             key="BATCH_KEY", amount="GROSS_AMOUNT", currency="CURRENCY", fee="MDR"),
    matching_rules=[
        "Match at merchant + settlement batch + date level, not per card transaction.",
        "T24 credit to the merchant = gross batch amount - MDR (merchant discount); "
        "handled by the fee rule in reverse (configure MDR as a negative fee).",
        "Chargebacks and refunds are separate lines and must also be posted.",
    ])
""",
    pseudo='''
def load_acq(files):
    df = pl.concat([read_table(raw, name) for name, raw in files])
    df = df.group_by("MERCHANT_ID", "BATCH_NO", "SETTLE_DATE").agg(
        GROSS_AMOUNT=pl.col("AMOUNT").sum(), MDR=-pl.col("MDR_AMOUNT").sum(), CURRENCY=pl.first("CURRENCY"))
    return df.with_columns(BATCH_KEY=pl.concat_str(["MERCHANT_ID", "BATCH_NO"], separator="|")), []

def load_t24_merchant(files):
    df = read_t24_statement(files)
    return df.with_columns(BATCH_KEY=pl.concat_str([pl.col("MERCHANT_ID"),
                                                    pl.col("NARRATIVE").str.extract(r"BATCH\\s*(\\d+)")],
                                                   separator="|")), []

SPEC.a.loader, SPEC.b.loader = load_t24_merchant, load_acq
SPEC.status = "live"
''')"""
