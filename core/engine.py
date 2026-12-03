"""
Generic two-sided reconciliation engine.

Every widget describes itself with a ReconSpec: two Sources (how to load
each side, which column is the key, amount, currency, date, status, fee,
branch). The engine does the rest: pairing, classification, summary,
completeness and the Excel report. A widget with status="planned" has no
loaders yet and shows its design and pseudo-code instead.
"""
from __future__ import annotations

import io
from datetime import datetime, time
from dataclasses import dataclass, field
from typing import Callable, Optional

import polars as pl
import xlsxwriter

from core.io import to_amount

Loader = Callable[[list], tuple]          # [(name, bytes), ...] -> (df, [messages])
DateExpr = Callable[[pl.DataFrame, str], pl.Expr]  # (df, column prefix) -> datetime expr


@dataclass
class Source:
    label: str                     # short name, used as column prefix: "T24", "MTN"
    description: str               # what the file is, shown on the page
    file_types: list = field(default_factory=lambda: ["csv", "txt", "xlsx", "xls"])
    multiple: bool = False         # allow several files (they are stacked)
    loader: Optional[Loader] = None
    key: str = ""                  # match column (after loading)
    amount: str = ""
    currency: Optional[str] = None
    date: Optional[DateExpr] = None
    status: Optional[str] = None   # column holding a success/failure status
    success_statuses: tuple = ()
    fee: Optional[str] = None      # fee column; T24 may equal amount + fee
    branch: Optional[str] = None


@dataclass
class ReconSpec:
    id: str
    title: str
    icon: str
    category: str
    summary: str
    status: str                    # "live" | "planned"
    a: Source                      # usually the bank side (T24)
    b: Source                      # usually the counterparty side
    ignore_sign: bool = True
    # How the counterparty fee is treated (only when b.fee is set):
    #   "required": T24 must equal amount + fee. T24 = amount alone -> FEE_NOT_POSTED
    #   "optional": T24 may equal amount, or amount + fee
    fee_mode: str = "required"
    # Which ways the fee may be applied: (1,) = T24 is amount + fee (Branch MTN OVA);
    # (1, -1) also allows T24 = amount - fee (fee deducted from what the bank receives)
    fee_directions: tuple = (1,)
    # True: the B amount already includes the charges, so a match is on the reference alone and
    # BANK_INCOME = B amount - A amount - B fee (what is left for the bank after the B side's service charge)
    charges_included: bool = False
    proposal_window_days: int = 3   # how far apart dates may be for a proposed match
    # extra evidence for proposals: (A column, B column, label); same value + same amount -> HIGH
    proposal_key: Optional[tuple] = None
    matching_rules: list = field(default_factory=list)   # plain-language rules
    pseudo: str = ""               # implementation sketch for planned widgets
    version: int = 1               # bump to invalidate cached loads


# --------------------------------------------------------------------- statuses
def status_info(spec: ReconSpec) -> dict:
    A, B = spec.a.label, spec.b.label
    info = {
        f"MISSING_IN_{B}":   f"In {A} but no {B} record with that reference",
        f"MISSING_IN_{A}":   f"In {B} but not in {A}",
        "AMOUNT_MISMATCH":   "Same reference, amounts differ"
                             + ((f" (also with {B} fee added or deducted)" if -1 in spec.fee_directions
                                 else f" (also with {B} fee added)") if spec.b.fee else ""),
        "CURRENCY_MISMATCH": "Same reference and amount, currencies differ",
    }
    if spec.charges_included:
        info["AMOUNT_MISMATCH"] = "Same reference, amounts differ"
    if spec.b.fee and spec.fee_mode == "required" and not spec.charges_included:
        info["AMOUNT_MISMATCH"] = f"Same reference, {A} amount is not {B} amount + fee"
        info["FEE_NOT_POSTED"] = f"{A} equals the {B} amount but the {B} fee was not included"
    for s in (spec.a, spec.b):
        if s.status:
            info[f"{s.label}_NOT_SUCCESSFUL"] = f"Matched, but {s.label} status is not successful"
    info[f"{A}_NO_REFERENCE"] = f"{A} row with no usable {spec.a.key}"
    info[f"{B}_NO_REFERENCE"] = f"{B} row with no usable {spec.b.key}"
    info["MATCHED"] = "Reference, amount" + ((" + fee" if spec.fee_mode == "required"
                                              else " (or amount + fee)") if spec.b.fee else "") \
                      + ", currency and status all agree"
    if spec.charges_included:
        info["MATCHED"] = (f"Reference, currency and status agree ({B} amount includes the charges; see "
                           "BANK_INCOME and INCOME_CHECK)")
    return info


