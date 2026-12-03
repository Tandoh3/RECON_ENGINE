"""
Shared loading and checks for the MTN MoMo Inward and Outward review widgets.

Input: MTN MoMo partner-portal statements of the bank's OVA wallets (CSV with any
delimiter, or Excel), with the portal's columns: Id, External id, Date, Status, Type,
From, From account, From name, …, To, To account, To name, …, To message,
Initiated by, …, Amount, Balance, …, Original transaction.

  Inward  (wallet -> bank, "Push"): the customer's MoMo wallet is in From.
  Outward (bank -> wallet, "Pull"): the customer's MoMo wallet is in To.
"""
from __future__ import annotations

import re

import polars as pl

from core.generic import number_expr, read_file, stack
from core.review import Check, ReviewResult, compact
from recons.gip_channel import _datetime, flag_table, isolation_scores, max_in_window, near_threshold, reason

FIELDS = {   # portal header (lower case) -> our name; the first column with that name is used
    "id": "txn_id", "external id": "external_id", "date": "date_raw", "status": "status", "type": "type",
    "from": "from_raw", "from account": "from_account", "from name": "from_name",
    "to": "to_raw", "to account": "to_account", "to name": "to_name", "to message": "to_message",
    "initiated by": "initiated_raw", "from / fee": "fee", "amount": "amount_raw", "balance": "balance",
    "original transaction": "original_txn",
}
REQUIRED = ["txn_id", "date_raw", "status", "from_raw", "to_raw", "amount_raw"]
SCI = r"^[0-9](\.[0-9]+)?[eE]\+?[0-9]+$"

T_BASE = {
    "LARGE_TOTAL": 20_000, "MANY_COUNT": 10, "TIMES_TYPICAL": 5, "TYPICAL_MIN": 10,
    "BURST_10M": 3, "BURST_1H": 6,
    "SAME_AMOUNT_TIMES": 3, "ROUND_MIN": 1_000, "ROUND_TO": 100, "ROUND_COUNT": 3,
    "THRESHOLDS": [1_000, 2_000, 5_000, 10_000, 20_000, 50_000], "NEAR_SHARE": 0.05, "NEAR_COUNT": 2,
    "SPLIT_LOW": 5_000, "SPLIT_HIGH": 5_999.99, "SPLIT_COUNT": 2,
    "OFF_HOURS_END": 5, "OFF_HOURS_COUNT": 2, "DUP_WINDOW_MIN": 10,
    "FAILED_COUNT": 3, "REVERSAL_COUNT": 2,
    "NAME_WALLETS": 3,             # one name on this many different wallets on the same day
    "SMALL_MAX": 2_700, "NEAR_CAP_MIN": 1_800, "MANY_SMALL": 10, "SMALL_TOTAL": 10_000,
    "FAST_GAP_MIN": 5, "MIN_FOR_PATTERN": 5,
    "ANOMALY_SHARE": 0.03,
}


def _num_id(col, kind):
    """'FRI:233248468883/MSISDN' -> '233248468883'; 'FRI:90314177/MM' -> '90314177'."""
    s = pl.col(col).cast(pl.String).str.strip_chars()
    inner = s.str.extract(r"^(?:FRI|ID):([^/]+)", 1)
    return pl.coalesce(inner, s.str.replace(r"\.0+$", "")).replace("", None)


def _name(col):
    return (pl.col(col).cast(pl.String).str.strip_chars().str.to_uppercase()
              .str.replace_all(r"\s+", " ").replace("", None))


