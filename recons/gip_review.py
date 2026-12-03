"""
GIP Transactions Review — LIVE (review widget, not a two-sided recon).

Loads one or more GhIPSS Instant Pay (GIP) inward credit files and runs
checks that help the team spot unusual activity: structuring into many
small credits, bursts, splitting just under thresholds, accounts funded
from many ledgers or senders, manual and back-dated postings, reused
references, repeated round amounts, and a statistical anomaly score.

File layout: '*'-separated, no header, 13 fields plus a trailing '*'.
"""
import io

import polars as pl

from core.io import decode
from core.review import Check, ReviewResult, ReviewSpec, compact

COLS = ["txn_ref", "debit_ledger", "credit_account", "dr_cr", "input_type",
        "booking_date", "value_date", "external_ref", "amount_debited_by_customer",
        "balance_on_ledger", "narration", "external_ref_2", "txn_datetime"]

# ------------------------------------------------------------------ thresholds (fixed in code)
T = {
    # account-level checks on all credits
    "LARGE_TOTAL": 10_000,          # total received by an account
    "MANY_CREDITS": 5,              # number of credits to an account
    "SPLIT_LOW": 5_000,             # credits kept just under 6,000 ...
    "SPLIT_HIGH": 5_999.99,
    "SPLIT_COUNT": 2,               # ... at least this many times
    "MANY_LEDGERS": 3,              # distinct debit ledgers funding one account
    "MANUAL_TOTAL": 5_000,          # manual postings adding up to this
    "SAME_AMOUNT_TIMES": 3,         # identical amount to one account
    "RAPID_COUNT": 3,               # credits to one account ...
    "RAPID_WINDOW": "10m",          # ... within this window
    "ROUND_MIN": 1_000,             # round amounts from this value ...
    "ROUND_TO": 100,                # ... that are multiples of this
    "ROUND_COUNT": 3,
    "LEDGER_SHARE": 0.05,           # account takes this share of a ledger's outflow ...
    "LEDGER_SHARE_MIN_TOTAL": 10_000,   # ... when the ledger sent at least this in total
    # small-credit structuring pattern
    "SMALL_MAX": 2_700,             # a "small" credit is this much or less
    "NEAR_CAP_MIN": 1_800,          # 1,800–2,700 = kept just under the limit
    "MANY_SMALL": 10,
    "SMALL_TOTAL": 10_000,
    "BURST_10M": 3,
    "BURST_1H": 6,
    "FAST_GAP_MIN": 5,
    "CONCENTRATED_COUNT": 10,
    "CONCENTRATED_SPAN_MIN": 120,
    "SAME_AMOUNT_SHARE": 0.5,
    "NEAR_CAP_COUNT": 3,
    "MANY_SENDERS": 3,
    "MANUAL_COUNT": 3,
    "OFF_HOURS_COUNT": 3,           # 00:00–04:59 or weekend
    "TIMES_TYPICAL": 5,
    "MIN_FOR_PATTERN": 5,
    # repeated round amounts across accounts/senders
    "REPEAT_MIN": 3,
    "REPEAT_MIN_AMOUNT": 2_000,
    # anomaly model
    "ANOMALY_SHARE": 0.03,          # about 3% of transactions scored as anomalies
}


# ------------------------------------------------------------------ loader
def _read_one(raw, name):
    text = decode(raw)
    first = text.split("\n", 1)[0].rstrip("\r")
    n = first.count("*") + 1
    if n == len(COLS) + 1:              # trailing '*' -> empty last field
        names = COLS + ["_empty"]
    elif n == len(COLS):
        names = COLS
    else:
        raise ValueError(f"{name}: expected {len(COLS)} '*'-separated fields, found {n}")
    df = pl.read_csv(io.StringIO(text), separator="*", has_header=False, new_columns=names,
                     infer_schema=False, quote_char=None, truncate_ragged_lines=True)
    return df.drop([c for c in ["_empty"] if c in df.columns]).with_columns(SOURCE_FILE=pl.lit(name))