# --------------------------------------------------------------------- reconcile
def reconcile(spec: ReconSpec, a_df: pl.DataFrame, b_df: pl.DataFrame) -> pl.DataFrame:
    A, B, sa, sb = spec.a.label, spec.b.label, spec.a, spec.b
    amt_a, amt_b = f"{A}_AMT", f"{B}_AMT"

    def side(df, s, flag):
        df = df.rename({c: f"{s.label}_{c}" for c in df.columns})
        cols = {
            "REF": pl.col(f"{s.label}_{s.key}"),
            f"{s.label}_AMT": to_amount(f"{s.label}_{s.amount}", spec.ignore_sign),
            flag: pl.lit(True),
        }
        if s.fee:
            fee_col = f"{s.label}_{s.fee}"
            cols[f"{s.label}_FEE_AMT"] = (to_amount(fee_col, spec.ignore_sign).fill_null(0.0)
                                          if fee_col in df.columns else pl.lit(0.0))
        return df.with_columns(**cols)

    a = side(a_df, sa, "_IN_A")
    b = side(b_df, sb, "_IN_B")
    # keys must have the same type on both sides
    if a.schema["REF"] != b.schema["REF"]:
        a = a.with_columns(pl.col("REF").cast(pl.String))
        b = b.with_columns(pl.col("REF").cast(pl.String))

    occ = pl.int_range(pl.len()).over("REF").alias("_OCC")        # pair duplicates 1-to-1
    r = (a.filter(pl.col("REF").is_not_null()).with_columns(occ)
         .join(b.filter(pl.col("REF").is_not_null()).with_columns(occ),
               on=["REF", "_OCC"], how="full", coalesce=True))
    r = pl.concat([r, a.filter(pl.col("REF").is_null()), b.filter(pl.col("REF").is_null())],
                  how="diagonal_relaxed")

    # amount check, depending on spec.fee_mode
    exact = (pl.col(amt_a).round(2) == pl.col(amt_b).round(2)).fill_null(False)
    if spec.charges_included:
        fee = f"{B}_FEE_AMT"
        if sb.fee:
            r = r.with_columns(pl.col(fee).fill_null(0.0))
        else:
            r = r.with_columns(pl.lit(0.0).alias(fee))
        both = pl.col("_IN_A").is_not_null() & pl.col("_IN_B").is_not_null()
        r = r.with_columns(FEE_APPLIED=pl.lit(False))
        r = r.with_columns(
            CUSTOMER_CHARGES=pl.when(both).then((pl.col(amt_b) - pl.col(amt_a)).round(2)),
            **{f"{B}_SERVICE_CHARGE": pl.when(both).then(pl.col(fee).round(2))},
            BANK_INCOME=pl.when(both).then((pl.col(amt_b) - pl.col(amt_a) - pl.col(fee)).round(2)))
        r = r.with_columns(INCOME_CHECK=pl.when(~both).then(pl.lit(None, pl.String))
                           .when(pl.col("CUSTOMER_CHARGES") < 0).then(pl.lit(f"LOSS: {A} more than {B} amount"))
                           .when(pl.col("BANK_INCOME") < 0).then(pl.lit(f"LOSS: {B} fee more than the charges"))
                           .when(pl.col("BANK_INCOME") == 0).then(pl.lit("no income"))
                           .otherwise(pl.lit("OK")))
        compare = pl.col(amt_b)
    elif sb.fee:
        fee = f"{B}_FEE_AMT"
        r = r.with_columns(pl.col(fee).fill_null(0.0))
        r = r.with_columns(**{f"{B}_AMT_PLUS_FEE": (pl.col(amt_b) + pl.col(fee)).round(2)})
        minus = -1 in spec.fee_directions
        if minus:
            r = r.with_columns(**{f"{B}_AMT_MINUS_FEE": (pl.col(amt_b) - pl.col(fee)).round(2)})
        via_plus = ((pl.col(fee) != 0)
                    & (pl.col(amt_a).round(2) == pl.col(f"{B}_AMT_PLUS_FEE"))).fill_null(False)
        via_minus = (((pl.col(fee) != 0) & (pl.col(amt_a).round(2) == pl.col(f"{B}_AMT_MINUS_FEE")))
                     .fill_null(False) if minus else pl.lit(False))
        if spec.fee_mode == "required":
            r = r.with_columns(FEE_APPLIED=(pl.col(fee) != 0).fill_null(False))
        else:
            r = r.with_columns(FEE_APPLIED=~exact & (via_plus | via_minus))
        r = r.with_columns(FEE_HOW=pl.when(~pl.col("FEE_APPLIED")).then(pl.lit(None, pl.String))
                                     .when(via_minus & ~via_plus).then(pl.lit("amount - fee"))
                                     .otherwise(pl.lit("amount + fee")))
        compare = (pl.when(pl.col("FEE_HOW") == "amount - fee").then(pl.col(f"{B}_AMT_MINUS_FEE"))
                     .otherwise(pl.col(f"{B}_AMT_PLUS_FEE"))) if minus else pl.col(f"{B}_AMT_PLUS_FEE")
    else:
        r = r.with_columns(FEE_APPLIED=pl.lit(False))
        compare = pl.col(amt_b)
    r = r.with_columns(**{f"{B}_COMPARE_AMT": pl.when(pl.col("FEE_APPLIED")).then(compare)
                          .otherwise(pl.col(amt_b))})
    amount_ok = (pl.lit(True) if spec.charges_included        # amounts differ by the charges by design
                 else (pl.col(amt_a).round(2) == pl.col(f"{B}_COMPARE_AMT").round(2)).fill_null(False))

    up = lambda c: pl.col(c).cast(pl.String).str.strip_chars().str.to_uppercase()
    status = (
        pl.when(pl.col("REF").is_null() & pl.col("_IN_A")).then(pl.lit(f"{A}_NO_REFERENCE"))
              .when(pl.col("REF").is_null()).then(pl.lit(f"{B}_NO_REFERENCE"))
              .when(pl.col("_IN_B").is_null()).then(pl.lit(f"MISSING_IN_{B}"))
              .when(pl.col("_IN_A").is_null()).then(pl.lit(f"MISSING_IN_{A}"))
    )
    if sb.fee and spec.fee_mode == "required":
        status = status.when(~amount_ok & exact & pl.col("FEE_APPLIED")).then(pl.lit("FEE_NOT_POSTED"))
    status = status.when(~amount_ok).then(pl.lit("AMOUNT_MISMATCH"))
    if sa.currency and sb.currency:
        status = status.when((up(f"{A}_{sa.currency}") != up(f"{B}_{sb.currency}")).fill_null(True)) \
                       .then(pl.lit("CURRENCY_MISMATCH"))
    for s in (sa, sb):
        if s.status:
            ok = [x.upper() for x in s.success_statuses]
            status = status.when(~up(f"{s.label}_{s.status}").is_in(ok).fill_null(False)) \
                           .then(pl.lit(f"{s.label}_NOT_SUCCESSFUL"))
    r = r.with_columns(
        RECON_STATUS=status.otherwise(pl.lit("MATCHED")),
        AMOUNT_DIFF=(pl.col(amt_a) - pl.col(f"{B}_COMPARE_AMT")).round(2),
        DUPLICATE_REF=pl.col("REF").is_not_null() & (pl.col("_OCC").max().over("REF") > 0),
        BRANCH=pl.coalesce([pl.col(f"{s.label}_{s.branch}").cast(pl.String)
                            for s in (sa, sb) if s.branch] or [pl.lit(None, pl.String)]),
    )

    lead = ["RECON_STATUS", "REF", "BRANCH", amt_a, amt_b]
    if spec.charges_included:
        lead += [f"{B}_FEE_AMT", "CUSTOMER_CHARGES", f"{B}_SERVICE_CHARGE", "BANK_INCOME", "INCOME_CHECK",
                 "DUPLICATE_REF"]
    elif sb.fee:
        lead += [f"{B}_FEE_AMT", f"{B}_AMT_PLUS_FEE"]
        if -1 in spec.fee_directions:
            lead += [f"{B}_AMT_MINUS_FEE", "FEE_HOW"]
        lead += ["FEE_APPLIED"]
        # for amount mismatches: the difference as a % of T24, so a hidden charge rate (e.g. 1.5%) stands out
        r = r.with_columns(DIFF_PCT_OF_A=pl.when(pl.col("RECON_STATUS") == "AMOUNT_MISMATCH")
                           .then(((pl.col(amt_b) - pl.col(amt_a)) / pl.col(amt_a) * 100).round(3)))
        lead += [f"{B}_COMPARE_AMT", "AMOUNT_DIFF", "DIFF_PCT_OF_A", "DUPLICATE_REF"]
    else:
        lead += [f"{B}_COMPARE_AMT", "AMOUNT_DIFF", "DUPLICATE_REF"]
    order = {s: i for i, s in enumerate(status_info(spec))}
    rest_a = [c for c in r.columns if c.startswith(f"{A}_") and c not in lead]
    rest_b = [c for c in r.columns if c.startswith(f"{B}_") and c not in lead]
    return (r.with_columns(_ORD=pl.col("RECON_STATUS").replace_strict(order, default=99))
             .sort(["_ORD", "REF"], nulls_last=True)
             .select(lead + rest_a + rest_b + ([] if (sb.fee and not spec.charges_included) else ["FEE_APPLIED"])))


