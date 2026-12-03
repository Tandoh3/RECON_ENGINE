"""MTN Mobile Money OVA vs T24 — LIVE."""
import io
import re

import polars as pl

from core.engine import ReconSpec, Source
from core.io import decode, drop_empty_rows, parse_datetime, read_table, to_int_key

# ------------------------------------------------------------------ T24 side
T24_RENAME = {"FT": "FT_REFERENCE", "VALU_DATE": "VALUE_DATE",
              "REFERENCE": "DATE_AND_TIME"}          # REFERENCE holds YYMMDDhhmm
T24_COLUMNS = [                                      # order when the file has no header
    "TRANSACTION_TYPE", "FT_REFERENCE", "DEBIT_ACCOUNT", "CREDIT_ACCOUNT",
    "CURRENCY", "AMOUNT", "VALUE_DATE", "PROCESS_DATE", "PROCESS_DATE_2",
    "DATE_AND_TIME", "TRANSACTION_DETAILS", "PAYMENT_DETAILS", "INPUTTER", "BRANCH_CODE",
]
T24_FINAL = [
    "TRANSACTION_TYPE", "FT_REFERENCE", "DEBIT_ACCOUNT", "CREDIT_ACCOUNT", "CURRENCY",
    "AMOUNT", "VALUE_DATE", "PROCESS_DATE", "DATE_AND_TIME", "TRANSACTION_REF",
    "INPUTTER", "BRANCH_CODE",
]


def _t24_name(c):
    c = re.sub(r"\s+", "_", c.strip().strip('"').strip().upper())
    return T24_RENAME.get(c, c)


def _ref_number(col):
    """First 'ý'-separated part that is all digits."""
    return pl.col(col).str.extract(r"(?:^|ý)\s*(\d+)\s*(?:ý|$)", 1)


def _load_t24_file(raw, name):
    text = raw.decode("cp1252").lstrip("﻿")
    first, rest = (text.split("\n", 1) + [""])[:2]
    first_clean = first.strip().strip('"')
    sep = "|" if "|" in first_clean else ","
    u = first_clean.upper()
    if "TRANSACTION" in u and "DEBIT" in u and "CREDIT" in u:
        names, seen = [], {}
        for n in (_t24_name(c) for c in first_clean.split(sep)):
            seen[n] = seen.get(n, 0) + 1
            names.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
        body, how = rest, "header row"
    else:
        names, body, how = T24_COLUMNS, text, "no header"
    try:
        df = pl.read_csv(io.StringIO(body), separator=sep, has_header=False,
                         new_columns=names, infer_schema=False)
    except pl.exceptions.ComputeError as e:
        raise ValueError(f"{name}: could not read with separator {sep!r} "
                         f"and {len(names)} columns ({how}).") from e
    if df.width != len(names):
        raise ValueError(f"{name}: expected {len(names)} columns, found {df.width} ({how}).")

    df = drop_empty_rows(df).drop([c for c in ["PROCESS_DATE_2"] if c in df.columns])
    df = df.with_columns(
        TRANSACTION_REF=pl.coalesce(_ref_number("TRANSACTION_DETAILS"),
                                    _ref_number("PAYMENT_DETAILS")).cast(pl.Int64, strict=False),
        _RAW_DT=pl.col("DATE_AND_TIME"),
        DATE_AND_TIME=pl.col("DATE_AND_TIME").str.strip_chars()
                        .str.strptime(pl.Datetime, "%y%m%d%H%M", strict=False),
    )
    msgs = [f"✅ {name}: separator {sep!r}, {how}, {df.height:,} rows"]
    bad = df.filter(pl.col("DATE_AND_TIME").is_null() & pl.col("_RAW_DT").str.strip_chars().ne(""))
    if bad.height:
        msgs.append(f"⚠️ {bad.height} DATE_AND_TIME values not in YYMMDDhhmm, "
                    f"e.g. {bad['_RAW_DT'].head(5).to_list()}")
    return df.select(T24_FINAL), msgs


def load_t24(files):
    frames, msgs = [], []
    for name, raw in files:
        df, m = _load_t24_file(raw, name)
        frames.append(df)
        msgs += m
    return pl.concat(frames, how="vertical_relaxed"), msgs