def load_gip(files):
    frames, msgs = [], []
    for name, raw in files:
        try:
            df = _read_one(raw, name)
            frames.append(df)
            msgs.append(f"✅ {name}: {df.height:,} rows")
        except Exception as e:
            msgs.append(f"❌ {name}: {e}")
    if not frames:
        raise ValueError("No GIP file could be read. " + " | ".join(msgs))
    df = pl.concat(frames, how="vertical_relaxed")

    df = (df.with_columns(
            pl.col(c).cast(pl.String).str.strip_chars() for c in COLS)
          .with_columns(
            pl.col("amount_debited_by_customer", "balance_on_ledger")
              .str.replace_all(",", "").cast(pl.Float64, strict=False),
            pl.col("booking_date", "value_date").str.strptime(pl.Date, "%Y%m%d", strict=False),
            pl.col("txn_datetime").str.strptime(pl.Datetime, "%Y%m%d %H:%M", strict=False),
            pl.col("narration").fill_null(""),
            pl.col("input_type").str.to_uppercase(),
          )
          .with_columns(credited=pl.col("amount_debited_by_customer").abs(),
                        sender=pl.col("narration").str.extract(r"(?i)FROM\s+(.+)").str.strip_chars()))

    before = df.height
    bad = df.filter(pl.col("credited").is_null() | pl.col("txn_datetime").is_null())
    if bad.height:
        msgs.append(f"⚠️ {bad.height:,} rows dropped: unreadable amount or date/time, "
                    f"e.g. txn_ref {bad['txn_ref'].head(3).to_list()}")
    df = df.drop_nulls(["credited", "txn_datetime"])
    # the same transaction in two uploaded files (overlapping extracts)
    df = df.unique(subset=[c for c in COLS], keep="first", maintain_order=True)
    if before - bad.height - df.height:
        msgs.append(f"ℹ️ {before - bad.height - df.height:,} duplicate rows across files removed")
    return df, msgs


