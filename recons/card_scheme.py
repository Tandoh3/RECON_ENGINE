"""Visa / Mastercard scheme settlement vs T24 — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="card_scheme", title="Card scheme settlement", icon="🌐", category="Cards & channels",
    summary="Visa / Mastercard daily settlement reports vs T24 settlement GL postings.",
    status="planned",
    a=Source(label="T24", description="T24 entries on the scheme settlement GLs",
             key="SETTLE_KEY", amount="AMOUNT", currency="CURRENCY"),
    b=Source(label="SCHEME", description="Scheme settlement report (summary lines per day)",
             key="SETTLE_KEY", amount="NET_AMOUNT", currency="SETTLE_CURRENCY", fee="SCHEME_FEES"),
    matching_rules=[
        "Match at settlement date + report section (issuer / acquirer / fees) level.",
        "Net settlement = gross - interchange - scheme fees; fees post to their own GL.",
        "Settlement currency may differ from GHS; compare in settlement currency.",
    ])
""",
    pseudo='''
def load_scheme(files):
    df = parse_settlement_report(files)       # fixed-width or CSV, depending on the scheme
    return df.with_columns(SETTLE_KEY=pl.concat_str(["SETTLE_DATE", "SECTION"], separator="|")), []

def load_t24_scheme(files):
    df = read_t24_statement(files)
    return df.with_columns(SETTLE_KEY=pl.concat_str([pl.col("VALUE_DATE"), classify_section("NARRATIVE")],
                                                    separator="|")), []

SPEC.a.loader, SPEC.b.loader = load_t24_scheme, load_scheme
SPEC.status = "live"
''')"""
