"""
MTN MoMo Outward Review — LIVE (review widget).

The bank's Pull wallet (From) pays customers' MTN MoMo wallets (To), from the MTN
partner-portal statement. Checks per receiving wallet, an Isolation Forest model,
and a list of failed, pending and reversed rows.
"""
import polars as pl

from core.review import ReviewSpec
from recons.mtn_channel import T_BASE, analyse_mtn, load_mtn_channel
from recons.mtn_inward_review import bank_account_checks

T = {**T_BASE, "LARGE_SINGLE": 10_000, "ACCOUNT_WALLETS": 3, "WALLET_ACCOUNTS": 3}


def outward_checks(df, x):
    E, add, mv = x["E"], x["add"], x["mv"]
    add("Large single pull", f"One pull of GHS {T['LARGE_SINGLE']:,} or more to a wallet.",
        mv.filter(pl.col("amount") >= T["LARGE_SINGLE"])
          .select(E, "wallet_name", "amount", "txn_time", "to_message", "txn_id", "external_id")
          .sort("amount", descending=True), "transaction", why="Large single pull")
    bank_account_checks(x, "pulls")


def analyse(df):
    return analyse_mtn(df, {"direction": "outward", "T": T, "extra": outward_checks})


SPEC = ReviewSpec(
    id="mtn_outward_review", title="MTN Out Review", icon="📱", category="Mobile money (OVA)",
    summary="Detect suspicious bank-to-MoMo transfers involving wallet",
    status="live", version=2,
    source_description="MTN portal statements for the Pull wallet (CSV/TXT any delimiter, or Excel). Select one or more.",
    file_types=["csv", "txt", "xlsx", "xls", "xlsb"],
    loader=load_mtn_channel, analyse=analyse, thresholds=T,
    entity_col="wallet", entity_label="receiving wallet (MSISDN)", time_col="txn_time", amount_col="amount",
    search_cols=["wallet", "wallet_name", "txn_id", "external_id", "to_message"],
    search_label="Search wallet, name, Id, external id or message",
    checks_doc=[
        "The customer's wallet is **To** (the MSISDN in FRI:…/MSISDN). Only **Successful** rows count as money moved; "
        "failed, pending and reversed rows have their own tab.",
        "**Volume and speed:** large totals, many pulls, far above a typical wallet, rapid pulls, large single pulls.",
        "**Amounts:** same amount repeated, round amounts, just under 1k/2k/5k/10k/20k/50k, split just under 6,000, "
        "small-pull structuring pattern.",
        "**Timing:** off-hours pulls, possible duplicates.",
        "**Identity:** one name on several wallets.",
        "**Bank accounts** (when To message holds an account number): one account paying many wallets, one wallet "
        "paid from many accounts.",
        "**Failures:** many failed attempts, repeated reversals.",
        "**Machine learning:** an Isolation Forest scores every pull; the most unusual ~3% are listed.",
    ],
)
