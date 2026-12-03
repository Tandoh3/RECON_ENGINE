"""
BoG Recon — LIVE (Payments & interbank).

Our account at the Bank of Ghana: the BoG statement vs the T24 entries for the same account.

T24 extract ('|' separated, no header):
  0 VALUE_DATE | 1 DESCRIPTION | 2 ACCOUNT | 3 | 4 AMOUNT (signed, '-' = debit) | 5 T24_REF (AAACT…) |
  6 ACCOUNT | 7 | 8 | 9 | 10 STMT_ID
BoG statement (Excel 'Statement Report', or the same layout as CSV):
  header block: Account No, Business Date, Opening/Closing Balance, Total Debit/Credit (count and value)
  transaction rows: A no., C date, E type (NSI, SCCT…), F reference, I BIC, J narrative,
                    M debit no., O DEBIT amount, R credit no., S CREDIT amount

Every BoG debit must cancel against a T24 entry and every BoG credit likewise; there is no shared
reference, so the match is on direction + exact amount (+ date), with a reference cross-check first.
Direction: as a mirror (BoG credit = T24 debit) or the same (BoG credit = T24 credit); the engine
picks whichever explains more items and says which it used.
"""
import re
from datetime import date

import polars as pl

from core.generic import number_expr, read_file, stack
from core.review import Check, ReviewResult, ReviewSpec, compact

T = {
    "DATE_WINDOW_DAYS": 3,          # same amount on a different date: proposed, if within this many days
    "MAX_GROUP_SIZE": 4,            # netting proposals: up to this many items on one side make one item on the other
    "MAX_ITEMS_PER_DAY_FOR_GROUPS": 300,   # skip the combination search on days busier than this
}
TOKEN_RX = r"[A-Z0-9]{8,}"


def _col_letter(i):
    return "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[i] if i < 26 else str(i)


def _num(v):
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        x = float(s)
    except ValueError:
        return None
    return -x if neg else x


def _date8(v):
    s = re.sub(r"\.0+$", "", str(v or "").strip())
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    return None


def _tokens(*vals):
    out = set()
    for v in vals:
        for t in re.findall(TOKEN_RX, str(v or "").upper()):
            if re.search(r"\d", t) and not re.fullmatch(r"20\d{6}", t):    # skip dates like 20261130
                out.add(t.lstrip("0") or t)
    return sorted(out)


# ====================================================================== T24
T24_COLS = ["VALUE_DATE", "DESCRIPTION", "ACCOUNT", "FIELD_4", "AMOUNT", "T24_REF", "ACCOUNT_2", "FIELD_8",
            "FIELD_9", "FIELD_10", "STMT_ID"]


def load_t24(files):
    frames, msgs = [], []
    for name, raw in files:
        try:
            for lbl, d in read_file(raw, name, {"header": False, "quotes": False}):
                if d.width < 5:
                    raise ValueError(f"expected at least 5 fields, found {d.width}; is this the T24 extract?")
                cols = d.columns[:len(T24_COLS)]
                d = d.select(cols).rename(dict(zip(cols, T24_COLS[:len(cols)])))
                for c in T24_COLS:
                    if c not in d.columns:
                        d = d.with_columns(pl.lit(None, pl.String).alias(c))
                frames.append((lbl, d))
        except Exception as e:
            msgs.append(f"❌ {name}: {e}")
    if not frames:
        raise ValueError("No T24 file could be read. " + " | ".join(msgs))
    df = stack(frames).with_columns(pl.all().cast(pl.String).str.strip_chars())
    df = df.with_columns(DATE=pl.col("VALUE_DATE").map_elements(_date8, return_dtype=pl.Date),
                         SIGNED=number_expr("AMOUNT"))
    bad = df.filter(pl.col("DATE").is_null() | pl.col("SIGNED").is_null())
    if bad.height:
        msgs.append(f"ℹ️ {bad.height:,} T24 lines without a date or amount (headers, totals) were skipped")
    df = df.filter(pl.col("DATE").is_not_null() & pl.col("SIGNED").is_not_null())
    if df["STMT_ID"].null_count() < df.height:
        dup = df.height - df.unique(subset=["STMT_ID", "SIGNED"]).height
        if dup:
            df = df.unique(subset=["STMT_ID", "SIGNED"], keep="first", maintain_order=True)
            msgs.append(f"ℹ️ {dup:,} T24 lines with a statement id already seen (overlapping files) removed")
    df = df.with_columns(
        DIRECTION=pl.when(pl.col("SIGNED") < 0).then(pl.lit("DR")).otherwise(pl.lit("CR")),
        AMOUNT=pl.col("SIGNED").abs().round(2),
        TOKENS=pl.struct("T24_REF", "FIELD_4", "FIELD_8", "FIELD_9", "FIELD_10", "DESCRIPTION").map_elements(
            lambda s: _tokens(*s.values()), return_dtype=pl.List(pl.String)),
    )
    msgs.append(f"✅ T24: {df.height:,} entries ({(df['DIRECTION'] == 'DR').sum():,} debits, "
                f"{(df['DIRECTION'] == 'CR').sum():,} credits), account(s) "
                + ", ".join(df["ACCOUNT"].drop_nulls().unique().sort().to_list()[:3]))
    return df.select("DATE", "DIRECTION", "AMOUNT", "SIGNED", "DESCRIPTION", "T24_REF", "STMT_ID", "ACCOUNT",
                     "FIELD_4", "FIELD_8", "FIELD_9", "FIELD_10", "TOKENS", "SOURCE"), msgs


