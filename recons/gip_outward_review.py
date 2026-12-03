"""
GIP Outward Review — LIVE (review widget).

Our customer (Src Account Number) sends an amount to a Destination Account Number at
another institution; FI Name tells whether the destination is a bank, a wallet or a
fintech. Approved and System defect transactions both went through. Every check of the
GIP Transactions Review is applied per sending account, plus outward-specific checks
(PIN guessing, test-then-drain, cash-out to wallets, mule beneficiaries) and an
Isolation Forest model.
"""
import polars as pl

from core.review import ReviewSpec
from recons.gip_channel import BASE_T, analyse_channel, load_gip_channel, reason

E, CP = "src_account", "dest_account"

T = {**BASE_T,
     "PIN_FAILS": 3,                # incorrect-PIN attempts on one account
     "PIN_THEN_PAY_MIN": 30,        # a transfer this soon after an incorrect PIN
     "MANY_FAILS": 5,               # declined attempts of any kind
     "TEST_MAX": 20, "DRAIN_MIN": 1_000, "TEST_WINDOW_MIN": 60,
     "WALLET_SHARE": 0.8, "WALLET_MIN_VALUE": 5_000,   # cash-out to wallets
     "SHARED_BENEFICIARY": 3}       # one beneficiary paid by this many of our customers


def outward_checks(df, x):
    add, mv, timed, reasons = x["add"], x["mv"], x["timed"], x["reasons"]
    c, t = pl.col("amount"), pl.col("txn_time")
    desc = pl.col("action_desc").str.to_uppercase()
    all_timed = df.filter(t.is_not_null()).sort(E, "txn_time")

    add("Repeated incorrect PIN", f"{T['PIN_FAILS']}+ incorrect-PIN attempts on one account: guessing or a "
        "stolen phone.",
        df.filter(desc.str.contains("PIN")).group_by(E)
          .agg(incorrect_pin=pl.len(), first=t.min(), last=t.max(), beneficiaries_tried=pl.col(CP).n_unique())
          .join(mv.group_by(E).agg(moved=pl.len(), value_moved=c.sum().round(2)), on=E, how="left")
          .filter(pl.col("incorrect_pin") >= T["PIN_FAILS"]).sort("incorrect_pin", descending=True),
        why="Repeated incorrect PIN")
    add("Transfer right after a wrong PIN", f"A transfer that went through within {T['PIN_THEN_PAY_MIN']} "
        "minutes of an incorrect PIN: the PIN was found and used.",
        all_timed.with_columns(last_pin=pl.when(desc.str.contains("PIN")).then(t).forward_fill().over(E))
                 .filter(pl.col("moved") & pl.col("last_pin").is_not_null())
                 .with_columns(mins_after_pin=(t - pl.col("last_pin")).dt.total_minutes())
                 .filter(pl.col("mins_after_pin") <= T["PIN_THEN_PAY_MIN"])
                 .select(E, "txn_time", "mins_after_pin", "amount", CP, "fi_name", "fi_type", "reference"),
        "transaction", why="Transfer right after a wrong PIN")
    add("Many declined attempts", f"{T['MANY_FAILS']}+ declined attempts (Incorrect PIN, Rejected …).",
        df.filter(~pl.col("moved")).group_by(E, "action_desc").len().sort("len", descending=True)
          .group_by(E).agg(declined=pl.col("len").sum(),
                           breakdown=pl.format("{} {}", pl.col("len"), pl.col("action_desc")).str.join(", "))
          .filter(pl.col("declined") >= T["MANY_FAILS"]).sort("declined", descending=True),
        why="Many declined attempts")
    add("Test then large transfer", f"GHS {T['TEST_MAX']} or less, then GHS {T['DRAIN_MIN']:,}+ within "
        f"{T['TEST_WINDOW_MIN']} minutes: checking the route, then moving the money.",
        timed.with_columns(last_test=pl.when(c <= T["TEST_MAX"]).then(t).forward_fill().over(E))
             .filter((c >= T["DRAIN_MIN"]) & pl.col("last_test").is_not_null())
             .with_columns(mins_after_test=(t - pl.col("last_test")).dt.total_minutes())
             .filter(pl.col("mins_after_test").is_between(0, T["TEST_WINDOW_MIN"]))
             .select(E, "txn_time", "mins_after_test", "amount", CP, "fi_name", "fi_type", "reference"),
        "transaction", why="Test then large transfer")
    add("Cash-out to wallets", f"{T['WALLET_SHARE']:.0%}+ of the value sent went to mobile-money wallets, "
        f"GHS {T['WALLET_MIN_VALUE']:,}+ in total: money leaving the banking system quickly.",
        mv.group_by(E).agg(value=c.sum().round(2),
                           to_wallets=c.filter(pl.col("fi_type") == "Wallet").sum().round(2),
                           wallets=pl.col(CP).filter(pl.col("fi_type") == "Wallet").n_unique())
          .with_columns(wallet_share=(pl.col("to_wallets") / pl.col("value")).round(2))
          .filter((pl.col("wallet_share") >= T["WALLET_SHARE"]) & (pl.col("to_wallets") >= T["WALLET_MIN_VALUE"]))
          .sort("to_wallets", descending=True), why="Cash-out to wallets")
    shared = (mv.group_by(CP).agg(our_accounts=pl.col(E).n_unique(), transfers=pl.len(), value=c.sum().round(2),
                                  institution=pl.col("fi_name").first(), type=pl.col("fi_type").first(),
                                  senders=pl.col(E).unique().sort().str.join(", "))
                .filter(pl.col("our_accounts") >= T["SHARED_BENEFICIARY"]).sort("our_accounts", descending=True))
    add("Shared beneficiary", f"One destination paid by {T['SHARED_BENEFICIARY']}+ of our customers: a possible "
        "collection (mule) account. Every sender is flagged.", shared, "beneficiary")
    if shared.height:
        reasons.append(mv.join(shared.select(CP), on=CP).select(pl.col(E).cast(pl.String)).unique()
                         .with_columns(reason=pl.lit("Pays a shared beneficiary")))


