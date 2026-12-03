"""
Shared engine for suspense GL widgets: every CR leg must have a DR leg with the same reference and amount.

Each suspense GL widget (recons/<id>.py) only describes its own GL in a SuspenseCfg:
  - where the reference is (field, narrative), and how to clean it (e.g. strip a numeric prefix)
  - the narrative key used to propose matches (card account, phone number, …)
  - what an open CR / open DR means for that GL
and gets a loader and an analyse function from make_loader / make_analyse.

T24 extract, '|' or tab separated, no header, 15 fields:
DEBIT_ACCOUNT|FT_REFERENCE|NARRATIVE|REF_FIELD|REF_FIELD_2|BOOKING_DATE|CREDIT_ACCOUNT|CURRENCY|
BRANCH|TXN_CODE|VALUE_DATE|AMOUNT|DATE_TIME|DR_CR|SIGNED_AMOUNT
CR leg: customer (DEBIT_ACCOUNT) -> suspense (CREDIT_ACCOUNT)
DR leg: suspense (DEBIT_ACCOUNT) -> destination (CREDIT_ACCOUNT)
"""
import re
from dataclasses import dataclass, field
from typing import Callable, Optional

import polars as pl

from core.generic import number_expr, read_file, stack
from core.proposals import _osa_distance, describe_ref_difference
from core.review import Check, ReviewResult, compact

COLS = ["DEBIT_ACCOUNT", "FT_REFERENCE", "NARRATIVE", "REF_FIELD", "REF_FIELD_2", "BOOKING_DATE",
        "CREDIT_ACCOUNT", "CURRENCY", "BRANCH", "TXN_CODE", "VALUE_DATE", "AMOUNT", "DATE_TIME", "DR_CR",
        "SIGNED_AMOUNT"]
HEADER_ALIASES = {"PPRD_REF": "REF_FIELD", "PPRD_REF_2": "REF_FIELD_2", "CR_AMOUNT": "SIGNED_AMOUNT"}

T = {
    "PROPOSE_WINDOW_MIN": 120,      # open CR and DR with the same narrative key and amount, this close = HIGH
    "MIN_CONTAINED_REF": 10,        # a reference found inside the other leg's reference (at least this long)
}


@dataclass
class SuspenseCfg:
    ref_label: str                                   # 'PPRD reference', 'USSD reference'
    key_col: str                                     # output column for the narrative key, e.g. 'CARD_ACCOUNT'
    key_label: str                                   # 'card account', 'phone number'
    key_cr: Callable[[pl.Expr], pl.Expr]             # narrative -> key on the CR leg
    key_dr: Callable[[pl.Expr], pl.Expr]             # narrative -> key on the DR leg (pl.col(...) allowed)
    cr_meaning: str
    dr_meaning: str
    ref_field_rx: Optional[str] = None               # the reference field is used only if it matches this
    ref_narrative_rx: list = field(default_factory=list)   # regexes (group 1) to find the reference in the narrative
    strip_digit_prefix: bool = False                 # '101038USSDWL…' -> 'USSDWL…' (prefix kept in REF_PREFIX)
    narrative_amount_rx: Optional[str] = None        # e.g. r'AMT\s*GHS\s*([\d,]+(?:\.\d+)?)' on the CR narrative
    destination_label: str = "destination account"
    ref_fields: tuple = ("REF_FIELD", "REF_FIELD_2")
    ref_starts_with_date: bool = False               # '20261117WQMM…': age open items from that date if earlier
    institution_prefix: bool = False                 # 'MTN-USSD…' -> 'USSD…', 'MTN' kept as PROCESSING_INSTITUTION     # columns D and E; ("REF_FIELD",) = column D only


def phone_key(nar: pl.Expr) -> pl.Expr:
    """First Ghana phone number in the narrative, as 233XXXXXXXXX (0XXXXXXXXX is converted)."""
    p233 = nar.str.extract(r"(233\d{9})", 1)
    p0 = nar.str.extract(r"(?:^|\D)(0[2-5]\d{8})(?:\D|$)", 1)
    return pl.coalesce(p233, pl.lit("233") + p0.str.slice(1))


def _id(col):
    return pl.col(col).cast(pl.String).str.strip_chars().str.replace(r"^(\d+)\.0+$", "${1}").replace("", None)