# ====================================================================== BoG statement
POS = {"SEQ": 0, "DATE": 2, "TYPE": 4, "REFERENCE": 5, "BIC": 8, "NARRATIVE": 9,
       "DR_NO": 12, "DEBIT": 14, "CR_NO": 17, "CREDIT": 18}          # A C E F I J M O R S


def _header_value(row, i):
    for v in row[i + 1:]:
        if str(v or "").strip():
            return str(v).strip()
    return None


def _parse_statement(grid, label):
    """grid: list of rows (lists of strings). Returns (header dict, transaction rows, messages)."""
    head, rows, msgs = {"FILE": label}, [], []
    for r in grid[:20]:
        for i, v in enumerate(r):
            t = str(v or "").strip().lower().rstrip(":").strip()
            if not t:
                continue
            val = _header_value(r, i)
            if t.startswith("account n"):
                head["ACCOUNT_NO"] = val
            elif t.startswith("business date"):
                head["BUSINESS_DATE"] = val
            elif t.startswith("opening balance"):
                head["OPENING_BALANCE"] = _num(val)
            elif t.startswith("closing balance"):
                head["CLOSING_BALANCE"] = _num(val)
            elif t.startswith("statement no"):
                head["STATEMENT_NO"] = val
            elif t.startswith("total debit"):
                key = "TOTAL_DEBIT_VALUE" if (t == "total debit" or i >= 10) else "TOTAL_DEBIT_COUNT"
                head[key] = _num(val)
            elif t.startswith("total credi"):
                key = "TOTAL_CREDIT_VALUE" if (t == "total credit" or i >= 10) else "TOTAL_CREDIT_COUNT"
                head[key] = _num(val)
    width = max((len(r) for r in grid), default=0)
    if width < POS["CREDIT"] + 1:
        msgs.append(f"⚠️ {label}: only {width} columns found; expected the debit amount in column O and the "
                    "credit amount in column S")
    for n, r in enumerate(grid):
        r = list(r) + [None] * (POS["CREDIT"] + 1 - len(r))
        seq = re.sub(r"\.0+$", "", str(r[POS["SEQ"]] or "").strip())
        d = _date8(r[POS["DATE"]])
        if not seq.isdigit() or d is None:
            continue
        dr, cr = _num(r[POS["DEBIT"]]), _num(r[POS["CREDIT"]])
        other = " ".join(str(v).strip() for j, v in enumerate(r) if v and j not in POS.values())
        rows.append({
            "FILE": label, "ROW": n + 1, "SEQ": int(seq), "DATE": d,
            "TYPE": str(r[POS["TYPE"]] or "").strip(), "REFERENCE": str(r[POS["REFERENCE"]] or "").strip(),
            "BIC": str(r[POS["BIC"]] or "").strip(),
            "NARRATIVE": re.sub(r"\s+", " ", str(r[POS["NARRATIVE"]] or "")).strip(),
            "DR_NO": _num(r[POS["DR_NO"]]), "DEBIT": dr, "CR_NO": _num(r[POS["CR_NO"]]), "CREDIT": cr,
            "OTHER_TEXT": other,
        })
    return head, rows, msgs