def summarise(spec: ReconSpec, recon: pl.DataFrame) -> pl.DataFrame:
    A, B = spec.a.label, spec.b.label
    aggs = [pl.len().alias("ROWS"),
            pl.col(f"{A}_AMT").sum().round(2).alias(f"{A}_AMOUNT"),
            pl.col(f"{B}_AMT").sum().round(2).alias(f"{B}_AMOUNT")]
    if spec.charges_included:
        aggs += [pl.col(f"{B}_FEE_AMT").sum().round(2).alias(f"{B}_FEE"),
                 pl.col("CUSTOMER_CHARGES").sum().round(2).alias("CUSTOMER_CHARGES"),
                 pl.col("BANK_INCOME").sum().round(2).alias("BANK_INCOME")]
    elif spec.b.fee:
        aggs += [pl.col(f"{B}_FEE_AMT").sum().round(2).alias(f"{B}_FEE"),
                 (pl.col("FEE_APPLIED") & (pl.col("RECON_STATUS") == "MATCHED")).sum()
                   .alias("MATCHED_WITH_FEE")]
    info = status_info(spec)
    counts = recon.group_by("RECON_STATUS").agg(aggs)
    out = (pl.DataFrame({"RECON_STATUS": list(info), "DESCRIPTION": list(info.values())})
           .join(counts, on="RECON_STATUS", how="left"))
    return out.with_columns([pl.col(c).fill_null(0) for c in out.columns[2:]])


