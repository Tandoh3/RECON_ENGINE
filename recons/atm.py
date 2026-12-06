"""ATM transactions vs T24 — PLANNED."""
from core.engine import ReconSpec, Source

SPEC = ReconSpec(
    id="atm", title="ATM", icon="🏧", category="Cards & channels",
    summary="Switch transaction log vs T24 ATM settlement GL, per terminal and branch.",
    status="planned",
    a=Source(label="T24", description="T24 entries on the ATM settlement / cash GL accounts",
             key="RRN_KEY", amount="AMOUNT", currency="CURRENCY", branch="BRANCH_CODE"),
    b=Source(label="SWITCH", description="ATM switch transaction log (all terminals)", multiple=True,
             key="RRN_KEY", amount="AMOUNT", currency="CURRENCY",
             status="RESPONSE_CODE", success_statuses=("00",), branch="BRANCH_CODE"),
    matching_rules=[
        "Build one key from RRN + terminal id + transaction date on both sides (RRN alone repeats).",
        "Only approved switch transactions (response code 00) should be in T24.",
        "Reversals: a reversal and its original cancel out before matching.",
        "Exact amount. Off-us acquirer fees sit on their own GL and are excluded.",
        "Later: third side = electronic journal (EJ) / cash counts, to catch dispense errors.",
    ])
""",
    pseudo='''
def rrn_key(rrn, terminal, date):
    return pl.concat_str([pl.col(rrn).str.strip_chars(), pl.col(terminal), pl.col(date).dt.strftime("%Y%m%d")],
                         separator="|")

def load_switch(files):
    df = pl.concat([read_table(raw, name) for name, raw in files])
    df = df.with_columns(TXN_DATE=parse_datetime(df, "TRAN_DATE"))
    df = net_reversals(df, original="RRN", reversal_flag="MTI", reversal_value="0420")
    # map each terminal to its branch from a static terminal list
    df = df.join(TERMINALS, on="TERMINAL_ID", how="left")
    return df.with_columns(RRN_KEY=rrn_key("RRN", "TERMINAL_ID", "TXN_DATE")), []

def load_t24_atm(files):
    df = read_t24_statement(files)                     # STMT.ENTRY extract for the ATM GLs
    df = df.with_columns(RRN=pl.col("NARRATIVE").str.extract(r"RRN[:\\s]*(\\d{12})"),
                         TERMINAL_ID=pl.col("NARRATIVE").str.extract(r"TID[:\\s]*(\\w{8})"))
    return df.with_columns(RRN_KEY=rrn_key("RRN", "TERMINAL_ID", "BOOKING_DATE")), []

SPEC.a.loader, SPEC.b.loader = load_t24_atm, load_switch
SPEC.a.date = lambda df, p="": pl.col(f"{p}BOOKING_DATE")
SPEC.b.date = lambda df, p="": pl.col(f"{p}TXN_DATE")
SPEC.status = "live"
''')"""
