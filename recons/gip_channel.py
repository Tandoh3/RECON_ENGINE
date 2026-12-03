"""
Shared loading and checks for the GIP Inward and GIP Outward review widgets.

File layout (CSV/TXT with any delimiter, or Excel), one header row:
  Reference | FI Code | FI Name | Txn Type | Src Account Number | Dest Account Number |
  Action Code | Action Code Desc | Amount | Transaction Date
Header names are matched loosely ("Inward Reference" counts as Reference).
"""
from __future__ import annotations

import re
from datetime import datetime

import polars as pl

from core.generic import number_expr, read_file, stack
from core.review import Check

CANON = {
    "reference": "reference", "inward reference": "reference", "outward reference": "reference",
    "fi code": "fi_code", "fi name": "fi_name", "txn type": "txn_type", "transaction type": "txn_type",
    "src account number": "src_account", "source account number": "src_account", "src account": "src_account",
    "dest account number": "dest_account", "destination account number": "dest_account",
    "dest account": "dest_account",
    "action code": "action_code", "action code desc": "action_desc",
    "action code description": "action_desc",
    "amount": "amount", "transaction date": "txn_date_raw", "transaction date time": "txn_date_raw",
    "transaction datetime": "txn_date_raw",
}
REQUIRED = ["reference", "src_account", "dest_account", "action_desc", "amount", "txn_date_raw"]

# Institution type from FI Name: a wallet (mobile money), a fintech or aggregator, or a bank
WALLET_WORDS = ["MOBILE MONEY", "MOMO", "MTN", "TELECEL", "VODAFONE", "AIRTELTIGO", "AIRTEL", "TIGO",
                "AT MONEY", "G-MONEY", "GMONEY", "ZEEPAY", "WALLET", "CASH"]
FINTECH_WORDS = ["PAYSTACK", "HUBTEL", "EXPRESSPAY", "FLUTTERWAVE", "INTERPAY", "SLYDEPAY", "KOWRI",
                 "PAYSWITCH", "THETELLER", "IT CONSORTIUM", "NSANO", "PAYANGEL", "XPRESS", "MAZZUMA"]


def fi_type_expr(col: str = "fi_name") -> pl.Expr:
    n = pl.col(col).cast(pl.String).str.to_uppercase().fill_null("")
    wallet = pl.any_horizontal([n.str.contains(w, literal=True) for w in WALLET_WORDS])
    fintech = pl.any_horizontal([n.str.contains(w, literal=True) for w in FINTECH_WORDS])
    return (pl.when(fintech).then(pl.lit("Fintech"))
              .when(wallet).then(pl.lit("Wallet"))
              .when(n == "").then(pl.lit("Unknown"))
              .otherwise(pl.lit("Bank")))
SCI = r"^[0-9](\.[0-9]+)?[eE]\+?[0-9]+$"
DT_FORMATS = ["%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S%.f",
              "%Y-%m-%dT%H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M:%S",
              "%d-%m-%Y %H:%M", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%y %I.%M.%S%.f %p",
              "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M", "%Y%m%d%H%M%S"]


def _canon(name: str) -> str:
    n = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", name.lower())).strip()
    if n in CANON:
        return CANON[n]
    if n.endswith("reference"):
        return "reference"
    return re.sub(r"\s+", "_", n) or name


def _clean_id(col: str) -> pl.Expr:
    """Account or reference as text: '1400010119903.0' -> '1400010119903'."""
    return (pl.col(col).cast(pl.String).str.strip_chars().str.replace(r"^(\d+)\.0+$", "${1}")
              .replace("", None))


def _datetime(col: str) -> pl.Expr:
    s = pl.col(col).cast(pl.String).str.strip_chars()
    parsed = [s.str.strptime(pl.Datetime("ms"), f, strict=False) for f in DT_FORMATS]
    serial = (pl.when(s.str.contains(r"^\d{5}(\.\d+)?$"))       # Excel date number, e.g. 45985.61
                .then(pl.lit(datetime(1899, 12, 30)).cast(pl.Datetime("ms"))
                      + pl.duration(milliseconds=(s.cast(pl.Float64, strict=False) * 86_400_000).round(0)
                                    .cast(pl.Int64, strict=False))))
    return pl.coalesce(parsed + [serial])