# ------------------------------------------------------------------ checks
def _account_checks(df):
    c, a = pl.col("credited"), "credit_account"
    checks = []

    checks.append(Check(
        "Large total received",
        f"Accounts receiving {T['LARGE_TOTAL']:,} or more in total.",
        df.group_by(a).agg(total=c.sum().round(2), credits=pl.len())
          .filter(pl.col("total") >= T["LARGE_TOTAL"]).sort("total", descending=True)))

    checks.append(Check(
        "Many credits",
        f"Accounts receiving {T['MANY_CREDITS']} or more credits.",
        df.group_by(a).agg(credits=pl.len(), total=c.sum().round(2))
          .filter(pl.col("credits") >= T["MANY_CREDITS"]).sort("credits", descending=True)))

    checks.append(Check(
        "Split just under 6,000",
        f"Accounts with {T['SPLIT_COUNT']}+ credits between {T['SPLIT_LOW']:,} and "
        f"{T['SPLIT_HIGH']:,} (possible splitting to stay under a limit).",
        df.filter(c.is_between(T["SPLIT_LOW"], T["SPLIT_HIGH"]))
          .group_by(a).agg(split_credits=pl.len(), total=c.sum().round(2))
          .filter(pl.col("split_credits") >= T["SPLIT_COUNT"]).sort("split_credits", descending=True)))

    checks.append(Check(
        "Funded by many ledgers",
        f"Accounts credited from {T['MANY_LEDGERS']}+ different debit ledgers.",
        df.group_by(a).agg(ledgers=pl.col("debit_ledger").n_unique(), total=c.sum().round(2),
                           ledger_list=pl.col("debit_ledger").unique().sort().str.join(", "))
          .filter(pl.col("ledgers") >= T["MANY_LEDGERS"]).sort("ledgers", descending=True)))

    checks.append(Check(
        "Manual postings",
        f"Accounts whose MANUAL credits total {T['MANUAL_TOTAL']:,} or more.",
        df.filter(pl.col("input_type") == "MANUAL")
          .group_by(a).agg(manual_credits=pl.len(), manual_total=c.sum().round(2))
          .filter(pl.col("manual_total") >= T["MANUAL_TOTAL"]).sort("manual_total", descending=True)))

    checks.append(Check(
        "Same amount repeated",
        f"The same amount credited to one account {T['SAME_AMOUNT_TIMES']}+ times.",
        df.group_by(a, "credited").agg(times=pl.len(), first=pl.col("txn_datetime").min(),
                                       last=pl.col("txn_datetime").max())
          .filter(pl.col("times") >= T["SAME_AMOUNT_TIMES"]).sort("times", descending=True)))

    rapid = (df.sort(a, "txn_datetime")
               .rolling(index_column="txn_datetime", period=T["RAPID_WINDOW"], group_by=a)
               .agg(n=pl.len(), amount=c.sum())
               .group_by(a).agg(max_credits_in_window=pl.col("n").max(),
                                window_amount=pl.col("amount").max().round(2))
               .filter(pl.col("max_credits_in_window") >= T["RAPID_COUNT"])
               .sort("max_credits_in_window", descending=True))
    checks.append(Check(
        "Rapid credits",
        f"{T['RAPID_COUNT']}+ credits to one account within {T['RAPID_WINDOW']}.", rapid))

    checks.append(Check(
        "Round amounts",
        f"Accounts with {T['ROUND_COUNT']}+ credits of {T['ROUND_MIN']:,} or more that are "
        f"exact multiples of {T['ROUND_TO']}.",
        df.filter((c >= T["ROUND_MIN"]) & ((c % T["ROUND_TO"]) == 0))
          .group_by(a).agg(round_credits=pl.len(), total=c.sum().round(2))
          .filter(pl.col("round_credits") >= T["ROUND_COUNT"]).sort("round_credits", descending=True)))

    checks.append(Check(
        "Back-dated",
        "Credits whose value date differs from the booking date.",
        df.filter(pl.col("value_date") != pl.col("booking_date"))
          .group_by(a).agg(backdated=pl.len(), total=c.sum().round(2),
                           max_days=(pl.col("booking_date") - pl.col("value_date")).dt.total_days()
                                    .abs().max())
          .sort("backdated", descending=True)))

    share = (df.group_by("debit_ledger", a).agg(amount=c.sum())
               .with_columns(ledger_total=pl.col("amount").sum().over("debit_ledger"))
               .with_columns(share=(pl.col("amount") / pl.col("ledger_total")).round(3))
               .filter((pl.col("share") >= T["LEDGER_SHARE"])
                       & (pl.col("ledger_total") >= T["LEDGER_SHARE_MIN_TOTAL"])
                       & (pl.len().over("debit_ledger") > 1))
               .sort("share", descending=True))
    checks.append(Check(
        "Ledger concentration",
        f"An account taking {T['LEDGER_SHARE']:.0%}+ of all credits from one debit ledger "
        f"(ledgers sending {T['LEDGER_SHARE_MIN_TOTAL']:,}+ to more than one account).",
        share.select("debit_ledger", a, pl.col("amount").round(2), pl.col("ledger_total").round(2), "share")))
    return checks