# ====================================================================== loading
def make_loader(cfg: SuspenseCfg):
    def load(files):
        frames, msgs = [], []
        for name, raw in files:
            try:
                if name.lower().endswith((".xlsx", ".xls", ".xlsm")):
                    got = read_file(raw, name, {"header": False})
                    lbl0, d0 = got[0]
                    first_row = [str(v or "") for v in d0.row(0)] if d0.height else []
                    header = len(first_row) > 1 and not re.match(r"^FT\w+", first_row[1].strip()) and \
                        any(k in " ".join(first_row).upper() for k in ("NARRATIVE", "DR_CR", "AMOUNT", "REFERENCE"))
                    if header:
                        got = read_file(raw, name, {"header": True})
                else:
                    text = raw.decode("utf-8-sig", errors="replace")
                    first = text.split("\n", 1)[0]
                    delim = "|" if "|" in first else ("\t" if "\t" in first else ("," if "," in first else None))
                    parts = first.split(delim) if delim else [first]
                    header = len(parts) > 1 and not re.match(r"^FT\w+", parts[1].strip()) and \
                        any(k in first.upper() for k in ("NARRATIVE", "DR_CR", "AMOUNT", "REFERENCE"))
                    got = read_file(raw, name, {"header": header, "delimiter": delim, "quotes": False})
                    if re.search(r"\d\.\d+E\+\d+", text[:20000]):
                        msgs.append(f"⚠️ {name}: numbers like 1.40001E+12 found. The file was saved from Excel "
                                    "and those digits are lost; upload the original extract (or the .xlsx).")
                for lbl, df in got:
                    if not header:
                        if df.width < len(COLS):
                            raise ValueError(f"expected {len(COLS)} fields, found {df.width}")
                        df = df.select(df.columns[:len(COLS)]).rename(dict(zip(df.columns[:len(COLS)], COLS)))
                    else:
                        df = df.rename({c: HEADER_ALIASES.get(k, k) for c in df.columns if c != "SOURCE"
                                        for k in [re.sub(r"\W+", "_", c.strip().upper())]})
                        missing = [c for c in ["FT_REFERENCE", "NARRATIVE", "AMOUNT", "DR_CR"] if c not in df.columns]
                        if missing:
                            raise ValueError(f"missing columns {missing}")
                    frames.append((lbl, df))
                    msgs.append(f"✅ {lbl}: {df.height:,} rows")
            except Exception as e:
                msgs.append(f"❌ {name}: {e}")
        if not frames:
            raise ValueError("No file could be read. " + " | ".join(msgs))
        df = stack(frames)
        for c in COLS:
            if c not in df.columns:
                df = df.with_columns(pl.lit(None, pl.String).alias(c))

        nar = pl.col("NARRATIVE").cast(pl.String).str.strip_chars().str.replace_all(r"\s{2,}", " ")
        nar_u = nar.str.to_uppercase()
        fld = pl.coalesce(*(pl.col(c).cast(pl.String).str.strip_chars()          # case kept: refs like …EtAD
                              .str.replace(r"^(\d+)\.0+$", "${1}").replace("", None)      # Excel: 94963873740.0
                            for c in cfg.ref_fields))
        if cfg.ref_field_rx:
            fld = pl.when(fld.str.to_uppercase().str.contains(cfg.ref_field_rx)).then(fld)
        in_nar = (pl.coalesce(*(nar.str.extract("(?i)" + rx, 1) for rx in cfg.ref_narrative_rx))
                  if cfg.ref_narrative_rx else pl.lit(None, pl.String))
        df = (df.with_columns(
                NARRATIVE=nar, LEG=pl.col("DR_CR").cast(pl.String).str.strip_chars().str.to_uppercase(),
                AMOUNT_NUM=number_expr("AMOUNT").abs(),
                TXN_TIME=pl.coalesce([pl.col("DATE_TIME").cast(pl.String).str.strip_chars()
                                      .str.strptime(pl.Datetime, f, strict=False)
                                      for f in ["%Y%m%d %H:%M", "%Y%m%d %H:%M:%S", "%Y-%m-%d %H:%M:%S",
                                                "%d/%m/%Y %H:%M"]]),
                BOOKING=pl.col("BOOKING_DATE").cast(pl.String).str.strip_chars().str.replace(r"\.0+$", "")
                          .str.strptime(pl.Date, "%Y%m%d", strict=False),
                DEBIT_ACCOUNT=_id("DEBIT_ACCOUNT"), CREDIT_ACCOUNT=_id("CREDIT_ACCOUNT"),
                REF_IN_FIELD=fld, REF_IN_NARRATIVE=in_nar)
              .with_columns(
                REF_RAW=pl.coalesce("REF_IN_FIELD", "REF_IN_NARRATIVE"),
                REF_SOURCE=pl.when(pl.col("REF_IN_FIELD").is_not_null()).then(pl.lit("field"))
                             .when(pl.col("REF_IN_NARRATIVE").is_not_null()).then(pl.lit("narrative"))
                             .otherwise(pl.lit("none")),
                KEY=pl.when(pl.col("LEG") == "CR").then(cfg.key_cr(nar_u)).otherwise(cfg.key_dr(nar_u)),
                SUSPENSE_ACCOUNT=pl.when(pl.col("LEG") == "CR").then(pl.col("CREDIT_ACCOUNT"))
                                   .otherwise(pl.col("DEBIT_ACCOUNT")),
                FUNDING_ACCOUNT=pl.when(pl.col("LEG") == "CR").then(pl.col("DEBIT_ACCOUNT")),
                DESTINATION_ACCOUNT=pl.when(pl.col("LEG") == "DR").then(pl.col("CREDIT_ACCOUNT")),
                NARRATIVE_AMOUNT=(nar_u.str.extract(cfg.narrative_amount_rx, 1).str.replace_all(",", "")
                                  .cast(pl.Float64, strict=False) if cfg.narrative_amount_rx
                                  else pl.lit(None, pl.Float64))))
        if cfg.institution_prefix:       # 'MTN-USSD2026…' -> institution MTN, reference USSD2026…
            inst = pl.col("REF_RAW").str.extract_groups(r"^([A-Z]{2,6})[-_](.+)$")
            df = df.with_columns(INSTITUTION=inst.struct.field("1"),
                                 _BASE=pl.coalesce(inst.struct.field("2"), pl.col("REF_RAW")))
        else:
            df = df.with_columns(INSTITUTION=pl.lit(None, pl.String), _BASE=pl.col("REF_RAW"))
        if cfg.strip_digit_prefix:
            parts = pl.col("_BASE").str.extract_groups(r"^(\d{1,10})([A-Za-z][A-Za-z0-9]{7,})$")
            df = df.with_columns(REF_PREFIX=parts.struct.field("1"),
                                 REF=pl.coalesce(parts.struct.field("2"), pl.col("_BASE")))
        else:
            df = df.with_columns(REF_PREFIX=pl.lit(None, pl.String), REF=pl.col("_BASE"))
        df = df.drop("_BASE")
        ins = df.filter(pl.col("INSTITUTION").is_not_null())
        if ins.height:
            top = ins.group_by("INSTITUTION", "LEG").len().sort("len", descending=True)
            msgs.append(f"ℹ️ {ins.height:,} references carry a processing institution prefix ("
                        + ", ".join(f"{i}- on {l} {n:,}" for i, l, n in top.rows()[:5])
                        + "); it was removed before matching and is kept in PROCESSING_INSTITUTION")

        # the suspense account is the account that appears most in the 'suspense' position; the other account
        # on each row is the counterparty, whichever column it sits in (some CR legs carry the suspense account
        # in the debit column, e.g. invoice payments funded from an internal GHS… account)
        tops = (df.select(pl.when(pl.col("LEG") == "CR").then(pl.col("CREDIT_ACCOUNT"))
                            .otherwise(pl.col("DEBIT_ACCOUNT")).alias("A")).drop_nulls()["A"].value_counts(sort=True))
        if tops.height:
            susp = tops["A"][0]
            other = (pl.when(pl.col("DEBIT_ACCOUNT") == susp).then(pl.col("CREDIT_ACCOUNT"))
                       .when(pl.col("CREDIT_ACCOUNT") == susp).then(pl.col("DEBIT_ACCOUNT")))
            swapped = df.filter(((pl.col("LEG") == "CR") & (pl.col("DEBIT_ACCOUNT") == susp))
                                | ((pl.col("LEG") == "DR") & (pl.col("CREDIT_ACCOUNT") == susp)))
            df = df.with_columns(
                SUSPENSE_ACCOUNT=pl.when((pl.col("DEBIT_ACCOUNT") == susp) | (pl.col("CREDIT_ACCOUNT") == susp))
                                   .then(pl.lit(susp)).otherwise(pl.col("SUSPENSE_ACCOUNT")),
                FUNDING_ACCOUNT=pl.when(pl.col("LEG") == "CR").then(pl.coalesce(other, pl.col("FUNDING_ACCOUNT"))),
                DESTINATION_ACCOUNT=pl.when(pl.col("LEG") == "DR").then(pl.coalesce(other, pl.col("DESTINATION_ACCOUNT"))))
            if swapped.height:
                cp = swapped.select(pl.when(pl.col("DEBIT_ACCOUNT") == susp).then(pl.col("CREDIT_ACCOUNT"))
                                      .otherwise(pl.col("DEBIT_ACCOUNT")).alias("C"))["C"].value_counts(sort=True)
                msgs.append(f"ℹ️ {swapped.height:,} legs have the suspense account {susp} in the opposite column "
                            f"(counterparty e.g. {cp['C'][0]}); the CR/DR column was followed")
        df = df.with_columns(REF_DATE=(pl.col("REF_RAW").str.slice(0, 8).str.strptime(pl.Date, "%Y%m%d", strict=False)
                                       if cfg.ref_starts_with_date else pl.lit(None, pl.Date)))
        bad = df.filter(~pl.col("LEG").is_in(["CR", "DR"]))
        if bad.height:
            msgs.append(f"⚠️ {bad.height:,} rows with DR_CR not 'CR' or 'DR' were ignored")
            df = df.filter(pl.col("LEG").is_in(["CR", "DR"]))
        dup = df.height - df.unique(subset=["FT_REFERENCE", "LEG"]).height
        if dup:
            df = df.unique(subset=["FT_REFERENCE", "LEG"], keep="first", maintain_order=True)
            msgs.append(f"ℹ️ {dup:,} rows with an FT reference already seen (overlapping files) removed")
        pre = df.filter(pl.col("REF_PREFIX").is_not_null())
        if pre.height:
            top = pre["REF_PREFIX"].value_counts(sort=True).head(3)
            msgs.append(f"ℹ️ {pre.height:,} references start with a number ({', '.join(top['REF_PREFIX'].to_list())}…); "
                        "it was removed before matching and is kept in REF_PREFIX")
        n_nar = df.filter(pl.col("REF_SOURCE") == "narrative").height
        n_none = df.filter(pl.col("REF").is_null()).height
        if n_nar:
            msgs.append(f"ℹ️ {n_nar:,} legs had no {cfg.ref_label} in the reference field; it was taken from the narrative")
        if n_none:
            msgs.append(f"⚠️ {n_none:,} legs have no {cfg.ref_label} anywhere; they can only be proposed, not matched")
        n_key = df.filter(pl.col("KEY").is_null()).height
        if n_key:
            msgs.append(f"ℹ️ {n_key:,} legs have no {cfg.key_label} in the narrative")
        return df, msgs
    return load


