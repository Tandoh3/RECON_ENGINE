"""
Shared loaders for the T24-suspense vs MTN OVA reconciliations (Calsave Recurring, Calsave Push,
Calsave Pull, CalPay MoMo). Each widget file only says which reference to match on.

T24 side: the 15-field suspense extract ('|' or tab, no header)
  DEBIT_ACCOUNT|FT_REFERENCE|NARRATIVE|REF_FIELD|REF_FIELD_2|BOOKING_DATE|CREDIT_ACCOUNT|CURRENCY|
  BRANCH|TXN_CODE|VALUE_DATE|AMOUNT|DATE_TIME|DR_CR|RUNNING_BALANCE
MTN side: the MTN portal statement (57 columns, repeated 'Currency' headers), CSV/TXT/Excel.
"""
import re

import polars as pl

from core.generic import number_expr, read_file, stack
from core.suspense import SuspenseCfg, make_loader, phone_key

SCI = r"^[0-9](\.[0-9]+)?[eE]\+?[0-9]+$"


# ====================================================================== T24
def t24_loader(ref_field_rx, ref_narrative_rx, ref_fields=("REF_FIELD", "REF_FIELD_2")):
    """Loader for the T24 suspense extract; MATCH_REF comes from the reference field (if it looks
    like ref_field_rx) or else from the narrative."""
    cfg = SuspenseCfg(ref_label="reference", ref_field_rx=ref_field_rx, ref_narrative_rx=ref_narrative_rx,
                      key_col="PHONE_NUMBER", key_label="phone number", key_cr=phone_key, key_dr=phone_key,
                      cr_meaning="", dr_meaning="", ref_fields=ref_fields)
    base = make_loader(cfg)

    def load(files):
        df, msgs = base(files)
        msgs = [m.replace("can only be proposed, not matched", "can only be proposed") for m in msgs]
        df = df.select(
            MATCH_REF=pl.col("REF"), FT_REFERENCE="FT_REFERENCE", AMOUNT="AMOUNT_NUM", DR_CR="LEG",
            TXN_TIME="TXN_TIME", PHONE_NUMBER="KEY", DEBIT_ACCOUNT="DEBIT_ACCOUNT", CREDIT_ACCOUNT="CREDIT_ACCOUNT",
            NARRATIVE="NARRATIVE", CURRENCY=pl.col("CURRENCY").cast(pl.String).str.strip_chars()
                                              .replace("", None).fill_null("GHS"),
            BRANCH="BRANCH", TXN_CODE="TXN_CODE", BOOKING_DATE="BOOKING", REF_SOURCE="REF_SOURCE",
            SOURCE_FILE="SOURCE")
        legs = df["DR_CR"].value_counts(sort=True)
        msgs.append("ℹ️ Legs: " + ", ".join(f"{l} {n:,}" for l, n in legs.rows()))
        return df, msgs
    return load


def t24_date(df, p=""):
    return pl.col(f"{p}TXN_TIME").cast(pl.Datetime)


# ====================================================================== MTN
FIELDS = {   # portal header (lower case) -> our name; the first column with that name is used
    "id": "ID", "external id": "EXTERNAL_ID", "date": "DATE_RAW", "status": "STATUS", "type": "TYPE",
    "from": "FROM", "from name": "FROM_NAME", "to": "TO", "to name": "TO_NAME", "to message": "TO_MESSAGE",
    "from / fee": "FROM_FEE", "to / fee": "TO_FEE", "amount": "AMOUNT_RAW", "balance": "BALANCE",
    "original transaction": "ORIGINAL_TRANSACTION",
}
REQUIRED = ["ID", "DATE_RAW", "STATUS", "AMOUNT_RAW"]


def _date_order(values):
    """'mdy' or 'dmy' for slash dates such as 11/30/2026; MTN exports are usually month first."""
    first = second = 0
    for v in values:
        m = re.match(r"^\s*(\d{1,2})/(\d{1,2})/\d{4}", v or "")
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            first += a > 12
            second += b > 12
    return "dmy" if first > second else "mdy"


def _parse_dates(s: pl.Expr, order: str) -> pl.Expr:
    slash = (["%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y"] if order == "mdy"
             else ["%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"])
    fmts = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"] + slash
    s = s.cast(pl.String).str.strip_chars().str.replace(r"\.\d+$", "")
    return pl.coalesce([s.str.strptime(pl.Datetime, f, strict=False) for f in fmts])


