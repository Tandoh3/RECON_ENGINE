"""Telecel Cash OVA vs T24 — LIVE.

T24 side: its own loader (a different extract from MTN's). The reference
number sits in NARRATIVE; dates are PROCESS_DATE (YYYYMMDD).
Telecel side: portal statements with Transaction ID / Date / Amount /
Charge / Currency / Status.
"""
import io
import re

import polars as pl

from core.engine import ReconSpec, Source
from core.io import drop_empty_rows, parse_datetime, read_table, to_int_key

# ===================== T24 side =====================
# Column names in file order, used when the file has no header row
T24_COLUMNS = [
    "TRANSACTION_TYPE", "FT_REFERENCE", "DEBIT_ACCOUNT", "CREDIT_ACCOUNT",
    "CURRENCY", "AMOUNT", "VALUE_DATE", "PROCESS_DATE", "REFERENCE",
    "NARRATIVE", "INPUTTER", "BRANCH_CODE",
]
# Header name in the file -> name used here (files with a header row)
T24_RENAME = {"FT": "FT_REFERENCE", "VALU_DATE": "VALUE_DATE", "CO_CODE": "BRANCH_CODE"}

REF_COLUMNS = ["NARRATIVE"]          # where the reference number is
REF_PATTERN = r"(\d{8,15})"          # first run of 8-15 digits
T24_DATE_COLUMN = "PROCESS_DATE"
T24_DATE_FORMATS = ["%Y%m%d", "%y%m%d%H%M", "%d/%m/%Y", "%Y-%m-%d"]
T24_ENCODING = "cp1252"


def _t24_header_name(c):
    c = re.sub(r"\s+", "_", c.strip().strip('"').strip().upper())
    return T24_RENAME.get(c, c)


def load_t24_telecel(files):
    frames, msgs = [], []
    for name, raw in files:
        text = raw.decode(T24_ENCODING, errors="replace").lstrip("﻿")
        first, rest = (text.split("\n", 1) + [""])[:2]
        first = first.strip().strip('"')
        sep = max(["|", ",", ";", "\t"], key=first.count)
        has_header = "AMOUNT" in first.upper() or "CURRENCY" in first.upper()

        if has_header:
            names, seen = [], {}
            for n in (_t24_header_name(c) for c in first.split(sep)):
                seen[n] = seen.get(n, 0) + 1
                names.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
            body = rest
        else:
            names, body = T24_COLUMNS, text

        df = pl.read_csv(io.StringIO(body), separator=sep, has_header=False,
                         new_columns=names, infer_schema=False)
        if df.width != len(names):
            raise ValueError(f"{name}: expected {len(names)} columns, found {df.width}")
        df = drop_empty_rows(df)

        missing = [c for c in ["AMOUNT", T24_DATE_COLUMN, *REF_COLUMNS] if c not in df.columns]
        if missing:
            raise ValueError(f"{name}: missing {missing}. File has {df.columns}")
        if "CURRENCY" not in df.columns:
            df = df.with_columns(CURRENCY=pl.lit("GHS"))
        if "BRANCH_CODE" not in df.columns:
            df = df.with_columns(BRANCH_CODE=pl.lit(None, pl.String))

        df = df.with_columns(
            TRANSACTION_REF=pl.coalesce([pl.col(c).str.extract(REF_PATTERN, 1) for c in REF_COLUMNS])
                              .cast(pl.Int64, strict=False),
        )
        frames.append(df)
        no_ref = df["TRANSACTION_REF"].null_count()
        msgs.append(f"✅ {name}: separator {sep!r}, {'header' if has_header else 'no header'}, "
                    f"{df.height:,} rows, {no_ref:,} without a reference")
    return pl.concat(frames, how="vertical_relaxed"), msgs


def t24_telecel_date(df, p=""):
    return parse_datetime(df, f"{p}{T24_DATE_COLUMN}", T24_DATE_FORMATS)


# ===================== Telecel side =====================
RENAME = {
    "Transaction ID": "REF",
    "Date":           "DATE",
    "Amount":         "AMOUNT",
    "Charge":         "FEE",
    "Currency":       "CURRENCY",
    "Status":         "STATUS",
}
SUCCESS = ("SUCCESS", "SUCCESSFUL")
DEFAULT_CURRENCY = "GHS"


def load_counterparty(files):
    frames, msgs = [], []
    for name, raw in files:
        try:
            df = read_table(raw, name).rename(RENAME, strict=False)
        except Exception as e:
            msgs.append(f"❌ {name}: could not read ({e})")
            continue
        missing = [c for c in ["REF", "DATE", "AMOUNT", "STATUS"] if c not in df.columns]
        if missing:
            msgs.append(f"❌ {name}: missing {missing}. File has {df.columns}")
            continue
        df = drop_empty_rows(df)
        if "FEE" not in df.columns:
            df = df.with_columns(FEE=pl.lit("0"))
        if "CURRENCY" not in df.columns:
            df = df.with_columns(CURRENCY=pl.lit(None, pl.String))
        cur = pl.col("CURRENCY").cast(pl.String).str.strip_chars()
        df = df.with_columns(
            REF=to_int_key("REF"),
            CURRENCY=pl.when(cur.fill_null("") == "").then(pl.lit(DEFAULT_CURRENCY)).otherwise(cur),
            SOURCE_FILE=pl.lit(name),
        )
        frames.append(df)
        msgs.append(f"✅ {name}: {df.height:,} rows")
    if not frames:
        raise ValueError("No file could be read. " + " | ".join(msgs))
    return pl.concat(frames, how="vertical_relaxed"), msgs


def counterparty_date(df, p=""):
    return parse_datetime(df, f"{p}DATE")


SPEC = ReconSpec(
    id="telecel_ova",
    title="Telecel Cash OVA", icon="📶", category="Mobile money (OVA)",
    summary="T24 mobile-money postings vs Telecel Cash wallet statements.",
    status="planned",
    version=4,                              # increase after changing a loader
    fee_mode="required",                    # T24 must equal Telecel Amount + Charge
    a=Source(label="T24", description="T24 extract for the Telecel settlement account",
             file_types=["csv", "txt"], loader=load_t24_telecel, key="TRANSACTION_REF",
             amount="AMOUNT", currency="CURRENCY", date=t24_telecel_date, branch="BRANCH_CODE"),
    b=Source(label="TELECEL", description="Telecel Cash portal statements (select all files)",
             multiple=True, loader=load_counterparty, key="REF", amount="AMOUNT",
             currency="CURRENCY", date=counterparty_date,
             status="STATUS", success_statuses=SUCCESS, fee="FEE"),
    matching_rules=[
        "T24 TRANSACTION_REF (the first 8-15 digit number in NARRATIVE) matched to Telecel Transaction ID.",
        "T24 amount must equal Telecel Amount + Charge exactly (Charge 0 when blank).",
        "If T24 equals the Telecel Amount alone, the charge wasn't posted: FEE_NOT_POSTED.",
        "Amount signs are ignored. Blank currency is taken as GHS.",
        "Telecel status must be SUCCESS or SUCCESSFUL.",
    ],
)