def _structuring(df):
    """Small-credit pattern checks (structuring / mule-account behaviour)."""
    c, t, a = pl.col("credited"), pl.col("txn_datetime"), "credit_account"
    small = (df.filter((c > 0) & (c <= T["SMALL_MAX"]))
               .sort(a, "txn_datetime")
               .with_columns(mins_since_prev=(t - t.shift(1).over(a)).dt.total_minutes()))
    if not small.height:
        return pl.DataFrame(), {}

    def max_in_window(period, name):
        return (small.rolling(index_column="txn_datetime", period=period, group_by=a)
                     .agg(n=pl.len()).group_by(a).agg(pl.col("n").max().alias(name)))

    top_amount = (small.group_by(a, "credited").len()
                       .group_by(a).agg(top_amount_count=pl.col("len").max()))
    acc = (small.group_by(a).agg(
                small_credits=pl.len(), small_total=c.sum().round(2), avg_amount=c.mean().round(2),
                first_credit=t.min(), last_credit=t.max(),
                span_minutes=(t.max() - t.min()).dt.total_minutes(),
                median_gap_min=pl.col("mins_since_prev").median(),
                near_cap=c.is_between(T["NEAR_CAP_MIN"], T["SMALL_MAX"]).sum(),
                ledgers=pl.col("debit_ledger").n_unique(),
                senders=pl.col("sender").drop_nulls().n_unique(),
                manual=(pl.col("input_type") == "MANUAL").sum(),
                off_hours=((t.dt.hour() < 5) | (t.dt.weekday() >= 6)).sum())
           .join(max_in_window("10m", "max_in_10m"), on=a, how="left")
           .join(max_in_window("1h", "max_in_1h"), on=a, how="left")
           .join(top_amount, on=a, how="left")
           .with_columns(same_amount_share=(pl.col("top_amount_count") / pl.col("small_credits")).round(2)))

    typical = acc["small_credits"].median() or 1
    enough = pl.col("small_credits") >= T["MIN_FOR_PATTERN"]
    rules = {
        "Many small credits":           pl.col("small_credits") >= T["MANY_SMALL"],
        "Small credits add up":         pl.col("small_total") >= T["SMALL_TOTAL"],
        "Burst within 10 min":          pl.col("max_in_10m") >= T["BURST_10M"],
        "Burst within 1 hour":          pl.col("max_in_1h") >= T["BURST_1H"],
        "Credits arrive every few min": enough & (pl.col("median_gap_min") <= T["FAST_GAP_MIN"]),
        "All in a short time span":     (pl.col("small_credits") >= T["CONCENTRATED_COUNT"])
                                        & (pl.col("span_minutes") <= T["CONCENTRATED_SPAN_MIN"]),
        "Same small amount repeated":   enough & (pl.col("same_amount_share") >= T["SAME_AMOUNT_SHARE"]),
        "Kept just under the limit":    pl.col("near_cap") >= T["NEAR_CAP_COUNT"],
        "Small credits from many ledgers": enough & (pl.col("ledgers") >= T["MANY_LEDGERS"]),
        "Many different senders":       enough & (pl.col("senders") >= T["MANY_SENDERS"]),
        "Small manual postings":        pl.col("manual") >= T["MANUAL_COUNT"],
        "Off-hours credits":            pl.col("off_hours") >= T["OFF_HOURS_COUNT"],
        "Far above typical account":    enough & (pl.col("small_credits") >= T["TIMES_TYPICAL"] * typical),
    }
    risky = (acc.with_columns(
                 pattern_flags=pl.concat_list([pl.when(cond.fill_null(False)).then(pl.lit(n))
                                               for n, cond in rules.items()]).list.drop_nulls())
                .with_columns(pattern_count=pl.col("pattern_flags").list.len())
                .filter(pl.col("pattern_count") > 0)
                .sort(["pattern_count", "small_credits", "small_total"], descending=True))
    return risky, rules


def _repeated_amounts(df):
    rep = df.filter((pl.col("credited") >= T["REPEAT_MIN_AMOUNT"])
                    & ((pl.col("credited") % T["ROUND_TO"]) == 0))
    by_amount = (rep.group_by("credited")
                    .agg(times=pl.len(), senders=pl.col("sender").drop_nulls().n_unique(),
                         accounts=pl.col("credit_account").n_unique())
                    .filter(pl.col("times") >= T["REPEAT_MIN"]).sort("times", descending=True))
    by_sender = (rep.filter(pl.col("sender").is_not_null())
                    .group_by("sender", "credited")
                    .agg(times=pl.len(), accounts=pl.col("credit_account").n_unique(),
                         account_list=pl.col("credit_account").unique().sort().str.join(", "),
                         first=pl.col("txn_datetime").min(), last=pl.col("txn_datetime").max())
                    .filter(pl.col("times") >= T["REPEAT_MIN"]).sort("times", descending=True))
    sender_trail = (rep.join(by_sender.select("sender", "credited"), on=["sender", "credited"])
                       .sort("sender", "credited", "txn_datetime")
                       .with_columns(mins_since_prev=(pl.col("txn_datetime") - pl.col("txn_datetime")
                                     .shift(1).over("sender", "credited")).dt.total_minutes())
                       .select("sender", "credited", "credit_account", "txn_datetime",
                               "mins_since_prev", "debit_ledger", "narration", "txn_ref"))
    return [
        Check("Repeated round amount", f"Round amounts of {T['REPEAT_MIN_AMOUNT']:,}+ seen "
              f"{T['REPEAT_MIN']}+ times across all accounts.", by_amount, "amount"),
        Check("Sender repeats amount", f"One sender (from the narration) sending the same round "
              f"amount {T['REPEAT_MIN']}+ times.", by_sender, "sender"),
        Check("Sender repeat trail", "Every transaction behind 'Sender repeats amount', in time order.",
              sender_trail, "transaction"),
    ]


