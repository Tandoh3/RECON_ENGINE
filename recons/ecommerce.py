"""E-commerce payment gateway vs T24 — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="ecommerce", title="E-commerce gateway", icon="🛒", category="Cards & channels",
    summary="Payment-gateway captures and refunds vs T24 settlement postings, by order/transaction id.",
    status="planned",
    a=Source(label="T24", description="T24 entries on the e-commerce settlement account",
             key="GATEWAY_TXN_ID", amount="AMOUNT", currency="CURRENCY"),
    b=Source(label="GATEWAY", description="Gateway settlement / transaction report", multiple=True,
             key="GATEWAY_TXN_ID", amount="AMOUNT", currency="CURRENCY",
             status="STATUS", success_statuses=("CAPTURED", "SETTLED"), fee="FEE"),
    matching_rules=[
        "Gateway transaction id (or merchant order id) is pulled from the T24 narrative.",
        "Only captured/settled gateway lines should be in T24; authorised-only lines are excluded.",
        "Refunds match against their own T24 debit, not the original sale.",
        "Exact amount, or amount + gateway fee.",
    ])
""",
    pseudo='''
def load_gateway(files):
    df = pl.concat([read_table(raw, name) for name, raw in files])
    df = df.filter(pl.col("TYPE").is_in(["CAPTURE", "REFUND"]))
    return df.with_columns(GATEWAY_TXN_ID=to_text_key("TRANSACTION_ID"),
                           AMOUNT=pl.when(pl.col("TYPE") == "REFUND").then(-pl.col("AMOUNT")).otherwise(pl.col("AMOUNT"))), []

def load_t24_ecom(files):
    df = read_t24_statement(files)
    return df.with_columns(GATEWAY_TXN_ID=to_text_key_expr(pl.col("NARRATIVE").str.extract(r"(\\w{16,})"))), []

SPEC.a.loader, SPEC.b.loader = load_t24_ecom, load_gateway
SPEC.ignore_sign = False          # refunds must stay negative on both sides
SPEC.status = "live"
''')"""