def analyse(df):
    return analyse_channel(df, {"E": E, "CP": CP, "T": T, "noun": "transfer", "nouns": "transfers",
                                "cp": "beneficiary", "cps": "beneficiaries", "extra": outward_checks,
                                "entity_title": "Sending accounts"})


SPEC = ReviewSpec(
    id="gip_outward_review", title="GIP Out Review", icon="📤", category="Payments & interbank",
    summary="Detect suspicious transactions our customers sending to banks and wallets",
    status="live", version=4,
    source_description="GIP outward files (CSV/TXT any delimiter, or Excel). Select one or more.",
    file_types=["csv", "txt", "xlsx", "xls", "xlsb"],
    loader=load_gip_channel, analyse=analyse, thresholds=T,
    entity_col=E, entity_label="sending account (our customer)", time_col="txn_time", amount_col="amount",
    search_cols=[E, CP, "reference", "fi_name"], search_label="Search account, beneficiary, reference or institution",
    checks_doc=[
        "**Went through** = Approved + System defect. Every System defect is listed in its own tab to vet.",
        "**Institution type** from FI Name: Wallet (MTN, Telecel, AT …), Fintech (Paystack, Hubtel …) or Bank.",
        "**GIP Transactions Review checks:** large total, many transfers, far above typical, rapid transfers, "
        "many beneficiaries or institutions in a day, institution concentration, split under 6,000, just under a "
        "threshold, same amount repeated, round amounts, repeated round amounts, small-transfer structuring "
        "pattern, off-hours, possible duplicates, reused references.",
        "**Outward checks:** repeated incorrect PIN, transfer right after a wrong PIN, many declined attempts, "
        "test then large transfer, cash-out to wallets, shared (mule) beneficiary.",
        "**Machine learning:** an Isolation Forest scores every transfer; the most unusual ~3% are listed.",
        "Every flag is a lead for review, not a finding.",
    ],
)