def _reused_refs(df):
    reused = (df.filter(pl.col("external_ref").is_not_null() & (pl.col("external_ref") != ""))
                .filter(pl.len().over("external_ref") > 1)
                .sort("external_ref", "txn_datetime")
                .select("external_ref", "credit_account", "credited", "txn_datetime",
                        "debit_ledger", "txn_ref", "narration", "SOURCE_FILE"))
    return Check("Reused external reference",
                 "The same external reference on more than one transaction "
                 "(possible duplicate or replayed payment).", reused, "transaction")


def _anomalies(df):
    try:
        from sklearn.ensemble import IsolationForest
    except ImportError:
        return None, "ℹ️ Anomaly scoring skipped: install scikit-learn to enable it."
    if df.height < 50:
        return None, "ℹ️ Anomaly scoring skipped: fewer than 50 transactions."
    t, a = pl.col("txn_datetime"), "credit_account"
    feat = (df.sort(a, "txn_datetime")
              .with_columns(
                  f_log_amount=pl.col("credited").log1p(),
                  f_hour=t.dt.hour().cast(pl.Float64),
                  f_weekend=(t.dt.weekday() >= 6).cast(pl.Float64),
                  f_manual=(pl.col("input_type") == "MANUAL").cast(pl.Float64),
                  f_round=((pl.col("credited") % 100) == 0).cast(pl.Float64),
                  f_backdated=(pl.col("value_date") != pl.col("booking_date")).fill_null(False).cast(pl.Float64),
                  f_acct_credits=pl.len().over(a).cast(pl.Float64).log1p(),
                  f_acct_total=pl.col("credited").sum().over(a).log1p(),
                  f_same_amount=pl.len().over(a, "credited").cast(pl.Float64),
                  f_mins_prev=(t - t.shift(1).over(a)).dt.total_minutes().cast(pl.Float64)
                                .fill_null(1e5).clip(0, 1e5).log1p(),
                  f_ledgers=pl.col("debit_ledger").n_unique().over(a).cast(pl.Float64),
              ))
    fcols = [c for c in feat.columns if c.startswith("f_")]
    X = feat.select(fcols).fill_null(0).to_numpy()
    model = IsolationForest(n_estimators=300, contamination=T["ANOMALY_SHARE"], random_state=42)
    model.fit(X)
    scored = feat.with_columns(risk_score=pl.Series(-model.score_samples(X)).round(3),
                               is_anomaly=pl.Series(model.predict(X) == -1))
    out = (scored.filter("is_anomaly").sort("risk_score", descending=True)
                 .select("risk_score", "credit_account", "txn_datetime", "credited", "input_type",
                         "debit_ledger", "sender", "narration", "txn_ref"))
    return out, None