def load_bog(files):
    heads, rows, msgs = [], [], []
    for name, raw in files:
        try:
            for lbl, d in read_file(raw, name, {"header": False}):
                grid = [list(r) for r in d.cast(pl.String).rows()]
                h, rr, m = _parse_statement(grid, lbl)
                heads.append(h)
                rows += rr
                msgs += m
                msgs.append(f"✅ {lbl}: {len(rr):,} statement lines, account {h.get('ACCOUNT_NO', '?')}, "
                            f"business date {h.get('BUSINESS_DATE', '?')}")
        except Exception as e:
            msgs.append(f"❌ {name}: {e}")
    if not rows:
        raise ValueError("No BoG statement lines found (rows with a number in column A and a date in column C). "
                         + " | ".join(msgs))
    df = pl.DataFrame(rows, infer_schema_length=None)
    both = df.filter(pl.col("DEBIT").is_not_null() & pl.col("CREDIT").is_not_null()).height
    none = df.filter(pl.col("DEBIT").is_null() & pl.col("CREDIT").is_null()).height
    if both:
        msgs.append(f"!{both:,} BoG lines have both a debit (O) and a credit (S); the debit was used")
    if none:
        msgs.append(f"!{none:,} BoG lines have no amount in column O or S; check the column layout")
    df = (df.filter(pl.col("DEBIT").is_not_null() | pl.col("CREDIT").is_not_null())
            .with_columns(DIRECTION=pl.when(pl.col("DEBIT").is_not_null()).then(pl.lit("DR")).otherwise(pl.lit("CR")),
                          AMOUNT=pl.coalesce("DEBIT", "CREDIT").abs().round(2),
                          NO=pl.when(pl.col("DEBIT").is_not_null()).then(pl.col("DR_NO")).otherwise(pl.col("CR_NO")))
            .with_columns(TOKENS=pl.struct("REFERENCE", "NARRATIVE", "OTHER_TEXT").map_elements(
                lambda s: _tokens(*s.values()), return_dtype=pl.List(pl.String))))
    hcols = ["ACCOUNT_NO", "BUSINESS_DATE", "STATEMENT_NO", "OPENING_BALANCE", "CLOSING_BALANCE",
             "TOTAL_DEBIT_VALUE", "TOTAL_CREDIT_VALUE", "TOTAL_DEBIT_COUNT", "TOTAL_CREDIT_COUNT"]
    head = pl.DataFrame([{"FILE": h["FILE"], **{f"H_{c}": h.get(c) for c in hcols}} for h in heads],
                        schema={"FILE": pl.String, **{f"H_{c}": (pl.String if c in hcols[:3] else pl.Float64)
                                                       for c in hcols}})
    return df.join(head, on="FILE", how="left"), msgs


# ====================================================================== matching
def _control(bog: pl.DataFrame) -> pl.DataFrame:
    heads = [{k[2:] if k.startswith("H_") else k: v for k, v in r.items()}
             for r in bog.select("FILE", pl.selectors.starts_with("H_")).unique("FILE", maintain_order=True).to_dicts()]
    out = []
    for h in heads:
        f = bog.filter(pl.col("FILE") == h["FILE"])
        d, c = f.filter(pl.col("DIRECTION") == "DR"), f.filter(pl.col("DIRECTION") == "CR")
        sd, sc = round(d["AMOUNT"].sum(), 2), round(c["AMOUNT"].sum(), 2)
        ob, cb = h.get("OPENING_BALANCE"), h.get("CLOSING_BALANCE")

        def line(check, stated, computed):
            ok = None if stated is None or computed is None else abs(stated - computed) < 0.005
            out.append({"FILE": h["FILE"], "CHECK": check, "STATEMENT_SAYS": stated, "COMPUTED": computed,
                        "DIFFERENCE": None if ok is None else round(computed - stated, 2),
                        "RESULT": "n/a" if ok is None else ("OK" if ok else "DIFFERS")})
        line("Total debit value (sum of column O)", h.get("TOTAL_DEBIT_VALUE"), sd)
        line("Total credit value (sum of column S)", h.get("TOTAL_CREDIT_VALUE"), sc)
        line("Number of debits", h.get("TOTAL_DEBIT_COUNT"), float(d.height))
        line("Number of credits", h.get("TOTAL_CREDIT_COUNT"), float(c.height))
        line("Closing = opening - debits + credits", cb,
             None if ob is None else round(ob - sd + sc, 2))
        for side, part, col in [("debit", d, "DR_NO"), ("credit", c, "CR_NO")]:
            nos = sorted(int(x) for x in part[col].drop_nulls().to_list())
            gaps = sorted(set(range(1, (max(nos) if nos else 0) + 1)) - set(nos))
            out.append({"FILE": h["FILE"], "CHECK": f"{side.title()} numbering 1..{max(nos) if nos else 0} complete",
                        "STATEMENT_SAYS": float(max(nos)) if nos else None, "COMPUTED": float(len(set(nos))),
                        "DIFFERENCE": float(len(gaps)),
                        "RESULT": "OK" if not gaps else "MISSING NO. " + ", ".join(map(str, gaps[:10]))})
    return pl.DataFrame(out, infer_schema_length=None) if out else pl.DataFrame()


def _subset_matches(items, targets, max_k, max_n):
    """items: [(id, signed_value)], targets: [(id, value)] -> [(target_id, [item ids])], exact to the cent,
    each item and target used once. Small greedy search over combinations of up to max_k items."""
    from itertools import combinations
    if len(items) > max_n or not items or not targets:
        return []
    cents = [(i, round(v * 100)) for i, v in items]
    by_sum = {}
    for k in range(2, max_k + 1):
        if k > 2 and len(cents) > 60:              # keep the search small on busy days
            break
        for combo in combinations(cents, k):
            s = sum(v for _, v in combo)
            by_sum.setdefault(s, []).append([i for i, _ in combo])
    used, out = set(), []
    for t_id, t_val in targets:
        for ids in by_sum.get(round(t_val * 100), []):
            if not used.intersection(ids):
                used.update(ids)
                out.append((t_id, ids))
                break
    return out