def load_mtn_channel(files):
    frames, msgs = [], []
    for fname, raw in files:
        try:
            got = read_file(raw, fname, {"header": True})
            frames += got
            msgs += [f"✅ {lbl}: {d.height:,} rows" for lbl, d in got]
        except Exception as e:
            msgs.append(f"❌ {fname}: {e}")
    if not frames:
        raise ValueError("No file could be read. " + " | ".join(msgs))
    df = stack(frames)
    rename, seen = {}, set()
    for c in df.columns:
        key = re.sub(r"\s+", " ", c.strip().lower())
        if key in FIELDS and FIELDS[key] not in seen:
            rename[c] = FIELDS[key]
            seen.add(FIELDS[key])
    df = df.rename(rename)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"Missing columns {missing}. Is this an MTN portal statement? File has {df.columns[:20]}")
    for c in FIELDS.values():
        if c not in df.columns:
            df = df.with_columns(pl.lit(None, pl.String).alias(c))
    df = df.filter(pl.col("txn_id").cast(pl.String).str.strip_chars().fill_null("") != "")

    sci = df.select([pl.col(c).cast(pl.String).str.strip_chars().str.contains(SCI).sum().alias(c)
                     for c in ["txn_id", "from_raw", "to_raw"]]).row(0, named=True)
    status = pl.col("status").cast(pl.String).str.strip_chars().str.to_uppercase()
    typ = pl.col("type").cast(pl.String).str.to_uppercase().fill_null("")
    df = df.with_columns(
        txn_id=pl.col("txn_id").cast(pl.String).str.strip_chars().str.replace(r"\.0+$", ""),
        from_msisdn=_num_id("from_raw", "msisdn"), to_msisdn=_num_id("to_raw", "msisdn"),
        from_account=_num_id("from_account", "mm"), to_account=_num_id("to_account", "mm"),
        from_name=_name("from_name"), to_name=_name("to_name"),
        initiator=_num_id("initiated_raw", "msisdn"),
        signed_amount=number_expr("amount_raw"),
        fee=number_expr("fee").abs().fill_null(0.0),
        txn_time=_datetime("date_raw"),
        status=pl.col("status").cast(pl.String).str.strip_chars(),
        moved=status.is_in(["SUCCESSFUL", "SUCCESS", "COMPLETED"]),
        failed=status.is_in(["FAILED", "REJECTED", "DECLINED", "ERROR", "CANCELLED", "EXPIRED"]),
        reversal=typ.str.contains("REVERS") | typ.str.contains("REFUND")
                 | (pl.col("original_txn").cast(pl.String).str.strip_chars().fill_null("") != ""),
        bank_account_in_message=pl.col("to_message").cast(pl.String).str.extract(r"(\d{10,16})", 1),
    ).with_columns(amount=pl.col("signed_amount").abs())
    dupes = df.height - df.unique(subset=["txn_id"]).height
    if dupes:
        df = df.unique(subset=["txn_id"], keep="first", maintain_order=True)
        msgs.append(f"ℹ️ {dupes:,} rows with an Id already seen (overlapping files) removed")
    bad = df["amount"].null_count()
    if bad:
        msgs.append(f"⚠️ {bad:,} rows with an unreadable amount ignored")
        df = df.filter(pl.col("amount").is_not_null())
    lost = {k: v for k, v in sci.items() if v}
    if lost:
        msgs.append("!Ids or phone numbers are in scientific notation (" + ", ".join(
            f"{v:,} in {k}" for k, v in lost.items()) + ", e.g. 2.33248E+11): Excel shortened them when the file "
            "was saved as CSV, so different wallets look the same. Upload the original portal export or Excel file.")
    no_time = df["txn_time"].null_count()
    if no_time:
        msgs.append(f"!{no_time:,} Date values could not be read as a date and time; timing checks skip them.")
    return df, msgs