def load_gip_channel(files):
    """Returns (df, messages). Data problems are listed in df's 'warnings' attribute via messages
    that start with '!'."""
    frames, msgs = [], []
    for name, raw in files:
        try:
            got = read_file(raw, name, {"header": True})
            frames += got
            msgs += [f"✅ {lbl}: {df.height:,} rows" for lbl, df in got]
        except Exception as e:
            msgs.append(f"❌ {name}: {e}")
    if not frames:
        raise ValueError("No file could be read. " + " | ".join(msgs))
    df = stack(frames)
    df = df.rename({c: _canon(c) for c in df.columns if c != "SOURCE"})
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"Missing columns {missing}. The file has {df.columns}")
    for c in ["fi_code", "fi_name", "txn_type", "action_code"]:
        if c not in df.columns:
            df = df.with_columns(pl.lit(None, pl.String).alias(c))
    df = df.filter(~pl.all_horizontal(pl.col(REQUIRED).cast(pl.String).str.strip_chars().fill_null("") == ""))

    sci = df.select([pl.col(c).cast(pl.String).str.strip_chars().str.contains(SCI).sum().alias(c)
                     for c in ["reference", "src_account", "dest_account"]]).row(0, named=True)
    time_only = df.select(pl.col("txn_date_raw").cast(pl.String).str.strip_chars()
                            .str.contains(r"^\d{1,2}:\d{2}(\.\d+)?$").sum()).item()

    desc = pl.col("action_desc").cast(pl.String).str.strip_chars().str.to_uppercase()
    code = pl.col("action_code").cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
    df = df.with_columns(
        reference=_clean_id("reference"), src_account=_clean_id("src_account"),
        dest_account=_clean_id("dest_account"),
        fi_code=_clean_id("fi_code"), fi_name=pl.col("fi_name").cast(pl.String).str.strip_chars(),
        action_code=code, action_desc=pl.col("action_desc").cast(pl.String).str.strip_chars(),
        amount=number_expr("amount").abs(),
        txn_time=_datetime("txn_date_raw"),
        approved=(desc == "APPROVED") | code.is_in(["0", "00", "000"]),
        system_defect=desc.str.contains("SYSTEM DEFECT") | desc.str.contains("SYSTEM ERROR"),
        fi_type=fi_type_expr("fi_name"),
    ).with_columns(
        # approved and system-defect transactions both went through: money moved
        moved=pl.col("approved") | pl.col("system_defect"),
        result=pl.when(pl.col("approved")).then(pl.lit("Approved"))
                 .otherwise(pl.col("action_desc").fill_null("Unknown")),
    )
    dupes = df.height - df.unique().height
    if dupes:
        df = df.unique(maintain_order=True)
        msgs.append(f"ℹ️ {dupes:,} identical rows across files removed")
    bad_amt = df["amount"].null_count()
    if bad_amt:
        msgs.append(f"⚠️ {bad_amt:,} rows with an unreadable amount were ignored")
        df = df.filter(pl.col("amount").is_not_null())

    warn = []
    lost = {k: v for k, v in sci.items() if v}
    if lost:
        warn.append("Account numbers or references are in scientific notation ("
                    + ", ".join(f"{v:,} in {k.replace('_', ' ')}" for k, v in lost.items())
                    + ", e.g. 1.40001E+12). Excel shortened them when the file was saved as CSV, so the "
                    "digits are lost and different accounts look the same. Upload the original Excel "
                    "file, or format these columns as Text before saving as CSV.")
    no_time = df["txn_time"].null_count()
    if no_time:
        if time_only:
            warn.append(f"{time_only:,} Transaction Date values show only minutes and seconds "
                        "(e.g. 14:01.0): that is how Excel displays a date-time formatted as mm:ss.0, "
                        "and the date and hour were lost when the file was saved. Timing checks "
                        "(bursts, off-hours, retries) were skipped for those rows. Upload the original "
                        "Excel file, or format the column as yyyy-mm-dd hh:mm:ss before saving.")
        else:
            warn.append(f"{no_time:,} Transaction Date values could not be read as a date and time; "
                        "timing checks skip those rows.")
    msgs += ["!" + w for w in warn]
    return df, msgs


# ------------------------------------------------------------------ helpers
def max_in_window(df, ent, period, name):
    d = df.filter(pl.col("txn_time").is_not_null()).sort(ent, "txn_time")
    if not d.height:
        return pl.DataFrame(schema={ent: pl.String, name: pl.UInt32})
    return (d.rolling(index_column="txn_time", period=period, group_by=ent)
             .agg(pl.len().alias("_n"))
             .group_by(ent).agg(pl.col("_n").max().alias(name)))


