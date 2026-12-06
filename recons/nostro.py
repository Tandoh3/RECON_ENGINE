"""Nostro accounts vs T24 — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="nostro", title="Nostro accounts", icon="🏛️", category="Payments & interbank",
    summary="Correspondent bank statements (MT940/MT950) vs the T24 nostro ledger.",
    status="planned",
    a=Source(label="T24", description="T24 nostro account entries (ledger side)",
             key="REF_KEY", amount="SIGNED_AMOUNT", currency="CURRENCY"),
    b=Source(label="CORR", description="Correspondent statement: MT940/MT950 or CSV", multiple=True,
             key="REF_KEY", amount="SIGNED_AMOUNT", currency="CURRENCY"),
    ignore_sign=False,
    matching_rules=[
        "Key = our reference (field 61 / :86:) or FT reference + value date.",
        "Signs matter: a ledger debit must match a statement credit, and the reverse.",
        "Unmatched items are aged (days outstanding) for follow-up.",
        "Opening and closing balances on both sides are checked before item matching.",
    ])
""",
    pseudo='''
def load_mt940(files):
    rows = []
    for name, raw in files:
        for stmt in parse_swift(decode(raw)):              # :20: :25: :60F: :61: :86: :62F:
            for line in stmt.entries:
                rows.append({"VALUE_DATE": line.value_date, "SIGNED_AMOUNT": line.amount * line.sign,
                             "REF_KEY": line.customer_ref or line.bank_ref, "CURRENCY": stmt.currency})
    return pl.DataFrame(rows), []

def load_t24_nostro(files):
    df = read_t24_statement(files)
    # mirror sign: our debit = their credit
    return df.with_columns(SIGNED_AMOUNT=-to_amount("AMOUNT", ignore_sign=False),
                           REF_KEY=to_text_key("THEIR_REFERENCE")), []

SPEC.a.loader, SPEC.b.loader = load_t24_nostro, load_mt940
SPEC.status = "live"
''')"""
