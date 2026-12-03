"""
MTN MoMo Inward Review — LIVE (review widget).

Customers push money from their MTN MoMo wallet (From) into the bank's Push wallet (To),
from the MTN partner-portal statement. Checks per customer wallet, an Isolation Forest
model, and a list of failed, pending and reversed rows.
"""
import polars as pl

from core.review import ReviewSpec
from recons.mtn_channel import T_BASE, analyse_mtn, load_mtn_channel, reason

T = {**T_BASE, "THIRD_PARTY": 1, "ACCOUNT_WALLETS": 3, "WALLET_ACCOUNTS": 3}


def bank_account_checks(x, noun):
    E, mv, add, reasons, T_ = x["E"], x["mv"], x["add"], x["reasons"], x["T"]
    c = pl.col("amount")
    acc = mv.filter(pl.col("bank_account_in_message").is_not_null())
    if not acc.height:
        return
    many_w = (acc.group_by("bank_account_in_message")
                 .agg(wallets=pl.col(E).n_unique(), wallet_list=pl.col(E).unique().sort().str.join(", "),
                      value=c.sum().round(2), count=pl.len())
                 .filter(pl.col("wallets") >= T_["ACCOUNT_WALLETS"]).sort("wallets", descending=True))
    add(f"Bank account used by many wallets", f"One bank account (from To message) with {noun} from "
        f"{T_['ACCOUNT_WALLETS']}+ different wallets: pooling into one account. Every wallet is flagged.",
        many_w, "bank account")
    if many_w.height:
        reasons.append(acc.join(many_w.select("bank_account_in_message"), on="bank_account_in_message")
                          .select(E).unique().with_columns(reason=pl.lit("Shares a bank account with other wallets")))
    add("Wallet using many bank accounts", f"One wallet with {noun} for {T_['WALLET_ACCOUNTS']}+ different bank "
        "accounts (from To message).",
        acc.group_by(E).agg(bank_accounts=pl.col("bank_account_in_message").n_unique(), value=c.sum().round(2))
           .filter(pl.col("bank_accounts") >= T_["WALLET_ACCOUNTS"]).sort("bank_accounts", descending=True),
        why="Wallet using many bank accounts")


def inward_checks(df, x):
    E, add = x["E"], x["add"]
    tp = (df.filter(pl.col("third_party"))
            .select(E, "wallet_name", "initiator", "amount", "status", "txn_time", "txn_id", "external_id"))
    add("Initiated by another number", "A push started by a phone number that is neither the wallet owner nor "
        "the bank's own service number: someone else operating the wallet.", tp, "transaction",
        why="Initiated by another number")
    bank_account_checks(x, "pushes")


def analyse(df):
    return analyse_mtn(df, {"direction": "inward", "T": T, "extra": inward_checks})


SPEC = ReviewSpec(
    id="mtn_inward_review", title="MTN In Review", icon="📲", category="Mobile money (OVA)",
    summary="Detect suspicious MoMo-to-bank transfers",
    status="live", version=2,
    source_description="MTN portal statements for the Push wallet (CSV/TXT any delimiter, or Excel). Select one or more.",
    file_types=["csv", "txt", "xlsx", "xls", "xlsb"],
    loader=load_mtn_channel, analyse=analyse, thresholds=T,
    entity_col="wallet", entity_label="customer wallet (MSISDN)", time_col="txn_time", amount_col="amount",
    search_cols=["wallet", "wallet_name", "txn_id", "external_id", "to_message"],
    search_label="Search wallet, name, Id, external id or message",
    checks_doc=[
        "The customer's wallet is **From** (the MSISDN in FRI:…/MSISDN). Only **Successful** rows count as money moved; "
        "failed, pending and reversed rows have their own tab.",
        "**Volume and speed:** large totals, many pushes, far above a typical wallet, rapid pushes.",
        "**Amounts:** same amount repeated, round amounts, just under 1k/2k/5k/10k/20k/50k, split just under 6,000, "
        "small-push structuring pattern.",
        "**Timing:** off-hours pushes, possible duplicates.",
        "**Identity:** one name on several wallets; pushes initiated by a number other than the owner and the "
        "bank's service number.",
        "**Bank accounts** (when To message holds an account number): one account fed by many wallets, one wallet "
        "feeding many accounts.",
        "**Failures:** many failed attempts, repeated reversals.",
        "**Machine learning:** an Isolation Forest scores every push; the most unusual ~3% are listed.",
    ],
)