def near_threshold(amount: pl.Expr, thresholds, share) -> pl.Expr:
    return pl.any_horizontal([(amount >= x * (1 - share)) & (amount < x) for x in thresholds])


def isolation_scores(feat: pl.DataFrame, cols: list, share: float):
    """(risk_score, is_anomaly) Series, or None when scikit-learn is missing."""
    try:
        from sklearn.ensemble import IsolationForest
    except ImportError:
        return None
    X = feat.select(cols).fill_null(0).fill_nan(0).to_numpy()
    m = IsolationForest(n_estimators=300, contamination=share, random_state=42).fit(X)
    return pl.Series(-m.score_samples(X)).round(3), pl.Series(m.predict(X) == -1)


def reason(df_check, ent, text):
    if df_check is None or not df_check.height or ent not in df_check.columns:
        return None
    return df_check.select(pl.col(ent).cast(pl.String)).unique().with_columns(reason=pl.lit(text))


def flag_table(base: pl.DataFrame, ent: str, reasons: list, extra_cols: list):
    reasons = [r for r in reasons if r is not None and r.height]
    if not reasons:
        return base.head(0).with_columns(indicator_count=pl.lit(0, pl.UInt32), reasons=pl.lit(""))
    r = (pl.concat(reasons).unique().group_by(ent)
           .agg(indicator_count=pl.len(), reasons=pl.col("reason").sort().str.join("; ")))
    return (r.join(base.with_columns(pl.col(ent).cast(pl.String)), on=ent, how="left")
             .select([ent, "indicator_count"] + extra_cols + ["reasons"])
             .sort(["indicator_count", extra_cols[1] if len(extra_cols) > 1 else "indicator_count"],
                   descending=True))


def period_line(df):
    tt = df["txn_time"].drop_nulls()
    span = (f"Period: {tt.min():%d %b %Y %H:%M} → {tt.max():%d %b %Y %H:%M}" if tt.len()
            else "Period: unknown (no readable transaction times)")
    results = (df.group_by("result").len().sort("len", descending=True)
                 .select(pl.format("{} {}", pl.col("len"), pl.col("result")).alias("x"))["x"].to_list())
    return f"{span} · {df['SOURCE'].n_unique()} file(s) · " + ", ".join(results)


# ------------------------------------------------------------------ thresholds shared by both directions
BASE_T = {
    # account-level checks (from the GIP Transactions Review)
    "LARGE_TOTAL": 20_000,          # value moved (approved + system defect)
    "MANY_COUNT": 10,               # transactions moved by one account
    "SPLIT_LOW": 5_000, "SPLIT_HIGH": 5_999.99, "SPLIT_COUNT": 2,
    "MANY_INSTITUTIONS_DAY": 4,     # different institutions on one day
    "SAME_AMOUNT_TIMES": 3,
    "BURST_10M": 3, "BURST_1H": 6,
    "ROUND_MIN": 1_000, "ROUND_TO": 100, "ROUND_COUNT": 3,
    "FI_SHARE": 0.05, "FI_SHARE_MIN_TOTAL": 10_000,
    "THRESHOLDS": [1_000, 5_000, 10_000, 20_000, 50_000], "NEAR_SHARE": 0.05, "NEAR_COUNT": 2,
    "MANY_PARTNERS_DAY": 5,         # different counterparties on one day
    "OFF_HOURS_END": 5, "OFF_HOURS_COUNT": 2,
    "DUP_WINDOW_MIN": 10,
    "TIMES_TYPICAL": 5, "TYPICAL_MIN": 10,
    # small-transaction pattern (structuring / mule behaviour)
    "SMALL_MAX": 2_700, "NEAR_CAP_MIN": 1_800, "MANY_SMALL": 10, "SMALL_TOTAL": 10_000,
    "SMALL_BURST_10M": 3, "SMALL_BURST_1H": 6, "FAST_GAP_MIN": 5,
    "CONCENTRATED_COUNT": 10, "CONCENTRATED_SPAN_MIN": 120, "SAME_AMOUNT_SHARE": 0.5,
    "NEAR_CAP_COUNT": 3, "MIN_FOR_PATTERN": 5,
    # repeated round amounts
    "REPEAT_MIN": 3, "REPEAT_MIN_AMOUNT": 2_000,
    # system defects (they went through: the recon team vets each one)
    "SD_REPEAT": 2, "SD_TWIN_WINDOW_MIN": 30,
    # anomaly model
    "ANOMALY_SHARE": 0.03,
}


