"""
GIP Inward Review — LIVE (review widget).

Our customer (Dest Account Number) receives from a Src Account Number at another bank,
wallet or fintech (FI Name). Approved and System defect transactions both went through.
Every check of the GIP Transactions Review is applied per receiving account, plus
inward-specific checks (frequency-limit evasion, senders paying many of our customers,
wallet pooling) and an Isolation Forest model.
"""
import polars as pl

from core.review import ReviewSpec
from recons.gip_channel import BASE_T, analyse_channel, load_gip_channel

E, CP = "dest_account", "src_account"

T = {**BASE_T,
     "LIMIT_HITS": 2,               # 'Exceeds withdrawal frequency limit' declines on one account
     "AFTER_LIMIT_MIN": 60,         # credits this soon after a limit decline
     "SPREADING_SOURCE": 5,         # one sender paying this many of our customers
     "WALLET_SENDERS_DAY": 5}       # different wallets crediting one account in a day


def inward_checks(df, x):
    add, mv, reasons = x["add"], x["mv"], x["reasons"]
    c, t = pl.col("amount"), pl.col("txn_time")
    desc = pl.col("action_desc").str.to_uppercase()
    is_limit = desc.str.contains("FREQUENCY") | (pl.col("action_code") == "121")
    all_timed = df.filter(t.is_not_null()).sort(E, "txn_time")

    add("Frequency limit hit", f"{T['LIMIT_HITS']}+ credits declined with 'Exceeds withdrawal frequency limit': "
        "more incoming credits than the account allows, typical of a collection account.",
        df.filter(is_limit).group_by(E)
          .agg(limit_declines=pl.len(), value_declined=c.sum().round(2), senders=pl.col(CP).n_unique(),
               first=t.min(), last=t.max())
          .join(mv.group_by(E).agg(moved=pl.len(), value_moved=c.sum().round(2)), on=E, how="left")
          .filter(pl.col("limit_declines") >= T["LIMIT_HITS"]).sort("limit_declines", descending=True),
        why="Frequency limit hit")
    add("Credits soon after a limit decline", f"Credits that went through within {T['AFTER_LIMIT_MIN']} minutes "
        "of a frequency-limit decline: retrying or splitting to get past the limit.",
        all_timed.with_columns(last_limit=pl.when(is_limit).then(t).forward_fill().over(E))
                 .filter(pl.col("moved") & pl.col("last_limit").is_not_null())
                 .with_columns(mins_after_limit=(t - pl.col("last_limit")).dt.total_minutes())
                 .filter(pl.col("mins_after_limit").is_between(0, T["AFTER_LIMIT_MIN"]))
                 .select(E, "txn_time", "mins_after_limit", "amount", CP, "fi_name", "fi_type", "reference"),
        "transaction", why="Credits soon after a limit decline")
    add("Pooled from many wallets", f"Credits from {T['WALLET_SENDERS_DAY']}+ different mobile-money wallets on "
        "one day: many people paying one account.",
        mv.filter(pl.col("fi_type") == "Wallet").with_columns(day=t.dt.date()).group_by(E, "day")
          .agg(wallets=pl.col(CP).n_unique(), value=c.sum().round(2))
          .filter(pl.col("wallets") >= T["WALLET_SENDERS_DAY"]).sort("wallets", descending=True),
        why="Pooled from many wallets")
    spread = (mv.group_by(CP).agg(our_accounts=pl.col(E).n_unique(), credits=pl.len(), value=c.sum().round(2),
                                  institution=pl.col("fi_name").first(), type=pl.col("fi_type").first(),
                                  accounts=pl.col(E).unique().sort().str.join(", "))
                .filter(pl.col("our_accounts") >= T["SPREADING_SOURCE"]).sort("our_accounts", descending=True))
    add("Sender paying many of our accounts", f"One source account paying {T['SPREADING_SOURCE']}+ of our "
        "customers. Normal for payroll and fintechs (see type); otherwise a possible distribution of proceeds. "
        "Receiving accounts are flagged when the sender is not a fintech.", spread, "sender")
    bad = spread.filter(pl.col("type") != "Fintech")
    if bad.height:
        reasons.append(mv.join(bad.select(CP), on=CP).select(pl.col(E).cast(pl.String)).unique()
                         .with_columns(reason=pl.lit("Paid by a sender that pays many accounts")))


def analyse(df):
    return analyse_channel(df, {"E": E, "CP": CP, "T": T, "noun": "credit", "nouns": "credits",
                                "cp": "sender", "cps": "senders", "extra": inward_checks,
                                "entity_title": "Receiving accounts"})


SPEC = ReviewSpec(
    id="gip_inward_review", title="GIP In Review", icon="📥", category="Payments & interbank",
    summary="Detect suspicious Banks and wallets transactions crediting our customers",
    status="live", version=4,
    source_description="GIP inward files (CSV/TXT any delimiter, or Excel). Select one or more.",
    file_types=["csv", "txt", "xlsx", "xls", "xlsb"],
    loader=load_gip_channel, analyse=analyse, thresholds=T,
    entity_col=E, entity_label="receiving account (our customer)", time_col="txn_time", amount_col="amount",
    search_cols=[E, CP, "reference", "fi_name"], search_label="Search account, sender, reference or institution",
    checks_doc=[
        "**Went through** = Approved + System defect. Every System defect is listed in its own tab to vet.",
        "**Institution type** from FI Name: Wallet (MTN, Telecel, AT …), Fintech (Paystack, Hubtel …) or Bank.",
        "**GIP Transactions Review checks:** large total, many credits, far above typical, rapid credits, many "
        "senders or institutions in a day, institution concentration, split under 6,000, just under a threshold, "
        "same amount repeated, round amounts, repeated round amounts, small-credit structuring pattern, "
        "off-hours, possible duplicates, reused references.",
        "**Inward checks:** frequency-limit hits, credits soon after a limit decline, pooling from many wallets, "
        "a sender paying many of our customers.",
        "**Machine learning:** an Isolation Forest scores every credit; the most unusual ~3% are listed.",
        "Every flag is a lead for review, not a finding.",
    ],
)