# ====================================================================== analysis
def _contained_pairs(a_rows, b_rows, min_len):
    """(i, j) where one reference contains the other (both not equal), for references at least min_len long."""
    out = []
    idx = {}
    for j, r in b_rows:
        idx.setdefault(r, []).append(j)
    for i, r in a_rows:
        if len(r) > 60:
            continue
        seen = set()
        for s in range(len(r)):
            for e in range(s + min_len, len(r) + 1):
                sub = r[s:e]
                if sub != r and sub in idx and sub not in seen:
                    seen.add(sub)
                    out += [(i, j) for j in idx[sub]]
    # and the other direction (the B reference contains the A reference)
    idx_a = {}
    for i, r in a_rows:
        idx_a.setdefault(r, []).append(i)
    for j, r in b_rows:
        if len(r) > 60:
            continue
        seen = set()
        for s in range(len(r)):
            for e in range(s + min_len, len(r) + 1):
                sub = r[s:e]
                if sub != r and sub in idx_a and sub not in seen:
                    seen.add(sub)
                    out += [(i, j) for i in idx_a[sub]]
    return out


def make_analyse(cfg: SuspenseCfg):
    K = cfg.key_col

    def analyse(df: pl.DataFrame) -> ReviewResult:
        conflict = (df.filter(pl.col("REF_IN_FIELD").is_not_null() & pl.col("REF_IN_NARRATIVE").is_not_null()
                              & (pl.col("REF_IN_FIELD") != pl.col("REF_IN_NARRATIVE")))
                      .select("LEG", pl.col("REF_IN_FIELD").alias("REF_FIELD"),
                              pl.col("REF_IN_NARRATIVE").alias("REF_NARRATIVE"), pl.col("AMOUNT_NUM").alias("AMOUNT"),
                              "FT_REFERENCE", "TXN_TIME", "NARRATIVE"))
        nar_amt = (df.filter(pl.col("NARRATIVE_AMOUNT").is_not_null()
                             & ((pl.col("NARRATIVE_AMOUNT") - pl.col("AMOUNT_NUM")).abs() > 0.004))
                     .select("LEG", "REF", pl.col("AMOUNT_NUM").alias("POSTED_AMOUNT"), "NARRATIVE_AMOUNT",
                             "FT_REFERENCE", "TXN_TIME", "NARRATIVE"))
        keep = ["LEG", "REF", "REF_RAW", "REF_PREFIX", "INSTITUTION", "REF_DATE", "AMOUNT_NUM", "KEY", "FUNDING_ACCOUNT", "DESTINATION_ACCOUNT",
                "SUSPENSE_ACCOUNT", "FT_REFERENCE", "TXN_TIME", "BOOKING", "BRANCH", "TXN_CODE", "NARRATIVE",
                "REF_SOURCE"]
        cr = df.filter(pl.col("LEG") == "CR").select(keep).with_row_index("_CR")
        dr = df.filter(pl.col("LEG") == "DR").select(keep).with_row_index("_DR")
        occ = pl.int_range(pl.len()).over("REF", "AMOUNT_NUM").alias("_OCC")

        # ---- 1. match on reference (after cleaning) and amount; repeats paired one-to-one
        crk = cr.filter(pl.col("REF").is_not_null()).with_columns(occ)
        drk = dr.filter(pl.col("REF").is_not_null()).with_columns(occ)
        pairs = crk.join(drk, on=["REF", "AMOUNT_NUM", "_OCC"], how="inner", suffix="_DR")
        matched = pairs.select(
            "REF", pl.col("AMOUNT_NUM").alias("AMOUNT"),
            PROCESSING_INSTITUTION=pl.coalesce("INSTITUTION_DR", "INSTITUTION"),
            MATCH_BASIS=pl.when(pl.col("REF_RAW") == pl.col("REF_RAW_DR")).then(pl.lit("same reference"))
                          .otherwise(pl.lit("same reference after removing prefix ")
                                     + pl.concat_str([pl.col("INSTITUTION_DR") + "-", pl.col("INSTITUTION") + "-",
                                                      "REF_PREFIX_DR", "REF_PREFIX"], separator=" / ",
                                                     ignore_nulls=True)),
            REF_CR=pl.col("REF_RAW"), REF_DR=pl.col("REF_RAW_DR"),
            **{f"{K}_CR": pl.col("KEY"), f"{K}_DR": pl.col("KEY_DR")},
            FUNDING_ACCOUNT=pl.col("FUNDING_ACCOUNT"), DESTINATION_ACCOUNT=pl.col("DESTINATION_ACCOUNT_DR"),
            FT_CR=pl.col("FT_REFERENCE"), FT_DR=pl.col("FT_REFERENCE_DR"),
            TIME_CR=pl.col("TXN_TIME"), TIME_DR=pl.col("TXN_TIME_DR"),
            MINUTES_CR_TO_DR=(pl.col("TXN_TIME_DR") - pl.col("TXN_TIME")).dt.total_minutes(),
            BRANCH_CR=pl.col("BRANCH"),
            KEY_CHECK=pl.when(pl.col("KEY") == pl.col("KEY_DR")).then(pl.lit(f"same {cfg.key_label}"))
                        .when(pl.col("KEY").is_null() | pl.col("KEY_DR").is_null())
                        .then(pl.lit(f"{cfg.key_label} not in narrative"))
                        .otherwise(pl.lit(f"DIFFERENT {cfg.key_label.upper()}")))
        cr_open = cr.filter(~pl.col("_CR").is_in(pairs["_CR"].implode()))
        dr_open = dr.filter(~pl.col("_DR").is_in(pairs["_DR"].implode()))

        # ---- 2. same reference, different amount
        mism = (cr_open.filter(pl.col("REF").is_not_null())
                       .join(dr_open.filter(pl.col("REF").is_not_null()), on="REF", suffix="_DR")
                       .select("REF", pl.col("AMOUNT_NUM").alias("AMOUNT_CR"), pl.col("AMOUNT_NUM_DR").alias("AMOUNT_DR"),
                               (pl.col("AMOUNT_NUM") - pl.col("AMOUNT_NUM_DR")).round(2).alias("DIFFERENCE"),
                               pl.col("FT_REFERENCE").alias("FT_CR"), pl.col("FT_REFERENCE_DR").alias("FT_DR"),
                               pl.col("KEY").alias(K), pl.col("TXN_TIME").alias("TIME_CR"), "_CR", "_DR")
                       .unique(subset=["_CR"], keep="first").unique(subset=["_DR"], keep="first"))

        # ---- 3. proposals for what is still open
        po_cr = cr_open.filter(~pl.col("_CR").is_in(mism["_CR"].implode()))
        po_dr = dr_open.filter(~pl.col("_DR").is_in(mism["_DR"].implode()))
        found = []                                   # (i, j, confidence, basis)
        by_key = (po_cr.filter(pl.col("KEY").is_not_null())
                       .join(po_dr.filter(pl.col("KEY").is_not_null()), on=["KEY", "AMOUNT_NUM"], suffix="_DR")
                       .with_columns(M=(pl.col("TXN_TIME_DR") - pl.col("TXN_TIME")).dt.total_minutes().abs()))
        for i, j, m, d1, d2 in by_key.select("_CR", "_DR", "M", "BOOKING", "BOOKING_DR").rows():
            if m is not None and m <= T["PROPOSE_WINDOW_MIN"]:
                found.append((i, j, "HIGH", f"same {cfg.key_label} and amount (from the narrative), "
                                            f"within {T['PROPOSE_WINDOW_MIN']} min"))
            elif d1 == d2:
                found.append((i, j, "MEDIUM", f"same {cfg.key_label} and amount (from the narrative), same day"))
        a_refs = po_cr.filter(pl.col("REF").is_not_null()).select("_CR", "REF", "AMOUNT_NUM").rows()
        b_refs = po_dr.filter(pl.col("REF").is_not_null()).select("_DR", "REF", "AMOUNT_NUM").rows()
        b_by_amt = {}
        for j, r, a in b_refs:
            b_by_amt.setdefault(a, []).append((j, r))
        for i, r, a in a_refs:
            for j, r2 in b_by_amt.get(a, []):
                if r != r2 and abs(len(r) - len(r2)) <= 1 and _osa_distance(r, r2) <= 1:
                    found.append((i, j, "HIGH", f"{cfg.ref_label} one character off, same amount"))
        amt_cr = {i: a for i, _, a in a_refs}
        amt_dr = {j: a for j, _, a in b_refs}
        for i, j in _contained_pairs([(i, r) for i, r, _ in a_refs], [(j, r) for j, r, _ in b_refs],
                                     T["MIN_CONTAINED_REF"]):
            same = amt_cr[i] == amt_dr[j]
            found.append((i, j, "HIGH" if same else "LOW",
                          f"one {cfg.ref_label} contains the other" + (", same amount" if same else ", amount differs")))
        rank = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}
        t_cr = dict(po_cr.select("_CR", "TXN_TIME").rows())
        t_dr = dict(po_dr.select("_DR", "TXN_TIME").rows())

        def gap(i, j):
            a, b = t_cr.get(i), t_dr.get(j)
            return abs((b - a).total_seconds()) / 60 if a and b else 1e9
        found.sort(key=lambda x: (-rank[x[2]], gap(x[0], x[1])))
        used_c, used_d, chosen = set(), set(), []
        for i, j, conf, basis in found:
            if i in used_c or j in used_d:
                continue
            used_c.add(i); used_d.add(j); chosen.append((i, j, conf, basis))
        if chosen:
            cand = (pl.DataFrame(chosen, schema=["_CR", "_DR", "CONFIDENCE", "BASIS"], orient="row")
                      .with_columns(pl.col("_CR", "_DR").cast(pl.UInt32))
                      .join(po_cr, on="_CR").join(po_dr, on="_DR", suffix="_DR"))
            proposals = (cand.with_row_index("PROPOSAL", offset=1)
                .with_columns(REF_DIFFERENCE=pl.struct("REF_RAW", "REF_RAW_DR").map_elements(
                    lambda s: describe_ref_difference(s["REF_RAW"], s["REF_RAW_DR"])[1], return_dtype=pl.String))
                .select("PROPOSAL", "CONFIDENCE", "BASIS", pl.col("REF_RAW").alias("REF_CR"),
                        pl.col("REF_RAW_DR").alias("REF_DR"), "REF_DIFFERENCE",
                        pl.col("AMOUNT_NUM").alias("AMOUNT_CR"), pl.col("AMOUNT_NUM_DR").alias("AMOUNT_DR"),
                        pl.col("INSTITUTION_DR").alias("PROCESSING_INSTITUTION"),
                        pl.col("KEY").alias(f"{K}_CR"), pl.col("KEY_DR").alias(f"{K}_DR"),
                        pl.col("FT_REFERENCE").alias("FT_CR"), pl.col("FT_REFERENCE_DR").alias("FT_DR"),
                        pl.col("TXN_TIME").alias("TIME_CR"), pl.col("TXN_TIME_DR").alias("TIME_DR"),
                        (pl.col("TXN_TIME_DR") - pl.col("TXN_TIME")).dt.total_minutes().abs().alias("MINUTES_APART"),
                        pl.col("NARRATIVE").alias("CR_NARRATIVE"), pl.col("NARRATIVE_DR").alias("DR_NARRATIVE"))
                .with_columns(OFFICER_DECISION=pl.lit(""), OFFICER_COMMENT=pl.lit("")))
        else:
            proposals = pl.DataFrame()

        # ---- 4. open items, aged against the latest booking date in the file
        as_of = df["BOOKING"].max()
        age = pl.col("AGE_DAYS")

        def open_rows(side, idx, status, used, mism_ids):
            return (side.filter(~pl.col(idx).is_in(list(used | mism_ids)))
                        .with_columns(STATUS=pl.when(pl.col("REF").is_null())
                                        .then(pl.lit(f"{status} (no reference)")).otherwise(pl.lit(status)),
                                      AGE_DAYS=(pl.lit(as_of) - pl.min_horizontal(
                                          pl.col("BOOKING"),
                                          pl.when(pl.col("REF_DATE") <= pl.col("BOOKING")).then(pl.col("REF_DATE"))
                                      )).dt.total_days())
                        .drop(idx))

        open_items = (pl.concat([open_rows(cr_open, "_CR", "CR WITHOUT DR", used_c, set(mism["_CR"].to_list())),
                                 open_rows(dr_open, "_DR", "DR WITHOUT CR", used_d, set(mism["_DR"].to_list()))],
                                how="vertical_relaxed")
                        .with_columns(AGE_BUCKET=pl.when(age <= 0).then(pl.lit("same day"))
                                        .when(age <= 3).then(pl.lit("1-3 days")).when(age <= 7).then(pl.lit("4-7 days"))
                                        .when(age <= 30).then(pl.lit("8-30 days")).otherwise(pl.lit("over 30 days")),
                                      WHAT_IT_MEANS=pl.when(pl.col("LEG") == "CR").then(pl.lit(cfg.cr_meaning))
                                        .otherwise(pl.lit(cfg.dr_meaning)))
                        .select("STATUS", pl.col("REF_RAW").alias("REF"), pl.col("AMOUNT_NUM").alias("AMOUNT"),
                                "AGE_DAYS", "AGE_BUCKET", "WHAT_IT_MEANS",
                                *(["REF_DATE"] if cfg.ref_starts_with_date else []),
                                pl.col("INSTITUTION").alias("PROCESSING_INSTITUTION"), pl.col("KEY").alias(K),
                                "FUNDING_ACCOUNT",
                                "DESTINATION_ACCOUNT", "FT_REFERENCE", "TXN_TIME", "BRANCH", "NARRATIVE", "REF_SOURCE")
                        .sort(["STATUS", "AMOUNT"], descending=[False, True]))

        # ---- 5. duplicates and daily movement
        dups = (df.filter(pl.col("REF").is_not_null()).filter(pl.len().over("REF", "LEG") > 1)
                  .select("LEG", "REF", pl.col("REF_RAW").alias("REFERENCE_AS_POSTED"),
                          pl.col("AMOUNT_NUM").alias("AMOUNT"), pl.col("KEY").alias(K), "FT_REFERENCE", "TXN_TIME",
                          "BRANCH")
                  .sort("REF", "LEG", "TXN_TIME"))
        c = pl.col("AMOUNT_NUM")
        daily = (df.group_by("BOOKING").agg(
                    CR_COUNT=(pl.col("LEG") == "CR").sum(), CR_VALUE=c.filter(pl.col("LEG") == "CR").sum().round(2),
                    DR_COUNT=(pl.col("LEG") == "DR").sum(), DR_VALUE=c.filter(pl.col("LEG") == "DR").sum().round(2))
                   .with_columns(NET_IN_SUSPENSE=(pl.col("CR_VALUE") - pl.col("DR_VALUE")).round(2))
                   .join(open_items.with_columns(BOOKING=pl.col("TXN_TIME").dt.date()).group_by("BOOKING").agg(
                         OPEN_CR_VALUE=pl.col("AMOUNT").filter(pl.col("STATUS").str.starts_with("CR")).sum(),
                         OPEN_DR_VALUE=pl.col("AMOUNT").filter(pl.col("STATUS").str.starts_with("DR")).sum()),
                         on="BOOKING", how="left")
                   .sort("BOOKING"))

        o_cr = open_items.filter(pl.col("STATUS").str.starts_with("CR"))
        o_dr = open_items.filter(pl.col("STATUS").str.starts_with("DR"))
        checks = [
            Check("CR without DR", cfg.cr_meaning + ".", o_cr, "leg"),
            Check("DR without CR", cfg.dr_meaning + ".", o_dr, "leg"),
            Check("Same reference, different amount", "CR and DR share the reference but the amounts differ.",
                  mism.drop("_CR", "_DR"), "pair"),
            Check(f"Matched to a different {cfg.key_label}", f"Reference and amount match, but the {cfg.key_label} "
                  "in the two narratives differs.",
                  matched.filter(pl.col("KEY_CHECK").str.starts_with("DIFFERENT")), "pair"),
            Check("Duplicate legs", "The same reference on more than one CR or more than one DR: possible double "
                  "debit or double payment.", dups, "leg"),
            Check("Reference field vs narrative", "The reference in the reference field differs from the one in "
                  "the narrative: a capture or interface error.", conflict, "leg"),
        ]
        if cfg.narrative_amount_rx:
            checks.append(Check("Narrative amount vs posted amount", "The amount written in the narrative differs "
                                "from the amount posted.", nar_amt, "leg"))
        tot_cr, tot_dr = cr["AMOUNT_NUM"].sum(), dr["AMOUNT_NUM"].sum()
        overview = {
            "Legs": (compact(df.height), f"{cr.height:,} CR (GHS {tot_cr:,.2f}) and {dr.height:,} DR (GHS {tot_dr:,.2f})"),
            "Matched pairs": (compact(matched.height), f"{matched.height / max(cr.height, 1):.1%} of CR legs matched"),
            "CR without DR": (compact(o_cr.height), f"GHS {o_cr['AMOUNT'].sum():,.2f} sitting in suspense"),
            "DR without CR": (compact(o_dr.height), f"GHS {o_dr['AMOUNT'].sum():,.2f} paid out without a CR"),
            "Proposed matches": (compact(proposals.height), "from the narrative key or a near-identical reference"),
        }
        tt = df["TXN_TIME"].drop_nulls()
        period = ((f"Period: {tt.min():%d %b %Y %H:%M} → {tt.max():%d %b %Y %H:%M} · " if tt.len() else "")
                  + f"net movement in suspense GHS {tot_cr - tot_dr:,.2f} (CR − DR) · ageing as of {as_of}")
        tx = df.select("LEG", pl.col("REF_RAW").alias("REFERENCE_AS_POSTED"), pl.col("REF").alias("MATCH_REF"),
                       pl.col("INSTITUTION").alias("PROCESSING_INSTITUTION"),
                       pl.col("AMOUNT_NUM").alias("AMOUNT"), pl.col("KEY").alias(K), "FUNDING_ACCOUNT",
                       "DESTINATION_ACCOUNT", "SUSPENSE_ACCOUNT", "FT_REFERENCE", "TXN_TIME", "BRANCH", "TXN_CODE",
                       "NARRATIVE", "REF_SOURCE", "SOURCE").sort("MATCH_REF", "LEG", nulls_last=True)
        tabs_more = []
        if cfg.institution_prefix:
            m_dr = set(pairs["_DR"].to_list())
            by_inst = (dr.with_columns(M=pl.col("_DR").is_in(list(m_dr)),
                                       PROCESSING_INSTITUTION=pl.col("INSTITUTION").fill_null("(no prefix)"))
                         .group_by("PROCESSING_INSTITUTION").agg(
                             DR_LEGS=pl.len(), DR_VALUE=pl.col("AMOUNT_NUM").sum().round(2),
                             MATCHED=pl.col("M").sum(),
                             MATCHED_VALUE=pl.col("AMOUNT_NUM").filter(pl.col("M")).sum().round(2),
                             NOT_MATCHED=(~pl.col("M")).sum(),
                             NOT_MATCHED_VALUE=pl.col("AMOUNT_NUM").filter(~pl.col("M")).sum().round(2))
                         .sort("DR_VALUE", descending=True))
            tabs_more = [("By processing institution", "DR legs per processing institution (the prefix on the DR "
                          "reference, e.g. MTN- or EXP-), how many matched their CR exactly, and what is not matched yet (open, proposed or amount mismatch).", by_inst)]
        return ReviewResult(
            transactions=tx, flagged_accounts=open_items, checks=checks, notes=[], overview=overview, period=period,
            extra_tabs=[
                ("Proposed matches", f"Open CR and DR legs that look like the same transaction: same {cfg.key_label} "
                 f"and amount from the narrative (within {T['PROPOSE_WINDOW_MIN']} min = HIGH, same day = MEDIUM), a "
                 f"{cfg.ref_label} one character off, or one reference inside the other. Confirm in T24 and record "
                 "a decision.", proposals),
                ("Matched", f"CR and DR legs with the same {cfg.ref_label} and amount. MATCH_BASIS shows whether a "
                 f"prefix was removed; KEY_CHECK compares the {cfg.key_label} in the two narratives.", matched),
                ("Daily movement", "Suspense movement per booking day, and the value still open from each day.",
                 daily)] + tabs_more)
    return analyse


def checks_doc(cfg: SuspenseCfg, extra=()):
    return [
        f"**Match:** each CR leg (customer → suspense) is paired with a DR leg (suspense → {cfg.destination_label}) "
        f"on the {cfg.ref_label} and the exact amount."
        + (" A processing institution prefix (MTN-, EXP-, HUB-…) is removed first and kept as "
           "PROCESSING_INSTITUTION." if cfg.institution_prefix else "")
        + (" A numeric prefix on the reference (e.g. 101038USSDWL… → USSDWL…) is removed first." if cfg.strip_digit_prefix else ""),
        f"**Proposals:** open legs are paired on the {cfg.key_label} read from the narratives plus the amount, within "
        "2 hours (HIGH) or the same day (MEDIUM); or a reference one character off; or one reference inside the other.",
        "**Exceptions:** CR without DR, DR without CR, same reference with a different amount, a match whose "
        f"{cfg.key_label} differs, duplicate legs, and reference field vs narrative disagreements.",
        "**Ageing:** open legs by days since booking, as of the latest booking date in the file.",
        *extra,
    ]