def t24_date(df, p=""):
    return pl.coalesce(
        pl.col(f"{p}DATE_AND_TIME").cast(pl.Datetime),
        pl.col(f"{p}PROCESS_DATE").cast(pl.String).str.strip_chars()
          .str.strptime(pl.Datetime, "%Y%m%d", strict=False),
    )


# ------------------------------------------------------------------ MTN side
MTN_COLUMNS = [
    "Id", "External id", "Date", "Status", "Type",
    "From", "From account", "From name", "From handler name",
    "To", "Fee", "To account", "To name", "To handler name", "To message",
    "Initiated by", "Currency", "Amount", "Balance",
]
MTN_OPTIONAL = {"Fee"}
FEE_ALIASES = {"fee", "fromfee"}     # "Fee", "From / Fee", "From fee"


def _load_mtn_file(raw, name):
    df = read_table(raw, name)
    fee = [c for c in df.columns if re.sub(r"[^a-z]", "", c.lower()) in FEE_ALIASES]
    if fee and "Fee" not in df.columns:
        df = df.rename({fee[0]: "Fee"})
    missing = [c for c in MTN_COLUMNS if c not in df.columns and c not in MTN_OPTIONAL]
    if missing:
        raise ValueError(f"missing columns {missing}")
    df = df.with_columns([pl.lit(None, pl.String).alias(c)
                          for c in MTN_OPTIONAL if c not in df.columns])
    df = drop_empty_rows(df.select(MTN_COLUMNS))
    cur = pl.col("Currency").cast(pl.String).str.strip_chars()
    return df.with_columns(
        Id=to_int_key("Id"),
        Currency=pl.when(cur.fill_null("") == "").then(pl.lit("GHS")).otherwise(cur),
        SOURCE_FILE=pl.lit(name),
    )


def load_mtn(files):
    frames, msgs = [], []
    for name, raw in files:
        try:
            df = _load_mtn_file(raw, name)
            frames.append(df)
            msgs.append(f"✅ {name}: {df.height:,} rows")
        except Exception as e:
            msgs.append(f"❌ {name}: {e}")
    if not frames:
        raise ValueError("None of the MTN files could be read. " + " | ".join(msgs))
    mtn = pl.concat(frames, how="vertical_relaxed")
    dupes = mtn.filter(pl.col("Id").is_not_null() & pl.col("Id").is_duplicated())
    if dupes.height:
        msgs.append(f"⚠️ {dupes['Id'].n_unique():,} Ids appear in more than one row "
                    "(overlapping exports?)")
    return mtn, msgs


def mtn_date(df, p=""):
    return parse_datetime(df, f"{p}Date")


# ------------------------------------------------------------------ spec
SPEC = ReconSpec(
    id="mtn_ova",
    title="Branch MTN OVA",
    icon="📱",
    category="Mobile money (OVA)",
    summary="T24 mobile-money postings vs MTN MoMo portal statements, by transaction reference.",
    status="live",
    version=4,
    fee_mode="optional",     # MTN: T24 may equal Amount, or Amount + Fee
    a=Source(label="T24", description="T24 OVA extract (CSV/TXT, | or , with or without header)",
             file_types=["csv", "txt"], loader=load_t24, key="TRANSACTION_REF",
             amount="AMOUNT", currency="CURRENCY", date=t24_date, branch="BRANCH_CODE"),
    b=Source(label="MTN", description="MTN portal statements (select all files)",
             multiple=True, loader=load_mtn, key="Id", amount="Amount", currency="Currency",
             date=mtn_date, status="Status", success_statuses=("SUCCESSFUL",), fee="Fee"),
    matching_rules=[
        "T24 `TRANSACTION_REF` (the number in TRANSACTION/PAYMENT DETAILS) is matched to MTN `Id`.",
        "Amounts must agree exactly. If they don't, T24 may equal MTN Amount + Fee exactly; "
        "that still matches and is marked `FEE_APPLIED`.",
        "Amount signs are ignored (MTN debits are negative).",
        "Currencies must agree; a blank MTN currency is taken as GHS.",
        "The MTN status must be SUCCESSFUL.",
        "A reference that appears more than once is paired one-to-one; extra copies are reported as missing.",
    ],
)