# ------------------------------------------------------------------ the checks
def analyse_channel(df: pl.DataFrame, d: dict):
    """d: E (our account column), CP (counterparty column), T (thresholds), words:
    noun/nouns ('transfer'), cp/cps ('beneficiary'), extra(df, ctx) -> direction-specific checks."""
    from core.review import Check, ReviewResult, compact

    E, CP, T = d["E"], d["CP"], d["T"]
    noun, nouns, cp, cps = d["noun"], d["nouns"], d["cp"], d["cps"]
    c, t = pl.col("amount"), pl.col("txn_time")
    mv = df.filter(pl.col("moved"))
    timed = mv.filter(t.is_not_null()).sort(E, "txn_time")
    day = t.dt.date()
    checks, reasons, notes = [], [], []

    def add(name, text, result, level="account", why=None, ent=E):
        checks.append(Check(name, text, result, level))
        if why:
            reasons.append(reason(result, ent, why))

    # ================================================================ value and volume
    add("Large total", f"Accounts moving GHS {T['LARGE_TOTAL']:,} or more (approved + system defect).",
        mv.group_by(E).agg(value=c.sum().round(2), count=pl.len())
          .filter(pl.col("value") >= T["LARGE_TOTAL"]).sort("value", descending=True), why="Large total")
    add(f"Many {nouns}", f"{T['MANY_COUNT']}+ {nouns} on one account.",
        mv.group_by(E).agg(count=pl.len(), value=c.sum().round(2))
          .filter(pl.col("count") >= T["MANY_COUNT"]).sort("count", descending=True), why=f"Many {nouns}")
    typical = mv.group_by(E).len()["len"].median() or 1
    add("Far above a typical account", f"{T['TIMES_TYPICAL']}× the typical number of {nouns} "
        f"(typical = {typical:g}) and at least {T['TYPICAL_MIN']}.",
        mv.group_by(E).agg(count=pl.len(), value=c.sum().round(2))
          .filter((pl.col("count") >= T["TIMES_TYPICAL"] * typical) & (pl.col("count") >= T["TYPICAL_MIN"]))
          .sort("count", descending=True), why="Far above a typical account")

    # ================================================================ speed
    burst = (max_in_window(timed, E, "10m", "max_in_10m")
             .join(max_in_window(timed, E, "1h", "max_in_1h"), on=E, how="full", coalesce=True)
             .filter((pl.col("max_in_10m") >= T["BURST_10M"]) | (pl.col("max_in_1h") >= T["BURST_1H"]))
             .sort("max_in_1h", descending=True))
    add(f"Rapid {nouns}", f"{T['BURST_10M']}+ {nouns} within 10 minutes, or {T['BURST_1H']}+ within an hour.",
        burst, why=f"Rapid {nouns}")

    # ================================================================ spread
    add(f"Many {cps} in a day", f"{T['MANY_PARTNERS_DAY']}+ different {cps} on one day.",
        mv.with_columns(day=day).group_by(E, "day")
          .agg(**{cps: pl.col(CP).n_unique()}, value=c.sum().round(2),
               wallets=pl.col(CP).filter(pl.col("fi_type") == "Wallet").n_unique())
          .filter(pl.col(cps) >= T["MANY_PARTNERS_DAY"]).sort(cps, descending=True),
        why=f"Many {cps} in a day")
    add("Many institutions in a day", f"{T['MANY_INSTITUTIONS_DAY']}+ different banks or wallets on one day.",
        mv.with_columns(day=day).group_by(E, "day")
          .agg(institutions=pl.col("fi_name").n_unique(), list=pl.col("fi_name").unique().sort().str.join(", "),
               value=c.sum().round(2))
          .filter(pl.col("institutions") >= T["MANY_INSTITUTIONS_DAY"]).sort("institutions", descending=True),
        why="Many institutions in a day")
    conc = (mv.group_by("fi_name", E).agg(amount=c.sum())
              .with_columns(fi_total=pl.col("amount").sum().over("fi_name"), accounts=pl.len().over("fi_name"))
              .with_columns(share=(pl.col("amount") / pl.col("fi_total")).round(3))
              .filter((pl.col("share") >= T["FI_SHARE"]) & (pl.col("fi_total") >= T["FI_SHARE_MIN_TOTAL"])
                      & (pl.col("accounts") > 1))
              .select("fi_name", E, pl.col("amount").round(2), pl.col("fi_total").round(2), "share")
              .sort("share", descending=True))
    add("Institution concentration", f"One account taking {T['FI_SHARE']:.0%}+ of all value with one "
        f"institution (institutions with GHS {T['FI_SHARE_MIN_TOTAL']:,}+ and more than one account).",
        conc, why="Institution concentration")

    # ================================================================ amounts
    add("Split just under 6,000", f"{T['SPLIT_COUNT']}+ {nouns} between {T['SPLIT_LOW']:,} and "
        f"{T['SPLIT_HIGH']:,}: possible splitting to stay under a limit.",
        mv.filter(c.is_between(T["SPLIT_LOW"], T["SPLIT_HIGH"])).group_by(E)
          .agg(split=pl.len(), value=c.sum().round(2))
          .filter(pl.col("split") >= T["SPLIT_COUNT"]).sort("split", descending=True), why="Split just under 6,000")
    add("Just under a threshold", f"{T['NEAR_COUNT']}+ {nouns} within {T['NEAR_SHARE']:.0%} below "
        + ", ".join(f"{x:,}" for x in T["THRESHOLDS"]) + ".",
        mv.filter(near_threshold(c, T["THRESHOLDS"], T["NEAR_SHARE"])).group_by(E)
          .agg(just_under=pl.len(), amounts=c.sort().cast(pl.String).str.join(", "))
          .filter(pl.col("just_under") >= T["NEAR_COUNT"]).sort("just_under", descending=True),
        why="Just under a threshold")
    add("Same amount repeated", f"The same amount {T['SAME_AMOUNT_TIMES']}+ times on one account.",
        mv.group_by(E, "amount").agg(times=pl.len(), **{cps: pl.col(CP).n_unique()},
                                     first=t.min(), last=t.max())
          .filter(pl.col("times") >= T["SAME_AMOUNT_TIMES"]).sort("times", descending=True),
        why="Same amount repeated")
    add("Round amounts", f"{T['ROUND_COUNT']}+ {nouns} of GHS {T['ROUND_MIN']:,}+ in exact multiples of "
        f"{T['ROUND_TO']}.",
        mv.filter((c >= T["ROUND_MIN"]) & ((c % T["ROUND_TO"]) == 0)).group_by(E)
          .agg(round_count=pl.len(), value=c.sum().round(2))
          .filter(pl.col("round_count") >= T["ROUND_COUNT"]).sort("round_count", descending=True),
        why="Round amounts")
    rep = mv.filter((c >= T["REPEAT_MIN_AMOUNT"]) & ((c % T["ROUND_TO"]) == 0))
    add("Repeated round amount", f"Round amounts of GHS {T['REPEAT_MIN_AMOUNT']:,}+ seen {T['REPEAT_MIN']}+ "
        "times across all accounts.",
        rep.group_by("amount").agg(times=pl.len(), accounts=pl.col(E).n_unique(), **{cps: pl.col(CP).n_unique()})
           .filter(pl.col("times") >= T["REPEAT_MIN"]).sort("times", descending=True), "amount")
    by_cp = (rep.group_by(CP, "amount").agg(times=pl.len(), accounts=pl.col(E).n_unique(),
                                            account_list=pl.col(E).unique().sort().str.join(", "),
                                            institution=pl.col("fi_name").first(), first=t.min(), last=t.max())
                .filter(pl.col("times") >= T["REPEAT_MIN"]).sort("times", descending=True))
    add(f"{cp.capitalize()} repeats a round amount", f"One {cp} with the same round amount "
        f"{T['REPEAT_MIN']}+ times. Every account involved is flagged.", by_cp, cp)
    if by_cp.height:
        reasons.append(rep.join(by_cp.select(CP, "amount"), on=[CP, "amount"]).select(pl.col(E).cast(pl.String))
                          .unique().with_columns(reason=pl.lit(f"{cp.capitalize()} repeats a round amount")))
        add(f"{cp.capitalize()} repeat trail", f"Every transaction behind '{cp.capitalize()} repeats a round "
            "amount', in time order.",
            rep.join(by_cp.select(CP, "amount"), on=[CP, "amount"]).sort(CP, "amount", "txn_time")
               .with_columns(mins_since_prev=(t - t.shift(1).over(CP, "amount")).dt.total_minutes())
               .select(CP, "amount", E, "txn_time", "mins_since_prev", "fi_name", "reference"), "transaction")

    # ================================================================ small-transaction pattern
    small = (timed.filter((c > 0) & (c <= T["SMALL_MAX"]))
                  .with_columns(mins_since_prev=(t - t.shift(1).over(E)).dt.total_minutes()))
    if small.height:
        top_amt = small.group_by(E, "amount").len().group_by(E).agg(top_amount_count=pl.col("len").max())
        acc = (small.group_by(E).agg(
                    small_count=pl.len(), small_total=c.sum().round(2), avg_amount=c.mean().round(2),
                    first=t.min(), last=t.max(), span_minutes=(t.max() - t.min()).dt.total_minutes(),
                    median_gap_min=pl.col("mins_since_prev").median(),
                    near_cap=c.is_between(T["NEAR_CAP_MIN"], T["SMALL_MAX"]).sum(),
                    off_hours=((t.dt.hour() < T["OFF_HOURS_END"]) | (t.dt.weekday() >= 6)).sum())
               .join(max_in_window(small, E, "10m", "max_in_10m"), on=E, how="left")
               .join(max_in_window(small, E, "1h", "max_in_1h"), on=E, how="left")
               .join(top_amt, on=E, how="left")
               .join(small.with_columns(_d=t.dt.date()).group_by(E, "_d")
                          .agg(_p=pl.col(CP).n_unique(), _f=pl.col("fi_name").n_unique())
                          .group_by(E).agg(partners=pl.col("_p").max(), institutions=pl.col("_f").max()),
                     on=E, how="left")
               .with_columns(same_amount_share=(pl.col("top_amount_count") / pl.col("small_count")).round(2)))
        typ = acc["small_count"].median() or 1
        enough = pl.col("small_count") >= T["MIN_FOR_PATTERN"]
        rules = {
            f"Many small {nouns}": pl.col("small_count") >= T["MANY_SMALL"],
            "Small amounts add up": pl.col("small_total") >= T["SMALL_TOTAL"],
            "Burst within 10 min": pl.col("max_in_10m") >= T["SMALL_BURST_10M"],
            "Burst within 1 hour": pl.col("max_in_1h") >= T["SMALL_BURST_1H"],
            "Every few minutes": enough & (pl.col("median_gap_min") <= T["FAST_GAP_MIN"]),
            "All in a short span": (pl.col("small_count") >= T["CONCENTRATED_COUNT"])
                                   & (pl.col("span_minutes") <= T["CONCENTRATED_SPAN_MIN"]),
            "Same small amount": enough & (pl.col("same_amount_share") >= T["SAME_AMOUNT_SHARE"]),
            "Kept just under the cap": pl.col("near_cap") >= T["NEAR_CAP_COUNT"],
            "Many institutions in a day": pl.col("institutions") >= T["MANY_INSTITUTIONS_DAY"],
            f"Many {cps} in a day": pl.col("partners") >= T["MANY_PARTNERS_DAY"],
            "Off-hours or weekend": pl.col("off_hours") >= T["OFF_HOURS_COUNT"] + 1,
            "Far above typical": enough & (pl.col("small_count") >= T["TIMES_TYPICAL"] * typ),
        }
        risky = (acc.with_columns(pattern_flags=pl.concat_list(
                        [pl.when(cond.fill_null(False)).then(pl.lit(n)) for n, cond in rules.items()]).list.drop_nulls())
                    .with_columns(pattern_count=pl.col("pattern_flags").list.len())
                    .filter(pl.col("pattern_count") >= 2)
                    .sort(["pattern_count", "small_count"], descending=True))
        add(f"Small-{noun} pattern", f"{nouns.capitalize()} of GHS {T['SMALL_MAX']:,} or less in a structuring "
            "pattern (2+ of: bursts, near the cap, short gaps, many institutions or counterparties, off-hours, "
            "volume far above typical). pattern_flags lists which.",
            risky.with_columns(pl.col("pattern_flags").list.join("; ")))
        if risky.height:
            reasons.append(risky.select(pl.col(E).cast(pl.String), reason=pl.concat_str(
                [pl.lit("Pattern: "), pl.col("pattern_flags").list.join(", ")])))

    # ================================================================ timing
    add(f"Off-hours {nouns}", f"{T['OFF_HOURS_COUNT']}+ {nouns} between 00:00 and 0{T['OFF_HOURS_END'] - 1}:59.",
        timed.filter(t.dt.hour() < T["OFF_HOURS_END"]).group_by(E)
             .agg(off_hours=pl.len(), value=c.sum().round(2), first=t.min())
             .filter(pl.col("off_hours") >= T["OFF_HOURS_COUNT"]).sort("off_hours", descending=True),
        why=f"Off-hours {nouns}")
    add(f"Possible duplicate {noun}", f"Same account, {cp} and amount moved twice within "
        f"{T['DUP_WINDOW_MIN']} minutes.",
        timed.sort(E, CP, "amount", "txn_time")
             .with_columns(mins_since_same=(t - t.shift(1).over(E, CP, "amount")).dt.total_minutes())
             .filter(pl.col("mins_since_same") <= T["DUP_WINDOW_MIN"])
             .select(E, CP, "amount", "txn_time", "mins_since_same", "result", "fi_name", "reference"),
        "transaction", why=f"Possible duplicate {noun}")

    # ================================================================ direction-specific checks
    ctx = {"E": E, "CP": CP, "T": T, "mv": mv, "timed": timed, "add": add, "reasons": reasons}
    d["extra"](df, ctx)

    # ================================================================ system defects: went through, vet each
    sd = df.filter(pl.col("system_defect"))
    appr = df.filter(pl.col("approved")).select(E, CP, "amount", twin_time=t, twin_reference=pl.col("reference"))
    sd_view = (sd.join(appr, on=[E, CP, "amount"], how="left")
                 .with_columns(mins_apart=(pl.col("twin_time") - t).dt.total_minutes().abs())
                 .with_columns(twin=pl.col("mins_apart") <= T["SD_TWIN_WINDOW_MIN"])
                 .sort("twin", descending=True, nulls_last=True)
                 .unique(subset=["reference", E, CP, "amount", "txn_time"], keep="first", maintain_order=True)
                 .with_columns(defects_on_account=pl.len().over(E))
                 .with_columns(VET_NOTE=pl.when(pl.col("twin").fill_null(False))
                               .then(pl.format("Approved twin {} min apart: possible double posting",
                                               pl.col("mins_apart")))
                               .when(pl.col("defects_on_account") >= T["SD_REPEAT"])
                               .then(pl.lit("Repeated system defects on this account"))
                               .otherwise(pl.lit("Confirm the posting in T24")))
                 .with_columns(twin_reference=pl.when(pl.col("twin").fill_null(False)).then(pl.col("twin_reference")))
                 .select("VET_NOTE", "reference", E, CP, "fi_name", "fi_type", "amount", "txn_time",
                         "defects_on_account", "twin_reference", "action_code")
                 .sort("VET_NOTE", "amount", descending=[False, True]))
    checks.append(Check("System defect with an approved twin", "A system-defect transaction with an approved "
                        f"one for the same account, {cp} and amount within {T['SD_TWIN_WINDOW_MIN']} minutes: "
                        "possible double posting.", sd_view.filter(pl.col("twin_reference").is_not_null()),
                        "transaction"))
    reasons.append(reason(sd_view.filter(pl.col("twin_reference").is_not_null()), E,
                          "System defect with an approved twin"))
    reasons.append(reason(sd_view.filter(pl.col("defects_on_account") >= T["SD_REPEAT"]), E,
                          "Repeated system defects"))

    reused = (df.filter(pl.col("reference").is_not_null() & (pl.len().over("reference") > 1))
                .sort("reference", "txn_time").select("reference", E, CP, "amount", "result", "txn_time", "SOURCE"))
    checks.append(Check("Reused reference", "The same reference on more than one row.", reused, "transaction"))

    # ================================================================ machine learning: Isolation Forest
    anom = None
    if timed.height >= 50:
        feat = timed.with_columns(
            f_amount=c.log1p(), f_hour=t.dt.hour().cast(pl.Float64),
            f_weekend=(t.dt.weekday() >= 6).cast(pl.Float64),
            f_round=((c % 100) == 0).cast(pl.Float64),
            f_wallet=(pl.col("fi_type") == "Wallet").cast(pl.Float64),
            f_defect=pl.col("system_defect").cast(pl.Float64),
            f_count=pl.len().over(E).cast(pl.Float64).log1p(),
            f_total=c.sum().over(E).log1p(),
            f_partners=pl.col(CP).n_unique().over(E).cast(pl.Float64),
            f_fis=pl.col("fi_name").n_unique().over(E).cast(pl.Float64),
            f_same=pl.len().over(E, "amount").cast(pl.Float64),
            f_gap=(t - t.shift(1).over(E)).dt.total_minutes().cast(pl.Float64).fill_null(1e5).clip(0, 1e5).log1p(),
        ).join(df.group_by(E).agg(f_failed=(~pl.col("moved")).sum().cast(pl.Float64)), on=E, how="left")
        cols = [x for x in feat.columns if x.startswith("f_")]
        sc = isolation_scores(feat, cols, T["ANOMALY_SHARE"])
        if sc is None:
            notes.append("ℹ️ Machine-learning anomaly scoring skipped: install scikit-learn to enable it.")
        else:
            anom = (feat.with_columns(risk_score=sc[0], is_anomaly=sc[1]).filter("is_anomaly")
                        .sort("risk_score", descending=True)
                        .select("risk_score", E, "txn_time", "amount", "result", CP, "fi_name", "fi_type",
                                "reference"))
            reasons.append(reason(anom, E, f"Anomalous {noun} (ML)"))
    else:
        notes.append("ℹ️ Anomaly scoring skipped: fewer than 50 moved transactions with a time.")

    # ================================================================ flagged accounts, overview
    base = df.group_by(E).agg(
        attempts=pl.len(), moved=pl.col("moved").sum(),
        value_moved=c.filter(pl.col("moved")).sum().round(2),
        system_defects=pl.col("system_defect").sum(), failed=(~pl.col("moved")).sum(),
        **{cps: pl.col(CP).filter(pl.col("moved")).n_unique()},
        institutions=pl.col("fi_name").filter(pl.col("moved")).n_unique(),
        wallet_share=(c.filter(pl.col("moved") & (pl.col("fi_type") == "Wallet")).sum()
                      / c.filter(pl.col("moved")).sum()).round(2),
        first=t.min(), last=t.max())
    flagged = flag_table(base, E, reasons, ["attempts", "value_moved", "moved", "system_defects", "failed",
                                            cps, "institutions", "wallet_share", "first", "last"])
    strong = flagged.filter(pl.col("indicator_count") >= 2).height
    n_ent = df[E].n_unique()
    sd_val = sd["amount"].sum()
    overview = {
        "Transactions": (compact(df.height), f"{df.height:,} attempts; {mv.height:,} went through "
                         f"({df.filter(pl.col('approved')).height:,} approved, {sd.height:,} system defect)"),
        "Value moved (GHS)": (compact(mv["amount"].sum()), f"GHS {mv['amount'].sum():,.2f}, approved + system defect"),
        "System defects to vet": (compact(sd.height), f"{sd.height:,} transactions, GHS {sd_val:,.2f}"),
        d["entity_title"]: (compact(n_ent), f"{n_ent:,}"),
        "Flagged, 2+ indicators": (compact(strong), f"{strong:,} of {n_ent:,} ({strong / max(n_ent, 1):.1%}); "
                                   f"{flagged.height:,} with at least 1 indicator"),
    }
    by_type = (mv.group_by("fi_type").agg(n=pl.len(), v=c.sum()).sort("v", descending=True)
                 .select(pl.format("{} {} (GHS {})", pl.col("n"), pl.col("fi_type"), pl.col("v").round(0)).alias("x"))
                 ["x"].to_list())
    tx = df.select(E, "txn_time", "amount", "result", CP, "fi_name", "fi_type", "fi_code", "txn_type",
                   "action_code", "reference", "txn_date_raw", "SOURCE").sort(E, "txn_time", nulls_last=True)
    return ReviewResult(
        transactions=tx, flagged_accounts=flagged, checks=checks, anomalies=anom, notes=notes,
        overview=overview, period=period_line(df) + " · moved by type: " + ", ".join(by_type),
        extra_tabs=[("System defects to vet", "System defect means the transaction went through. Vet each one: "
                     "confirm the posting in T24, and check rows with an approved twin first (possible double "
                     "posting).", sd_view)])