# ------------------------------------------------------------------ analysis
def analyse_mtn(df: pl.DataFrame, d: dict) -> ReviewResult:
    """d: direction ('inward'|'outward'), T, extra(df, ctx). The customer's wallet is
    From (inward) or To (outward)."""
    T, inward = d["T"], d["direction"] == "inward"
    W, NAME = ("from_msisdn", "from_name") if inward else ("to_msisdn", "to_name")
    noun, nouns = ("push", "pushes") if inward else ("pull", "pulls")
    c, t = pl.col("amount"), pl.col("txn_time")
    df = df.with_columns(wallet=pl.col(W), wallet_name=pl.col(NAME))
    E = "wallet"
    # the bank's own service numbers initiate most rows; anyone else initiating is a third party
    share = df.group_by("initiator").len().with_columns(s=pl.col("len") / df.height)
    system = share.filter(pl.col("s") >= 0.2)["initiator"].drop_nulls().to_list()
    df = df.with_columns(third_party=pl.col("initiator").is_not_null() & (pl.col("initiator") != pl.col(E))
                         & ~pl.col("initiator").is_in(system))
    mv = df.filter(pl.col("moved") & ~pl.col("reversal"))
    timed = mv.filter(t.is_not_null()).sort(E, "txn_time")
    checks, reasons, notes = [], [], []

    def add(name, text, result, level="wallet", why=None, ent=E):
        checks.append(Check(name, text, result, level))
        if why:
            reasons.append(reason(result, ent, why))

    # ---- value and volume
    add("Large total", f"Wallets moving GHS {T['LARGE_TOTAL']:,}+ in successful {nouns}.",
        mv.group_by(E).agg(name=pl.col("wallet_name").first(), value=c.sum().round(2), count=pl.len())
          .filter(pl.col("value") >= T["LARGE_TOTAL"]).sort("value", descending=True), why="Large total")
    add(f"Many {nouns}", f"{T['MANY_COUNT']}+ successful {nouns} by one wallet.",
        mv.group_by(E).agg(name=pl.col("wallet_name").first(), count=pl.len(), value=c.sum().round(2))
          .filter(pl.col("count") >= T["MANY_COUNT"]).sort("count", descending=True), why=f"Many {nouns}")
    typical = mv.group_by(E).len()["len"].median() or 1
    add("Far above a typical wallet", f"{T['TIMES_TYPICAL']}× the typical number of {nouns} (typical = "
        f"{typical:g}) and at least {T['TYPICAL_MIN']}.",
        mv.group_by(E).agg(count=pl.len(), value=c.sum().round(2))
          .filter((pl.col("count") >= T["TIMES_TYPICAL"] * typical) & (pl.col("count") >= T["TYPICAL_MIN"]))
          .sort("count", descending=True), why="Far above a typical wallet")
    burst = (max_in_window(timed, E, "10m", "max_in_10m")
             .join(max_in_window(timed, E, "1h", "max_in_1h"), on=E, how="full", coalesce=True)
             .filter((pl.col("max_in_10m") >= T["BURST_10M"]) | (pl.col("max_in_1h") >= T["BURST_1H"]))
             .sort("max_in_1h", descending=True))
    add(f"Rapid {nouns}", f"{T['BURST_10M']}+ {nouns} within 10 minutes, or {T['BURST_1H']}+ within an hour.",
        burst, why=f"Rapid {nouns}")

    # ---- amounts
    add("Same amount repeated", f"The same amount {T['SAME_AMOUNT_TIMES']}+ times by one wallet.",
        mv.group_by(E, "amount").agg(times=pl.len(), first=t.min(), last=t.max())
          .filter(pl.col("times") >= T["SAME_AMOUNT_TIMES"]).sort("times", descending=True),
        why="Same amount repeated")
    add("Round amounts", f"{T['ROUND_COUNT']}+ {nouns} of GHS {T['ROUND_MIN']:,}+ in multiples of {T['ROUND_TO']}.",
        mv.filter((c >= T["ROUND_MIN"]) & ((c % T["ROUND_TO"]) == 0)).group_by(E)
          .agg(round_count=pl.len(), value=c.sum().round(2))
          .filter(pl.col("round_count") >= T["ROUND_COUNT"]).sort("round_count", descending=True),
        why="Round amounts")
    add("Just under a threshold", f"{T['NEAR_COUNT']}+ {nouns} within {T['NEAR_SHARE']:.0%} below "
        + ", ".join(f"{x:,}" for x in T["THRESHOLDS"]) + ": splitting to stay under a MoMo or bank limit.",
        mv.filter(near_threshold(c, T["THRESHOLDS"], T["NEAR_SHARE"])).group_by(E)
          .agg(just_under=pl.len(), amounts=c.sort().cast(pl.String).str.join(", "))
          .filter(pl.col("just_under") >= T["NEAR_COUNT"]).sort("just_under", descending=True),
        why="Just under a threshold")
    add("Split just under 6,000", f"{T['SPLIT_COUNT']}+ {nouns} between {T['SPLIT_LOW']:,} and {T['SPLIT_HIGH']:,}.",
        mv.filter(c.is_between(T["SPLIT_LOW"], T["SPLIT_HIGH"])).group_by(E)
          .agg(split=pl.len(), value=c.sum().round(2))
          .filter(pl.col("split") >= T["SPLIT_COUNT"]).sort("split", descending=True), why="Split just under 6,000")

    # ---- small-amount structuring pattern
    small = (timed.filter(c <= T["SMALL_MAX"])
                  .with_columns(gap=(t - t.shift(1).over(E)).dt.total_minutes()))
    if small.height:
        pat = (small.group_by(E).agg(small_count=pl.len(), small_total=c.sum().round(2),
                                     near_cap=c.is_between(T["NEAR_CAP_MIN"], T["SMALL_MAX"]).sum(),
                                     median_gap_min=pl.col("gap").median())
                    .join(max_in_window(small, E, "1h", "max_in_1h"), on=E, how="left"))
        enough = pl.col("small_count") >= T["MIN_FOR_PATTERN"]
        rules = {f"Many small {nouns}": pl.col("small_count") >= T["MANY_SMALL"],
                 "Small amounts add up": pl.col("small_total") >= T["SMALL_TOTAL"],
                 "Kept just under the cap": pl.col("near_cap") >= 3,
                 "Every few minutes": enough & (pl.col("median_gap_min") <= T["FAST_GAP_MIN"]),
                 "Burst within 1 hour": pl.col("max_in_1h") >= T["BURST_1H"]}
        risky = (pat.with_columns(pattern_flags=pl.concat_list(
                        [pl.when(v.fill_null(False)).then(pl.lit(k)) for k, v in rules.items()]).list.drop_nulls())
                    .with_columns(pattern_count=pl.col("pattern_flags").list.len())
                    .filter(pl.col("pattern_count") >= 2).sort("pattern_count", descending=True))
        add(f"Small-{noun} pattern", f"{nouns.capitalize()} of GHS {T['SMALL_MAX']:,} or less in a structuring "
            "pattern (2+ of: many, adding up, near the cap, every few minutes, bursts).",
            risky.with_columns(pl.col("pattern_flags").list.join("; ")))
        if risky.height:
            reasons.append(risky.select(pl.col(E), reason=pl.concat_str(
                [pl.lit("Pattern: "), pl.col("pattern_flags").list.join(", ")])))

    # ---- timing and duplicates
    add(f"Off-hours {nouns}", f"{T['OFF_HOURS_COUNT']}+ {nouns} between 00:00 and 0{T['OFF_HOURS_END'] - 1}:59.",
        timed.filter(t.dt.hour() < T["OFF_HOURS_END"]).group_by(E)
             .agg(off_hours=pl.len(), value=c.sum().round(2), first=t.min())
             .filter(pl.col("off_hours") >= T["OFF_HOURS_COUNT"]).sort("off_hours", descending=True),
        why=f"Off-hours {nouns}")
    add(f"Possible duplicate {noun}", f"Same wallet and amount, successful twice within {T['DUP_WINDOW_MIN']} minutes.",
        timed.sort(E, "amount", "txn_time")
             .with_columns(mins_since_same=(t - t.shift(1).over(E, "amount")).dt.total_minutes())
             .filter(pl.col("mins_since_same") <= T["DUP_WINDOW_MIN"])
             .select(E, "wallet_name", "amount", "txn_time", "mins_since_same", "txn_id", "external_id"),
        "transaction", why=f"Possible duplicate {noun}")

    # ---- failures, reversals, identity
    add("Many failed attempts", f"{T['FAILED_COUNT']}+ failed {nouns} on one wallet.",
        df.filter(pl.col("failed")).group_by(E)
          .agg(name=pl.col("wallet_name").first(), failed=pl.len(), value_tried=c.sum().round(2),
               first=t.min(), last=t.max())
          .filter(pl.col("failed") >= T["FAILED_COUNT"]).sort("failed", descending=True), why="Many failed attempts")
    rev = df.filter(pl.col("reversal")).select(E, "wallet_name", "amount", "txn_time", "type", "status",
                                               "original_txn", "txn_id")
    add("Reversals and refunds", f"Reversed or refunded {nouns}; wallets with {T['REVERSAL_COUNT']}+ are flagged.",
        rev, "transaction")
    reasons.append(reason(rev.filter(pl.len().over(E) >= T["REVERSAL_COUNT"]), E, "Repeated reversals"))
    names = (mv.filter(pl.col("wallet_name").is_not_null() & t.is_not_null())
               .with_columns(day=t.dt.date())
               .group_by("wallet_name", "day").agg(wallets=pl.col(E).n_unique(),
                                                   wallet_list=pl.col(E).unique().sort().str.join(", "),
                                                   value=c.sum().round(2), count=pl.len())
               .filter(pl.col("wallets") >= T["NAME_WALLETS"]).sort("wallets", descending=True))
    add("One name on several wallets", f"The same name on {T['NAME_WALLETS']}+ different wallets active on the "
        "same day: one person cycling SIMs, or a borrowed identity. Common names can match by chance, so check "
        "the wallets' details. Every wallet is flagged.", names, "name")
    if names.height:
        reasons.append(mv.with_columns(day=t.dt.date()).join(names.select("wallet_name", "day"),
                                                             on=["wallet_name", "day"]).select(E).unique()
                         .with_columns(reason=pl.lit("Name used on several wallets")))

    # ---- direction-specific checks
    d["extra"](df, {"E": E, "T": T, "mv": mv, "timed": timed, "add": add, "reasons": reasons})

    # ---- machine learning
    anom = None
    if timed.height >= 50:
        feat = timed.with_columns(
            f_amount=c.log1p(), f_hour=t.dt.hour().cast(pl.Float64), f_weekend=(t.dt.weekday() >= 6).cast(pl.Float64),
            f_round=((c % 100) == 0).cast(pl.Float64), f_count=pl.len().over(E).cast(pl.Float64).log1p(),
            f_total=c.sum().over(E).log1p(), f_same=pl.len().over(E, "amount").cast(pl.Float64),
            f_gap=(t - t.shift(1).over(E)).dt.total_minutes().cast(pl.Float64).fill_null(1e5).clip(0, 1e5).log1p(),
            f_third=pl.col("third_party").cast(pl.Float64),
        ).join(df.group_by(E).agg(f_failed=pl.col("failed").sum().cast(pl.Float64),
                                  f_rev=pl.col("reversal").sum().cast(pl.Float64)), on=E, how="left")
        cols = [x for x in feat.columns if x.startswith("f_")]
        sc = isolation_scores(feat, cols, T["ANOMALY_SHARE"])
        if sc is None:
            notes.append("ℹ️ Machine-learning scoring skipped: install scikit-learn to enable it.")
        else:
            anom = (feat.with_columns(risk_score=sc[0], is_anomaly=sc[1]).filter("is_anomaly")
                        .sort("risk_score", descending=True)
                        .select("risk_score", E, "wallet_name", "txn_time", "amount", "initiator", "to_message",
                                "txn_id", "external_id"))
            reasons.append(reason(anom, E, f"Anomalous {noun} (ML)"))
    else:
        notes.append("ℹ️ Anomaly scoring skipped: fewer than 50 successful transactions with a time.")

    base = df.group_by(E).agg(
        name=pl.col("wallet_name").drop_nulls().first(), attempts=pl.len(), successful=pl.col("moved").sum(),
        value=c.filter(pl.col("moved") & ~pl.col("reversal")).sum().round(2), failed=pl.col("failed").sum(),
        reversals=pl.col("reversal").sum(), first=t.min(), last=t.max())
    flagged = flag_table(base, E, reasons, ["name", "value", "attempts", "successful", "failed", "reversals",
                                            "first", "last"])
    strong = flagged.filter(pl.col("indicator_count") >= 2).height
    n = df[E].n_unique()
    fails = df.filter(~pl.col("moved"))
    overview = {
        "Transactions": (compact(df.height), f"{df.height:,} rows; {mv.height:,} successful {nouns}"),
        "Successful value (GHS)": (compact(mv["amount"].sum()), f"GHS {mv['amount'].sum():,.2f}"),
        "Not successful": (compact(fails.height), ", ".join(
            f"{k} {v}" for k, v in fails.group_by("status").len().sort("len", descending=True).rows()) or "none"),
        "Wallets": (compact(n), f"{n:,} customer wallets"),
        "Flagged, 2+ indicators": (compact(strong), f"{strong:,} of {n:,}; {flagged.height:,} with at least 1"),
    }
    tt = df["txn_time"].drop_nulls()
    period = ((f"Period: {tt.min():%d %b %Y %H:%M} → {tt.max():%d %b %Y %H:%M} · " if tt.len() else "")
              + f"{df['SOURCE'].n_unique()} file(s) · bank side: "
              + ", ".join(df.select(pl.col("to_name" if inward else "from_name")).drop_nulls().unique()
                            .to_series().to_list()[:3]))
    tx = df.select(E, "wallet_name", "txn_time", "amount", "status", "type", "from_name", "to_name", "to_message",
                   "initiator", "fee", "txn_id", "external_id", "original_txn", "SOURCE").sort(E, "txn_time",
                                                                                                  nulls_last=True)
    not_ok = (df.filter(~pl.col("moved") | pl.col("reversal"))
                .select("status", "type", E, "wallet_name", "amount", "txn_time", "txn_id", "external_id",
                        "original_txn").sort("status", "txn_time"))
    return ReviewResult(transactions=tx, flagged_accounts=flagged, checks=checks, anomalies=anom, notes=notes,
                        overview=overview, period=period,
                        extra_tabs=[("Failed, pending and reversed", "Every row that did not complete normally: "
                                     "failed, pending or reversed. Pending items need follow-up with MTN.", not_ok)])