def analyse(df: pl.DataFrame) -> ReviewResult:
    notes = []
    checks = _account_checks(df)
    risky, _ = _structuring(df)
    checks.append(Check(
        "Small-credit pattern",
        f"Accounts receiving credits of {T['SMALL_MAX']:,} or less in a structuring pattern "
        "(bursts, near the cap, many senders/ledgers, off-hours...). pattern_flags lists which.",
        risky.with_columns(pl.col("pattern_flags").list.join("; ")) if risky.height else risky))
    checks += _repeated_amounts(df)
    checks.append(_reused_refs(df))
    anomalies, note = _anomalies(df)
    if note:
        notes.append(note)

    # ---- one row per flagged account, with every reason
    reasons = []
    for chk in checks:
        if chk.level == "account" and chk.result.height and "credit_account" in chk.result.columns:
            if chk.name == "Small-credit pattern":
                reasons.append(risky.select("credit_account",
                                            reason=pl.concat_str([pl.lit("Pattern: "),
                                                                  pl.col("pattern_flags").list.join(", ")])))
            else:
                reasons.append(chk.result.select("credit_account").unique()
                                  .with_columns(reason=pl.lit(chk.name)))
    ref_check = next(c for c in checks if c.name == "Reused external reference")
    if ref_check.result.height:
        reasons.append(ref_check.result.select("credit_account").unique()
                                       .with_columns(reason=pl.lit("Reused external reference")))
    if anomalies is not None and anomalies.height:
        reasons.append(anomalies.select("credit_account").unique()
                                .with_columns(reason=pl.lit("Anomalous transaction")))

    base = df.group_by("credit_account").agg(
        credits=pl.len(), total_credited=pl.col("credited").sum().round(2),
        first_credit=pl.col("txn_datetime").min(), last_credit=pl.col("txn_datetime").max(),
        ledgers=pl.col("debit_ledger").n_unique(), senders=pl.col("sender").drop_nulls().n_unique())
    if reasons:
        r = pl.concat(reasons).group_by("credit_account").agg(
            indicator_count=pl.len(), reasons=pl.col("reason").sort().str.join("; "))
        flagged = (r.join(base, on="credit_account", how="left")
                    .select("credit_account", "indicator_count", "credits", "total_credited",
                            "first_credit", "last_credit", "ledgers", "senders", "reasons")
                    .sort(["indicator_count", "total_credited"], descending=True))
    else:
        flagged = base.head(0).with_columns(indicator_count=pl.lit(0), reasons=pl.lit(""))

    total = df["credited"].sum()
    n_acc = df["credit_account"].n_unique()
    strong = flagged.filter(pl.col("indicator_count") >= 2).height if flagged.height else 0
    overview = {
        "Transactions": (compact(df.height), f"{df.height:,} transactions"),
        "Total credited (GHS)": (compact(total), f"GHS {total:,.2f}"),
        "Accounts credited": (compact(n_acc), f"{n_acc:,} accounts"),
        "Flagged, 2+ indicators": (compact(strong),
                                   f"{strong:,} of {n_acc:,} accounts ({strong / max(n_acc, 1):.1%}). "
                                   f"{flagged.height:,} accounts have at least 1 indicator."),
    }
    first, last = df["txn_datetime"].min(), df["txn_datetime"].max()
    period = (f"Period: {first:%d %b %Y %H:%M} → {last:%d %b %Y %H:%M} · "
              f"{df['SOURCE_FILE'].n_unique()} file(s) · "
              f"{flagged.height:,} accounts with at least one indicator")
    tx = df.select("credit_account", "txn_datetime", "credited", "input_type", "dr_cr",
                   "debit_ledger", "sender", "narration", "booking_date", "value_date",
                   "external_ref", "external_ref_2", "txn_ref", "balance_on_ledger", "SOURCE_FILE")
    return ReviewResult(transactions=tx, flagged_accounts=flagged, checks=checks,
                        anomalies=anomalies, notes=notes, overview=overview,
                        period=period)


SPEC = ReviewSpec(
    id="gip_review",
    title="GIP Trans Review",
    icon="🔎",
    category="Payments & interbank",
    summary="Review the T24 GhIPSS Instant Pay credit files for unusual activity",
    status="live",
    version=3,
    source_description="GIP transaction files ('*'-separated, no header). Select one or more.",
    file_types=["txt", "csv", "dat"],
    loader=load_gip,
    analyse=analyse,
    thresholds=T,
    checks_doc=[
        "**Account checks (all credits):** large totals, many credits, splitting just under 6,000, "
        "many debit ledgers, manual postings, the same amount repeated, rapid credits within 10 minutes, "
        "round amounts, back-dating, and an account taking a large share of one ledger's outflow.",
        "**Small-credit pattern:** credits of 2,700 or less, checked for bursts, near-cap amounts, "
        "very short gaps, many senders or ledgers, off-hours timing and volume far above a typical account.",
        "**Repeated round amounts:** the same round amount appearing again and again, overall and per sender "
        "(sender = text after 'FROM' in the narration).",
        "**Reused external reference:** the same external reference on more than one transaction.",
        "**Anomalies:** an Isolation Forest model scores each transaction; the most unusual ~3% are listed.",
        "Every flagged account is a lead for review, not a conclusion.",
    ],
)