def analyse(data: dict) -> ReviewResult:
    t24 = data["t24"].with_row_index("T24_ID")
    bog = data["bog"].with_row_index("BOG_ID")
    control = _control(bog)

    # ---- which way round: mirror (BoG CR = T24 DR) or same (BoG CR = T24 CR)?
    def count(mode):
        b = bog.with_columns(EXPECT=(pl.when(pl.col("DIRECTION") == "CR").then(pl.lit("DR")).otherwise(pl.lit("CR"))
                                     if mode == "mirror" else pl.col("DIRECTION")))
        return b.join(t24, left_on=["EXPECT", "AMOUNT"], right_on=["DIRECTION", "AMOUNT"]).height
    n_mirror, n_same = count("mirror"), count("same")
    mode = "same" if n_same > n_mirror else "mirror"
    bog = bog.with_columns(EXPECT=(pl.when(pl.col("DIRECTION") == "CR").then(pl.lit("DR")).otherwise(pl.lit("CR"))
                                   if mode == "mirror" else pl.col("DIRECTION")))
    mode_note = ("BoG credit = T24 debit and BoG debit = T24 credit (mirror)" if mode == "mirror"
                 else "BoG credit = T24 credit and BoG debit = T24 debit (same direction)")

    pairs = []                                    # (BOG_ID, T24_ID, basis, days apart)
    used_b, used_t = set(), set()

    def take(rows, basis):
        for b_id, t_id, days in rows:
            if b_id in used_b or t_id in used_t:
                continue
            used_b.add(b_id); used_t.add(t_id)
            pairs.append((b_id, t_id, basis, days))

    # 1. a reference token shared by both sides + same amount + right direction
    bt = bog.select("BOG_ID", "EXPECT", "AMOUNT", "DATE", "TOKENS").explode("TOKENS").drop_nulls("TOKENS")
    tt = t24.select("T24_ID", "DIRECTION", "AMOUNT", "DATE", "TOKENS").explode("TOKENS").drop_nulls("TOKENS")
    ref = (bt.join(tt, left_on=["TOKENS", "EXPECT", "AMOUNT"], right_on=["TOKENS", "DIRECTION", "AMOUNT"], suffix="_T")
             .with_columns(D=(pl.col("DATE_T") - pl.col("DATE")).dt.total_days().abs())
             .sort("D").unique(subset=["BOG_ID", "T24_ID"], keep="first", maintain_order=True))
    take(ref.select("BOG_ID", "T24_ID", "D").rows(), "reference + amount")

    # 2. same amount, same date, right direction (repeats paired one-to-one)
    occ = pl.int_range(pl.len()).over("DATE", "K_DIR", "AMOUNT").alias("_OCC")
    b2 = bog.filter(~pl.col("BOG_ID").is_in(list(used_b))).with_columns(K_DIR=pl.col("EXPECT")).with_columns(occ)
    t2 = t24.filter(~pl.col("T24_ID").is_in(list(used_t))).with_columns(K_DIR=pl.col("DIRECTION")).with_columns(occ)
    same_day = b2.join(t2, on=["DATE", "K_DIR", "AMOUNT", "_OCC"], suffix="_T")
    take([(b, t, 0) for b, t in same_day.select("BOG_ID", "T24_ID").rows()], "amount + date")

    # ---- proposals among what is left
    props = []                                    # dicts
    pid = 0
    # 3. same amount, different date (within the window): nearest first
    b3 = bog.filter(~pl.col("BOG_ID").is_in(list(used_b)))
    t3 = t24.filter(~pl.col("T24_ID").is_in(list(used_t)))
    near = (b3.join(t3, left_on=["EXPECT", "AMOUNT"], right_on=["DIRECTION", "AMOUNT"], suffix="_T")
              .with_columns(D=(pl.col("DATE_T") - pl.col("DATE")).dt.total_days())
              .filter(pl.col("D").abs() <= T["DATE_WINDOW_DAYS"])
              .sort(pl.col("D").abs()))
    pb, pt = set(), set()
    for b_id, t_id, d in near.select("BOG_ID", "T24_ID", "D").rows():
        if b_id in pb or t_id in pt:
            continue
        pb.add(b_id); pt.add(t_id); pid += 1
        props.append({"PROPOSAL": pid, "CONFIDENCE": "HIGH" if abs(d) <= 1 else "MEDIUM",
                      "BASIS": f"same amount, {abs(d)} day(s) apart", "BOG_IDS": [b_id], "T24_IDS": [t_id]})

    # 4. netting: several items on one side that add up (debits minus credits) to one item on the other
    left_b = bog.filter(~pl.col("BOG_ID").is_in(list(used_b | pb)))
    left_t = t24.filter(~pl.col("T24_ID").is_in(list(used_t | pt)))
    # 4a. T24 entries with the same description on the same date netting to one BoG line
    grp = (left_t.group_by("DATE", "DESCRIPTION")
                 .agg(NET=pl.col("SIGNED").sum().round(2), IDS=pl.col("T24_ID"), N=pl.len())
                 .filter(pl.col("N") > 1)
                 .with_columns(K_DIR=pl.when(pl.col("NET") < 0).then(pl.lit("DR")).otherwise(pl.lit("CR")),
                               AMOUNT=pl.col("NET").abs()))
    for row in (grp.join(left_b, left_on=["DATE", "K_DIR", "AMOUNT"], right_on=["DATE", "EXPECT", "AMOUNT"])
                   .select("BOG_ID", "IDS", "N", "DESCRIPTION").rows()):
        b_id, ids, n, desc = row
        if b_id in pb or pt.intersection(ids):
            continue
        pb.add(b_id); pt.update(ids); pid += 1
        props.append({"PROPOSAL": pid, "CONFIDENCE": "HIGH",
                      "BASIS": f"{n} T24 entries '{desc}' on the same day net to this BoG line",
                      "BOG_IDS": [b_id], "T24_IDS": list(ids)})
    # 4b. any 2..k items netting to one item on the other side, same date
    sgn_t = {r[0]: r[1] for r in left_t.select("T24_ID", "SIGNED").rows()}
    for day in sorted(set(left_b["DATE"].to_list()) | set(left_t["DATE"].to_list())):
        tb = left_b.filter((pl.col("DATE") == day) & ~pl.col("BOG_ID").is_in(list(pb)))
        tl = left_t.filter((pl.col("DATE") == day) & ~pl.col("T24_ID").is_in(list(pt)))
        # T24 items (signed, in T24 terms) -> one BoG line (in T24 terms: EXPECT direction)
        targets = [(b, a if e == "CR" else -a) for b, e, a in tb.select("BOG_ID", "EXPECT", "AMOUNT").rows()]
        for b_id, ids in _subset_matches([(i, sgn_t[i]) for i in tl["T24_ID"].to_list()], targets,
                                         T["MAX_GROUP_SIZE"], T["MAX_ITEMS_PER_DAY_FOR_GROUPS"]):
            pb.add(b_id); pt.update(ids); pid += 1
            props.append({"PROPOSAL": pid, "CONFIDENCE": "MEDIUM",
                          "BASIS": f"{len(ids)} T24 entries net to this BoG line (same day)",
                          "BOG_IDS": [b_id], "T24_IDS": ids})
        tb = tb.filter(~pl.col("BOG_ID").is_in(list(pb)))
        tl = tl.filter(~pl.col("T24_ID").is_in(list(pt)))
        # BoG lines (in T24 terms) -> one T24 entry
        b_items = [(b, a if e == "CR" else -a) for b, e, a in tb.select("BOG_ID", "EXPECT", "AMOUNT").rows()]
        for t_id, ids in _subset_matches(b_items, [(i, sgn_t[i]) for i in tl["T24_ID"].to_list()],
                                         T["MAX_GROUP_SIZE"], T["MAX_ITEMS_PER_DAY_FOR_GROUPS"]):
            pt.add(t_id); pb.update(ids); pid += 1
            props.append({"PROPOSAL": pid, "CONFIDENCE": "MEDIUM",
                          "BASIS": f"{len(ids)} BoG lines net to this T24 entry (same day)",
                          "BOG_IDS": ids, "T24_IDS": [t_id]})

    # 5. a debit and a credit of the same amount on the same side cancel each other (reversals)
    cancelled, cb, ct = [], set(), set()
    for side, df, idc, used, prop in [("BoG", bog, "BOG_ID", used_b, pb), ("T24", t24, "T24_ID", used_t, pt)]:
        rest = df.filter(~pl.col(idc).is_in(list(used | prop)))
        o = pl.int_range(pl.len()).over("AMOUNT").alias("_O")
        drs = rest.filter(pl.col("DIRECTION") == "DR").sort("DATE").with_columns(o)
        crs = rest.filter(pl.col("DIRECTION") == "CR").sort("DATE").with_columns(o)
        for a, b in drs.join(crs, on=["AMOUNT", "_O"], suffix="_C").select(idc, f"{idc}_C").rows():
            (cb if side == "BoG" else ct).update([a, b])
            cancelled.append({"SIDE": side, "DEBIT_ID": a, "CREDIT_ID": b})

    # ---- tables
    def view_b(ids):
        return bog.filter(pl.col("BOG_ID").is_in(list(ids)))

    def view_t(ids):
        return t24.filter(pl.col("T24_ID").is_in(list(ids)))
    bcols = ["BOG_ID", "DATE", "DIRECTION", "AMOUNT", "NO", "TYPE", "REFERENCE", "BIC", "NARRATIVE", "FILE", "ROW"]
    tcols = ["T24_ID", "DATE", "DIRECTION", "SIGNED", "AMOUNT", "DESCRIPTION", "T24_REF", "STMT_ID"]
    pr = pl.DataFrame(pairs, schema=["BOG_ID", "T24_ID", "MATCH_BASIS", "DAYS_APART"], orient="row") \
        .with_columns(pl.col("BOG_ID", "T24_ID").cast(pl.UInt32))
    matched = (pr.join(bog.select(bcols), on="BOG_ID")
                 .join(t24.select(tcols), on="T24_ID", suffix="_T24")
                 .select("MATCH_BASIS", pl.col("DATE").alias("BOG_DATE"), pl.col("DATE_T24").alias("T24_DATE"),
                         pl.col("DIRECTION").alias("BOG_DIR"), pl.col("DIRECTION_T24").alias("T24_DIR"), "AMOUNT",
                         pl.col("TYPE").alias("BOG_TYPE"), pl.col("REFERENCE").alias("BOG_REFERENCE"),
                         pl.col("NARRATIVE").alias("BOG_NARRATIVE"), "DESCRIPTION", "T24_REF", "STMT_ID")
                 .sort("BOG_DATE", "AMOUNT", descending=[False, True]))

    prop_rows = []
    for p in props:
        bb, tt_ = view_b(p["BOG_IDS"]), view_t(p["T24_IDS"])
        b_net = sum(a if d == "CR" else -a for d, a in bb.select("DIRECTION", "AMOUNT").rows())
        t_net = sum(tt_["SIGNED"].to_list())
        prop_rows.append({
            "PROPOSAL": p["PROPOSAL"], "CONFIDENCE": p["CONFIDENCE"], "BASIS": p["BASIS"],
            "BOG_LINES": len(p["BOG_IDS"]), "T24_ENTRIES": len(p["T24_IDS"]),
            "BOG_NET": round(b_net, 2), "T24_NET": round(t_net, 2),
            "BOG_DATES": ", ".join(sorted({str(x) for x in bb["DATE"].to_list()})),
            "T24_DATES": ", ".join(sorted({str(x) for x in tt_["DATE"].to_list()})),
            "BOG_REFERENCES": ", ".join(bb["REFERENCE"].to_list()),
            "T24_REFERENCES": ", ".join(x or "" for x in tt_["T24_REF"].to_list()),
            "T24_DESCRIPTIONS": ", ".join(sorted({x or "" for x in tt_["DESCRIPTION"].to_list()})),
            "OFFICER_DECISION": "", "OFFICER_COMMENT": ""})
    proposals = pl.DataFrame(prop_rows) if prop_rows else pl.DataFrame()

    canc = []
    for c in cancelled:
        src = bog if c["SIDE"] == "BoG" else t24
        idc = "BOG_ID" if c["SIDE"] == "BoG" else "T24_ID"
        refc = "REFERENCE" if c["SIDE"] == "BoG" else "T24_REF"
        a = src.filter(pl.col(idc) == c["DEBIT_ID"]).row(0, named=True)
        b = src.filter(pl.col(idc) == c["CREDIT_ID"]).row(0, named=True)
        canc.append({"SIDE": c["SIDE"], "AMOUNT": a["AMOUNT"], "DEBIT_DATE": a["DATE"], "CREDIT_DATE": b["DATE"],
                     "DEBIT_REFERENCE": a[refc], "CREDIT_REFERENCE": b[refc],
                     "DEBIT_DETAIL": a.get("NARRATIVE") or a.get("DESCRIPTION"),
                     "CREDIT_DETAIL": b.get("NARRATIVE") or b.get("DESCRIPTION")})
    cancelled_df = pl.DataFrame(canc) if canc else pl.DataFrame()

    as_of = max(bog["DATE"].max(), t24["DATE"].max())
    gone_b, gone_t = used_b | pb | cb, used_t | pt | ct
    ub = bog.filter(~pl.col("BOG_ID").is_in(list(gone_b))).with_columns(
        SIDE=pl.lit("BoG"),
        STATUS=pl.lit("ON BOG, NOT IN T24"),
        WHAT_IT_MEANS=pl.when(pl.col("DIRECTION") == "CR")
                        .then(pl.lit("BoG credited the account; not booked in T24"))
                        .otherwise(pl.lit("BoG debited the account; not booked in T24")),
        DETAIL=pl.col("NARRATIVE"), REF=pl.col("REFERENCE"), KIND=pl.col("TYPE"))
    ut = t24.filter(~pl.col("T24_ID").is_in(list(gone_t))).with_columns(
        SIDE=pl.lit("T24"),
        STATUS=pl.lit("IN T24, NOT ON BOG"),
        WHAT_IT_MEANS=pl.lit("Booked in T24; not on the BoG statement (in transit, wrong account or wrong amount)"),
        DETAIL=pl.col("DESCRIPTION"), REF=pl.col("T24_REF"), KIND=pl.lit(None, pl.String))
    keep = ["STATUS", "SIDE", "DATE", "DIRECTION", "AMOUNT", "REF", "KIND", "DETAIL", "WHAT_IT_MEANS"]
    unrec = (pl.concat([ub.select(keep), ut.select(keep)], how="vertical_relaxed")
               .with_columns(AGE_DAYS=(pl.lit(as_of) - pl.col("DATE")).dt.total_days(),
                             AMOUNT_KEY=pl.col("AMOUNT").map_elements(lambda x: f"{x:.2f}", return_dtype=pl.String))
               .rename({"REF": "REFERENCE", "KIND": "BOG_TYPE"})
               .sort(["AMOUNT"], descending=True))

    # ---- overall movement (in T24 terms) and the difference explained by open items
    bog_net = round(sum(a if e == "CR" else -a for e, a in bog.select("EXPECT", "AMOUNT").rows()), 2)
    t24_net = round(t24["SIGNED"].sum(), 2)
    daily = (pl.concat([
        bog.group_by("DATE").agg(BOG_DEBITS=pl.col("AMOUNT").filter(pl.col("DIRECTION") == "DR").sum(),
                                 BOG_CREDITS=pl.col("AMOUNT").filter(pl.col("DIRECTION") == "CR").sum()),
        t24.group_by("DATE").agg(T24_DEBITS=pl.col("AMOUNT").filter(pl.col("DIRECTION") == "DR").sum(),
                                 T24_CREDITS=pl.col("AMOUNT").filter(pl.col("DIRECTION") == "CR").sum())],
        how="diagonal_relaxed").group_by("DATE").agg(pl.all().sum())
        .join(unrec.group_by("DATE").agg(OPEN_ITEMS=pl.len(), OPEN_VALUE=pl.col("AMOUNT").sum()), on="DATE", how="left")
        .sort("DATE"))

    ctrl_bad = control.filter(~pl.col("RESULT").is_in(["OK", "n/a"])) if control.height else pl.DataFrame()
    dup_b = (bog.filter(pl.len().over("REFERENCE", "AMOUNT", "DIRECTION") > 1)
                .filter(pl.col("REFERENCE") != "").select(bcols).sort("REFERENCE"))
    dup_t = (t24.filter(pl.col("T24_REF").is_not_null() & (pl.len().over("T24_REF", "SIGNED") > 1))
                .select(tcols).sort("T24_REF"))
    old = unrec.filter(pl.col("AGE_DAYS") > T["DATE_WINDOW_DAYS"])
    checks = [
        Check("BoG items not in T24", "Lines on the BoG statement with no T24 entry: book them or investigate.",
              unrec.filter(pl.col("SIDE") == "BoG"), "line"),
        Check("T24 items not on BoG", "T24 entries with no BoG line: in transit, wrong account or wrong amount.",
              unrec.filter(pl.col("SIDE") == "T24"), "line"),
        Check("Statement control totals", "The statement's own totals, balances and numbering (columns M and R) "
              "do not add up: lines may be missing from the file.", ctrl_bad, "check"),
        Check("Duplicate lines", "The same reference and amount more than once on BoG, or the same T24 "
              "reference and amount more than once in T24.",
              pl.concat([dup_b.with_columns(SIDE=pl.lit("BoG")).select("SIDE", "DATE", "AMOUNT", "REFERENCE"),
                         dup_t.with_columns(SIDE=pl.lit("T24")).select("SIDE", "DATE", "AMOUNT",
                                                                       pl.col("T24_REF").alias("REFERENCE"))],
                        how="vertical_relaxed"), "line"),
        Check(f"Open longer than {T['DATE_WINDOW_DAYS']} days", "Unreconciled items older than the date window.",
              old, "line"),
    ]
    n_match = len(pairs)
    overview = {
        "BoG lines": (compact(bog.height), f"{(bog['DIRECTION'] == 'DR').sum():,} debits, "
                                           f"{(bog['DIRECTION'] == 'CR').sum():,} credits"),
        "T24 entries": (compact(t24.height), f"{(t24['DIRECTION'] == 'DR').sum():,} debits, "
                                            f"{(t24['DIRECTION'] == 'CR').sum():,} credits"),
        "Matched pairs": (compact(n_match), f"{n_match / max(bog.height, 1):.1%} of BoG lines"),
        "Proposed": (compact(len(props)), "same amount on a nearby date, or several entries netting to one"),
        "Unreconciled": (compact(unrec.height), f"GHS {unrec['AMOUNT'].sum():,.2f} gross"),
        "Statement control": ("OK" if control.height and not ctrl_bad.height else
                              ("n/a" if not control.height else f"{ctrl_bad.height} issue(s)"),
                              "totals, balances and numbering on the BoG statement"),
    }
    period = (f"{bog['DATE'].min()} → {bog['DATE'].max()} · Direction used: {mode_note} "
              f"({max(n_mirror, n_same):,} amount pairs vs {min(n_mirror, n_same):,} the other way) · "
              f"net movement BoG GHS {bog_net:,.2f} vs T24 GHS {t24_net:,.2f} (difference "
              f"{t24_net - bog_net:,.2f})")
    notes = [f"Direction: {mode_note}.", f"{len(cancelled):,} debit/credit pairs of the same amount cancel each other "
             "within one side (reversals); they are listed on their own tab, not as unreconciled."]
    tx = pl.concat([
        bog.select(pl.lit("BoG").alias("SIDE"), "DATE", "DIRECTION", "AMOUNT", pl.col("REFERENCE"),
                   pl.col("NARRATIVE").alias("DETAIL"), pl.col("TYPE").alias("BOG_TYPE"),
                   pl.col("BOG_ID").is_in(list(used_b)).alias("MATCHED"), pl.col("FILE").alias("SOURCE")),
        t24.select(pl.lit("T24").alias("SIDE"), "DATE", "DIRECTION", "AMOUNT", pl.col("T24_REF").alias("REFERENCE"),
                   pl.col("DESCRIPTION").alias("DETAIL"), pl.lit(None, pl.String).alias("BOG_TYPE"),
                   pl.col("T24_ID").is_in(list(used_t)).alias("MATCHED"), "SOURCE")],
        how="vertical_relaxed").with_columns(
        AMOUNT_KEY=pl.col("AMOUNT").map_elements(lambda x: f"{x:.2f}", return_dtype=pl.String)).sort("DATE", "AMOUNT")
    return ReviewResult(
        transactions=tx, flagged_accounts=unrec, checks=checks, notes=notes, overview=overview, period=period,
        warnings=[f"BoG statement control: {r['CHECK']} — {r['RESULT']} (difference {r['DIFFERENCE']})"
                  for r in ctrl_bad.to_dicts()] if ctrl_bad.height else [],
        extra_tabs=[
            ("Proposed matches", "Not matched automatically: the same amount on a nearby date, or several entries "
             "on one side netting (debits minus credits) to one entry on the other. BOG_NET and T24_NET are in "
             "each side's own terms. Confirm and record a decision.", proposals),
            ("Matched", "Matched one-to-one: a shared reference and the same amount, or the same amount on the "
             "same date, in the right direction.", matched),
            ("Cancelled within one side", "A debit and a credit of the same amount on the same side (a reversal): "
             "they cancel each other and need no partner on the other side.", cancelled_df),
            ("Statement control", "The BoG statement checked against itself: totals, balance roll-forward and "
             "the debit/credit numbering in columns M and R.", control),
            ("Daily movement", "Debits and credits per day on both sides, and what is still open.", daily),
        ])