def mtn_loader(key_from):
    """key_from: function(df) -> expression for MATCH_REF on the MTN side."""
    def load(files):
        frames, msgs = [], []
        for fname, raw in files:
            try:
                for lbl, d in read_file(raw, fname, {"header": True}):
                    cols = d.columns
                    rename, seen = {}, set()
                    for c in cols:              # repeated headers arrive as 'Currency_2', so they don't match
                        k = re.sub(r"\s+", " ", c.strip().lower())
                        if k in FIELDS and FIELDS[k] not in seen:
                            rename[c] = FIELDS[k]
                            seen.add(FIELDS[k])
                    # the currency column straight after Amount is the amount's currency
                    amt_i = next((i for i, c in enumerate(cols) if c.strip().lower() == "amount"), None)
                    ccy = cols[amt_i + 1] if amt_i is not None and amt_i + 1 < len(cols) else None
                    d = d.rename(rename)
                    d = d.with_columns(CURRENCY=pl.col(ccy) if ccy and ccy.lower().startswith("currency")
                                       else pl.lit(None, pl.String))
                    missing = [c for c in REQUIRED if c not in d.columns]
                    if missing:
                        raise ValueError(f"missing columns {missing}; is this an MTN portal statement?")
                    order = _date_order(d["DATE_RAW"].cast(pl.String).head(5000).to_list())
                    d = d.with_columns(TXN_TIME=_parse_dates(pl.col("DATE_RAW"), order))
                    frames.append((lbl, d))
                    msgs.append(f"✅ {lbl}: {d.height:,} rows" + (" (dates read month first)"
                                if order == "mdy" and d["DATE_RAW"].cast(pl.String).str.contains("/").any() else ""))
            except Exception as e:
                msgs.append(f"❌ {fname}: {e}")
        if not frames:
            raise ValueError("No MTN file could be read. " + " | ".join(msgs))
        df = stack(frames)
        for c in FIELDS.values():
            if c not in df.columns:
                df = df.with_columns(pl.lit(None, pl.String).alias(c))
        df = df.filter(pl.col("ID").cast(pl.String).str.strip_chars().fill_null("") != "")
        sci = df.filter(pl.col("ID").cast(pl.String).str.strip_chars().str.contains(SCI)).height
        if sci:
            msgs.append(f"⚠️ {sci:,} MTN Ids are in scientific notation (e.g. 9.50E+10): the file was saved "
                        "from Excel as CSV and the digits are lost. Upload the original export.")
        sci_ext = df.filter(pl.col("EXTERNAL_ID").cast(pl.String).str.strip_chars().str.contains(SCI)).height
        if sci_ext:
            msgs.append(f"⚠️ {sci_ext:,} MTN External ids are in scientific notation (e.g. 3.25477E+11): saved from "
                        "Excel as CSV. Upload the original export if External id is used for matching.")
        txt = lambda c: pl.col(c).cast(pl.String).str.strip_chars()
        fee = lambda c: number_expr(c).abs().fill_null(0.0)
        df = df.with_columns(
            ID=txt("ID").str.replace(r"\.0+$", ""),
            EXTERNAL_ID=txt("EXTERNAL_ID"),
            STATUS=txt("STATUS"),
            AMOUNT=number_expr("AMOUNT_RAW"),
            FROM_FEE=fee("FROM_FEE"), TO_FEE=fee("TO_FEE"),
            CURRENCY=txt("CURRENCY").replace("", None).fill_null("GHS"),
            FROM_MSISDN=txt("FROM").str.extract(r"(\d{9,15})/MSISDN", 1),
            TO_MSISDN=txt("TO").str.extract(r"(\d{9,15})/MSISDN", 1),
            TO_MESSAGE=txt("TO_MESSAGE"),
        ).with_columns(
            FEE=(pl.col("FROM_FEE") + pl.col("TO_FEE")).round(2),
            PHONE_NUMBER=pl.coalesce("FROM_MSISDN", "TO_MSISDN"),
            W_REF=pl.col("TO_MESSAGE").str.extract(r"(W\d{8,16})", 1),
            FT_IN_MESSAGE=pl.col("TO_MESSAGE").str.extract(r"(FT\w{10})", 1),
        )
        df = df.with_columns(MATCH_REF=key_from(df))
        dup = df.height - df.unique(subset=["ID"]).height
        if dup:
            df = df.unique(subset=["ID"], keep="first", maintain_order=True)
            msgs.append(f"ℹ️ {dup:,} rows with an Id already seen (overlapping files) removed")
        no_ref = df["MATCH_REF"].null_count()
        if no_ref:
            msgs.append(f"⚠️ {no_ref:,} MTN rows have no matching reference; they can only be proposed")
        st = df["STATUS"].str.to_uppercase().value_counts(sort=True)
        msgs.append("ℹ️ MTN status: " + ", ".join(f"{s} {n:,}" for s, n in st.rows()))
        keep = ["MATCH_REF", "ID", "EXTERNAL_ID", "TXN_TIME", "STATUS", "TYPE", "AMOUNT", "FEE", "FROM_FEE",
                "TO_FEE", "CURRENCY", "PHONE_NUMBER", "FROM_NAME", "TO_NAME", "TO_MESSAGE", "W_REF",
                "FT_IN_MESSAGE", "FROM", "TO", "BALANCE", "SOURCE"]
        return df.select(keep).rename({"SOURCE": "SOURCE_FILE"}), msgs
    return load


def mtn_date(df, p=""):
    return pl.col(f"{p}TXN_TIME").cast(pl.Datetime)