def by_branch(recon: pl.DataFrame) -> pl.DataFrame:
    return (recon.with_columns(pl.col("BRANCH").fill_null("(none)"))
            .group_by("BRANCH")
            .agg(ROWS=pl.len(),
                 MATCHED=(pl.col("RECON_STATUS") == "MATCHED").sum(),
                 UNRECONCILED=(pl.col("RECON_STATUS") != "MATCHED").sum())
            .with_columns(MATCH_RATE=(pl.col("MATCHED") / pl.col("ROWS")).round(4))
            .sort("UNRECONCILED", descending=True))


# --------------------------------------------------------------------- completeness
def completeness(spec: ReconSpec, a_df, b_df, recon):
    """Coverage dates and day-by-day totals on each side.
    Returns (coverage, daily, messages, (common_start, common_end))."""
    A, B, sa, sb = spec.a.label, spec.b.label, spec.a, spec.b
    if not (sa.date and sb.date):
        return pl.DataFrame(), pl.DataFrame(), ["No date columns configured."], (None, None)

    b_amt = to_amount(sb.amount, spec.ignore_sign)
    if sb.fee and sb.fee in b_df.columns:
        fee_refs = recon.filter(pl.col("FEE_APPLIED"))["REF"].drop_nulls().unique().to_list()
        key = pl.col(sb.key).cast(recon.schema["REF"], strict=False)
        b_amt = b_amt + pl.when(key.is_in(fee_refs)).then(
            to_amount(sb.fee, spec.ignore_sign).fill_null(0.0)).otherwise(0.0)

    a_dt = a_df.select(DT=sa.date(a_df, ""), AMT=to_amount(sa.amount, spec.ignore_sign))
    b_dt = b_df.select(DT=sb.date(b_df, ""), AMT=b_amt)
    coverage = pl.concat([
        d.select(SOURCE=pl.lit(lbl), ROWS=pl.len(), NO_DATE=pl.col("DT").null_count(),
                 FIRST=pl.col("DT").min(), LAST=pl.col("DT").max())
        for lbl, d in ((A, a_dt), (B, b_dt))
    ])

    msgs = [f"⚠️ {r['NO_DATE']:,} {r['SOURCE']} rows have no readable date"
            for r in coverage.iter_rows(named=True) if r["NO_DATE"]]
    if coverage["FIRST"].null_count():
        msgs.append("❌ One side has no readable dates, so coverage can't be compared.")
        return coverage, pl.DataFrame(), msgs, (None, None)

    (a_first, b_first), (a_last, b_last) = coverage["FIRST"], coverage["LAST"]
    # compare whole days, so a side with date-only values isn't cut off at midnight
    common = (datetime.combine(max(a_first, b_first).date(), time.min),
              datetime.combine(min(a_last, b_last).date(), time.max))
    if common[0] > common[1]:
        msgs.append(f"❌ The {A} and {B} data do not overlap in time at all")
    if a_first.date() != b_first.date():
        msgs.append(f"⚠️ Start dates differ: {A if a_first > b_first else B} starts later")
    if a_last.date() != b_last.date():
        msgs.append(f"⚠️ End dates differ: {A if a_last < b_last else B} ends earlier")

    def per_day(d, lbl):
        return (d.filter(pl.col("DT").is_not_null()).group_by(DAY=pl.col("DT").dt.date())
                 .agg(pl.len().alias(f"{lbl}_ROWS"),
                      pl.col("AMT").sum().round(2).alias(f"{lbl}_AMOUNT")))

    daily = (
        pl.DataFrame({"DAY": pl.date_range(coverage["FIRST"].min().date(),
                                           coverage["LAST"].max().date(), "1d", eager=True)})
        .join(per_day(a_dt, A), on="DAY", how="left").join(per_day(b_dt, B), on="DAY", how="left")
        .with_columns(pl.col(f"{A}_ROWS", f"{B}_ROWS").fill_null(0),
                      pl.col(f"{A}_AMOUNT", f"{B}_AMOUNT").fill_null(0.0))
        .with_columns(ROW_DIFF=pl.col(f"{A}_ROWS").cast(pl.Int64) - pl.col(f"{B}_ROWS").cast(pl.Int64),
                      AMOUNT_DIFF=(pl.col(f"{A}_AMOUNT") - pl.col(f"{B}_AMOUNT")).round(2))
        .with_columns(CHECK=(
            pl.when((pl.col(f"{A}_ROWS") == 0) & (pl.col(f"{B}_ROWS") == 0)).then(pl.lit("NO_DATA_EITHER_SIDE"))
            .when(pl.col(f"{B}_ROWS") == 0).then(pl.lit(f"NO_{B}_DATA"))
            .when(pl.col(f"{A}_ROWS") == 0).then(pl.lit(f"NO_{A}_DATA"))
            .when((pl.col("ROW_DIFF") != 0) | (pl.col("AMOUNT_DIFF") != 0)).then(pl.lit("DIFFERENCE"))
            .otherwise(pl.lit("OK"))))
        .sort("DAY")
    )
    gaps = daily.filter(pl.col("CHECK").str.starts_with("NO_")).height
    msgs.append(f"⚠️ {gaps} day(s) missing data on one or both sides" if gaps
                else "✅ Every day in the range has data on both sides")
    return coverage, daily, msgs, common


def flag_outside_period(spec, unrec, common):
    """Mark unreconciled rows dated outside the period both sides cover
    (usually export cut-off timing rather than a real break)."""
    start, end = common
    if start is None:
        return unrec.with_columns(OUTSIDE_COMMON_PERIOD=pl.lit(None, pl.Boolean))
    dt = pl.coalesce(spec.a.date(unrec, f"{spec.a.label}_"),
                     spec.b.date(unrec, f"{spec.b.label}_"))
    return unrec.with_columns(OUTSIDE_COMMON_PERIOD=~dt.is_between(start, end))


# --------------------------------------------------------------------- report
def excel_report(sheets: dict) -> bytes:
    buf = io.BytesIO()
    with xlsxwriter.Workbook(buf, {"in_memory": True, "nan_inf_to_errors": True}) as wb:
        for name, df in sheets.items():
            if df.width:
                df = df.with_columns(pl.col(pl.Float32, pl.Float64).fill_nan(None))
                df.write_excel(wb, worksheet=name[:31], autofit=True,
                               dtype_formats={pl.Datetime: "yyyy-mm-dd hh:mm", pl.Date: "yyyy-mm-dd"},
                               table_style="Table Style Light 9")
    return buf.getvalue()