SPEC = ReviewSpec(
    id="bog_recon", title="BoG Recon", icon="🏦", category="Payments & interbank",
    summary="Our account at the Bank of Ghana: every BoG statement debit and credit cancelled against T24, "
            "with netting proposals, statement control totals and ageing.",
    status="live", version=1, badge_label="Reconciliation",
    inputs=[{"key": "t24", "label": "T24 entries for the BoG account ('|' separated)", "loader": load_t24},
            {"key": "bog", "label": "BoG statement (Excel 'Statement Report')", "loader": load_bog}],
    source_description="T24 entries and the BoG statement",
    file_types=["txt", "csv", "dat", "xlsx", "xls"],
    loader=load_t24, analyse=analyse, thresholds=T,
    entity_col="AMOUNT_KEY", entity_label="amount (e.g. 112903.67)", time_col="DATE", amount_col="AMOUNT",
    search_cols=["REFERENCE", "DETAIL", "AMOUNT_KEY", "BOG_TYPE"],
    search_label="Search reference, narrative or description, amount",
    flagged_title="Unreconciled",
    flagged_caption="Items left after matching, proposals and same-side cancellations. Largest first.",
    drill_label="Amount drill-down",
    checks_doc=[
        "**Direction:** a BoG credit cancels a T24 debit and a BoG debit a T24 credit (mirror), or the same "
        "direction on both sides; the engine uses whichever pairs more amounts and shows which under the headline.",
        "**Match:** first a reference shared by both sides (e.g. 0007509263310566 found in T24) with the same amount; "
        "then the same amount on the same date. Amounts are exact, to the cent.",
        "**Proposals:** the same amount up to 3 days apart; T24 entries with the same description on one day "
        "netting to one BoG line (e.g. several 'Drawdown Instructions'); any 2-4 entries netting to one on the "
        "other side.",
        "**Same-side cancellations:** a debit and a credit of the same amount on one side are paired off as reversals.",
        "**Statement control:** sum of column O = Total Debit, sum of column S = Total Credit, the number of "
        "debits and credits, opening - debits + credits = closing, and no gaps in the numbering in M and R.",
    ],
)
