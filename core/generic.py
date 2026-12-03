"""
General N-way reconciliation: any number of datasets, any file type, user-built keys.

Pure functions (no Streamlit) so they can be tested and reused:
  read_file / list_sheets     read CSV/TXT (any delimiter), Excel (any sheet), Parquet, JSON
  key_expr                    build a normalised (optionally composite) key
  suggest_keys                find the columns whose values overlap most across datasets
  run_recon                   N-way match on the key, compare chosen columns, classify
  propose_near_keys           pair keys that are one character apart (likely typos)
"""
from __future__ import annotations

import io
import re

import polars as pl

from core.io import decode
from core.proposals import _osa_distance, describe_ref_difference

TEXT_EXT = (".csv", ".txt", ".tsv", ".dat", ".psv", ".prn", ".log")
EXCEL_EXT = (".xlsx", ".xlsm", ".xls", ".xlsb", ".ods")
OTHER_EXT = (".parquet", ".json", ".jsonl", ".ndjson")
ALL_TYPES = [e.lstrip(".") for e in TEXT_EXT + EXCEL_EXT + OTHER_EXT]

DELIMITERS = {
    "Auto-detect": None, "Comma ,": ",", "Pipe |": "|", "Semicolon ;": ";", "Tab": "\t",
    "Asterisk *": "*", "Tilde ~": "~", "Caret ^": "^", "Colon :": ":", "Hash #": "#",
    "Custom…": "custom",
}
DATE_FORMATS = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
                "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%d-%b-%Y",
                "%d %b %Y", "%Y%m%d", "%y%m%d%H%M", "%m/%d/%Y"]


# ====================================================================== reading
def sniff_delimiter(text: str, candidates=(",", "|", ";", "\t", "*", "~", "^", ":", "#")) -> str:
    """Pick the delimiter that appears the same (non-zero) number of times on most lines."""
    # ignore delimiters inside "quoted fields" (e.g. "1,250.00"), and prefer a
    # delimiter that also splits the first (header) line
    lines = [re.sub(r'"[^"]*"', "", ln) for ln in text.splitlines()[:40] if ln.strip()]
    best, best_score = ",", -1.0
    for d in candidates:
        counts = [ln.count(d) for ln in lines]
        if not counts or max(counts) == 0 or counts[0] == 0:
            continue
        mode = max(set(counts), key=counts.count)
        if mode == 0:
            continue
        score = counts.count(mode) / len(counts) * 1000 + mode
        if score > best_score:
            best, best_score = d, score
    return best


def list_sheets(raw: bytes) -> list:
    import fastexcel
    return fastexcel.read_excel(raw).sheet_names


def _clean_names(df: pl.DataFrame) -> pl.DataFrame:
    names, seen = [], {}
    for c in df.columns:
        n = str(c).strip().strip('"').strip() or "column"
        seen[n] = seen.get(n, 0) + 1
        names.append(n if seen[n] == 1 else f"{n}_{seen[n]}")
    return df.rename(dict(zip(df.columns, names)))


def read_file(raw: bytes, name: str, opts: dict) -> list:
    """Return [(label, DataFrame)], one per sheet for Excel. Every column is text.

    opts: delimiter (None = auto, or any string, multi-character allowed), encoding
    ("auto" or a codec), header (bool), skip_rows (int, rows above the header),
    quotes (bool, honour "double quotes"), sheets (list of sheet names; empty = first)."""
    low = name.lower()
    header, skip = opts.get("header", True), int(opts.get("skip_rows", 0) or 0)

    if low.endswith(EXCEL_EXT):
        sheets = opts.get("sheets") or list_sheets(raw)[:1]
        out = []
        for sh in sheets:
            ro = {"header_row": skip} if header else {"skip_rows": skip}
            df = pl.read_excel(io.BytesIO(raw), sheet_name=sh, has_header=header,
                               read_options=ro, infer_schema_length=0)
            out.append((f"{name} [{sh}]", _clean_names(df.cast(pl.String))))
        return out

    if low.endswith(".parquet"):
        return [(name, _clean_names(pl.read_parquet(io.BytesIO(raw)).cast(pl.String)))]
    if low.endswith((".json", ".jsonl", ".ndjson")):
        try:
            df = pl.read_json(io.BytesIO(raw))
        except Exception:
            df = pl.read_ndjson(io.BytesIO(raw))
        return [(name, _clean_names(df.select(pl.all().cast(pl.String))))]

    enc = opts.get("encoding", "auto")
    text = decode(raw) if enc == "auto" else raw.decode(enc, errors="replace")
    lines = text.splitlines()
    text = "\n".join(lines[skip:])
    sep = opts.get("delimiter") or sniff_delimiter(text)
    if len(sep) > 1:                                   # multi-character delimiter, e.g. "||"
        text = text.replace(sep, "\x1f")
        sep = "\x1f"
    df = pl.read_csv(io.StringIO(text), separator=sep, has_header=header, infer_schema=False,
                     quote_char='"' if opts.get("quotes", True) else None,
                     truncate_ragged_lines=True)
    if not header:
        df = df.rename({c: f"col_{i + 1}" for i, c in enumerate(df.columns)})
    shown = {"\t": "tab", "\x1f": opts.get("delimiter")}.get(sep, sep)
    return [(f"{name} (delimiter {shown!r})", _clean_names(df))]


def stack(frames: list) -> pl.DataFrame:
    """Stack the files of one dataset; columns are matched by name."""
    parts = [df.with_columns(SOURCE=pl.lit(label)) for label, df in frames]
    return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame()


# ====================================================================== keys and values
def _norm(e: pl.Expr, o: dict) -> pl.Expr:
    e = e.cast(pl.String)
    if o.get("excel_float", True):
        e = e.str.replace(r"^(\d+)\.0+$", "${1}")        # 12345.0 -> 12345
    if o.get("regex"):
        rx = o["regex"]
        groups = re.compile(rx).groups
        e = e.str.extract(rx if groups else f"({rx})", 1)
    if o.get("trim", True):
        e = e.str.strip_chars()
    if o.get("ignore_case", True):
        e = e.str.to_uppercase()
    if o.get("remove_spaces"):
        e = e.str.replace_all(r"\s+", "")
    if o.get("alnum_only"):
        e = e.str.replace_all(r"[^0-9A-Za-z]", "")
    if o.get("digits_only"):
        e = e.str.replace_all(r"\D", "")
    if o.get("strip_zeros"):
        e = e.str.strip_chars_start("0")
    return pl.when(e.str.len_chars() == 0).then(None).otherwise(e)


def key_expr(cols: list, o: dict) -> pl.Expr:
    """Normalised key from one or more columns, joined with '|'. Null if any part is blank."""
    parts = [_norm(pl.col(c), o) for c in cols]
    return parts[0] if len(parts) == 1 else pl.concat_str(parts, separator="|", ignore_nulls=False)


def number_expr(col: str) -> pl.Expr:
    """'GHS 1,234.50' -> 1234.5 ; '(1,234.50)' and '1,234.50-' -> -1234.5"""
    s = pl.col(col).cast(pl.String).str.strip_chars()
    neg = s.str.contains(r"^\(.*\)$") | s.str.ends_with("-") | s.str.starts_with("-")
    val = s.str.replace_all(r"[^0-9.]", "").cast(pl.Float64, strict=False)
    return pl.when(neg).then(-val).otherwise(val)


def date_expr(col: str) -> pl.Expr:
    s = pl.col(col).cast(pl.String).str.strip_chars().str.replace(r"\.\d+$", "")
    return pl.coalesce([s.str.strptime(pl.Date, f, strict=False) if "%H" not in f
                        else s.str.strptime(pl.Datetime, f, strict=False).dt.date()
                        for f in DATE_FORMATS])


def suggest_keys(datasets: list, o: dict, sample: int = 50_000) -> pl.DataFrame:
    """For every column of dataset 1, find the column in each other dataset whose
    (normalised) values overlap most. Returns the best candidates, best first."""
    def values(df, c):
        v = df.select(_norm(pl.col(c), o).alias("v")).drop_nulls().unique().head(sample)["v"]
        return set(v.to_list())

    first = datasets[0]
    rows = []
    cache = {}
    for c0 in first["df"].columns:
        if c0 == "SOURCE":
            continue
        v0 = values(first["df"], c0)
        if len(v0) < 2:
            continue
        uniq0 = len(v0) / max(first["df"].height, 1)
        picks, total = [c0], 0
        for d in datasets[1:]:
            best, best_n = None, 0
            for c in d["df"].columns:
                if c == "SOURCE":
                    continue
                k = (d["name"], c)
                if k not in cache:
                    cache[k] = values(d["df"], c)
                n = len(v0 & cache[k])
                if n > best_n:
                    best, best_n = c, n
            picks.append(best)
            total += best_n
        if total and all(picks):
            rows.append({"COLUMNS": picks, "OVERLAPPING_VALUES": total,
                         "UNIQUENESS_IN_" + first["name"]: round(min(uniq0, 1.0), 3)})
    if not rows:
        return pl.DataFrame()
    out = pl.DataFrame(rows)
    return out.sort(["OVERLAPPING_VALUES", out.columns[-1]], descending=True).head(5)


# ====================================================================== reconciliation
def _prep(d: dict, i: int, key_cols: list, o: dict, compares: list, mode: str):
    name, df = d["name"], d["df"].with_row_index("_ROWNO", offset=1)
    df = df.with_columns(_KEY=key_expr(key_cols, o))
    cmp_cols = []
    for j, rule in enumerate(compares):
        col = rule["cols"][i]
        if not col:
            continue
        if rule["type"] == "number":
            e = number_expr(col)
            if rule.get("absolute"):
                e = e.abs()
        elif rule["type"] == "date":
            e = date_expr(col)
        else:
            e = _norm(pl.col(col), {"trim": True, "ignore_case": rule.get("ignore_case", True)})
        df = df.with_columns(e.alias(f"_C{j}"))
        cmp_cols.append(f"_C{j}")

    dup_keys = df.filter(pl.col("_KEY").is_not_null() & pl.col("_KEY").is_duplicated())["_KEY"].n_unique()
    no_key = df.filter(pl.col("_KEY").is_null())
    keyed = df.filter(pl.col("_KEY").is_not_null())

    if mode == "sum":
        aggs = [pl.len().alias("_ROWS")]
        for j, rule in enumerate(compares):
            if f"_C{j}" in keyed.columns:
                aggs.append(pl.col(f"_C{j}").sum().round(6) if rule["type"] == "number"
                            else pl.col(f"_C{j}").first())
        others = [c for c in keyed.columns if c not in ("_KEY",) and not c.startswith("_C")
                  and c not in ("_ROWS",)]
        aggs += [pl.col(c).first() for c in others]
        keyed = keyed.group_by("_KEY", maintain_order=True).agg(aggs)
        join_on = ["_KEY"]
    else:
        keyed = keyed.with_columns(_OCC=pl.int_range(pl.len()).over("_KEY"), _ROWS=pl.lit(1, pl.UInt32))
        join_on = ["_KEY", "_OCC"]

    keep = [c for c in keyed.columns if c not in join_on]
    keyed = keyed.rename({c: f"{name}.{c}" for c in keep}).with_columns(pl.lit(True).alias(f"_IN_{i}"))
    stats = {"DATASET": name, "ROWS": d["df"].height, "ROWS_WITH_KEY": d["df"].height - no_key.height,
             "UNIQUE_KEYS": keyed["_KEY"].n_unique(), "DUPLICATE_KEYS": dup_keys,
             "ROWS_WITHOUT_KEY": no_key.height}
    no_key = no_key.rename({c: f"{name}.{c}" for c in no_key.columns if c != "_KEY"})
    return keyed, join_on, no_key, stats


def run_recon(datasets: list, keys: list, key_opts: dict, compares: list,
              mode: str = "pair", flow: bool = False) -> dict:
    """datasets: [{"name", "df"}]; keys: [list of key columns per dataset];
    compares: [{"label", "type": number|text|date, "cols": [col or None per dataset],
                "tolerance", "absolute", "ignore_case"}]; mode: "pair" | "sum"."""
    names = [d["name"] for d in datasets]
    prepped = [_prep(d, i, keys[i], key_opts, compares, mode) for i, d in enumerate(datasets)]
    join_on = prepped[0][1]
    r = prepped[0][0]
    for keyed, _, _, _ in prepped[1:]:
        r = r.join(keyed, on=join_on, how="full", coalesce=True)

    present = [pl.col(f"_IN_{i}").fill_null(False) for i in range(len(names))]
    r = r.with_columns([p.alias(f"_IN_{i}") for i, p in enumerate(present)])
    n_present = pl.sum_horizontal([pl.col(f"_IN_{i}").cast(pl.Int32) for i in range(len(names))])

    # ---- compare rules, across the datasets where the key is present
    mismatch_flags, details = [], []
    for j, rule in enumerate(compares):
        cols = [(i, f"{names[i]}._C{j}") for i in range(len(names)) if rule["cols"][i]]
        cols = [(i, c) for i, c in cols if c in r.columns]
        if len(cols) < 2:
            continue
        vals = [pl.when(pl.col(f"_IN_{i}")).then(pl.col(c)) for i, c in cols]
        present_here = pl.sum_horizontal([pl.col(f"_IN_{i}").cast(pl.Int32) for i, _ in cols])
        blanks = pl.sum_horizontal([(pl.col(f"_IN_{i}") & pl.col(c).is_null()).cast(pl.Int32)
                                    for i, c in cols])
        if rule["type"] == "number":
            hi, lo = pl.max_horizontal(vals), pl.min_horizontal(vals)
            differ = (hi - lo).abs() > float(rule.get("tolerance") or 0) + 1e-9
        else:
            as_text = [v.cast(pl.String) for v in vals]
            differ = pl.concat_list(as_text).list.drop_nulls().list.n_unique() > 1
        bad = (present_here >= 2) & (differ.fill_null(False) | (blanks > 0))
        flag = f"_MISMATCH_{j}"
        r = r.with_columns(bad.alias(flag))
        mismatch_flags.append((flag, rule["label"]))
        shown = [pl.concat_str([pl.lit(f"{names[i]}="),
                                pl.col(c).cast(pl.String).fill_null("blank")])
                 for i, c in cols]
        details.append(pl.when(pl.col(flag) & pl.all_horizontal([pl.col(f"_IN_{i}") for i, _ in cols]))
                         .then(pl.concat_str([pl.lit(f"{rule['label']}: "),
                                              pl.concat_str(shown, separator=", ")]))
                         .when(pl.col(flag))
                         .then(pl.concat_str([pl.lit(f"{rule['label']}: "),
                                              pl.concat_str([pl.when(pl.col(f"_IN_{i}")).then(s)
                                                             for (i, _), s in zip(cols, shown)],
                                                            separator=", ", ignore_nulls=True)])))

    any_mismatch = (pl.any_horizontal([pl.col(f) for f, _ in mismatch_flags])
                    if mismatch_flags else pl.lit(False))
    tick = [pl.when(pl.col(f"_IN_{i}")).then(pl.lit(f"{n} ✓")).otherwise(pl.lit(f"{n} ✗"))
            for i, n in enumerate(names)]
    r = r.with_columns(
        RECON_STATUS=pl.when(n_present < len(names)).then(pl.lit("MISSING"))
                       .when(any_mismatch).then(pl.lit("VALUE_MISMATCH"))
                       .otherwise(pl.lit("MATCHED")),
        PATTERN=pl.concat_str(tick, separator="  "),
        FOUND_IN=pl.concat_str([pl.when(pl.col(f"_IN_{i}")).then(pl.lit(n)) for i, n in enumerate(names)],
                               separator=", ", ignore_nulls=True),
        MISSING_FROM=pl.concat_str([pl.when(~pl.col(f"_IN_{i}")).then(pl.lit(n))
                                    for i, n in enumerate(names)], separator=", ", ignore_nulls=True),
        MISMATCH_IN=pl.concat_str([pl.when(pl.col(f)).then(pl.lit(lbl)) for f, lbl in mismatch_flags],
                                  separator=", ", ignore_nulls=True) if mismatch_flags else pl.lit(None, pl.String),
        MISMATCH_DETAIL=pl.concat_str(details, separator=" | ", ignore_nulls=True) if details
                        else pl.lit(None, pl.String),
        DUPLICATE_KEY=(pl.len().over("_KEY") > 1) if mode == "pair" else
                      pl.any_horizontal([pl.col(f"{n}._ROWS").fill_null(0) > 1 for n in names]),
    )

    # ---- flow tracing: datasets are stages, in order (stage 1 -> stage 2 -> ... -> final)
    if flow:
        r = add_flow_columns(r, names)

    # ---- tidy column order: status, key, compared values, then each dataset's columns
    lead = (["RECON_STATUS"] + (["FLOW_STATUS", "STUCK_AT", "STAGES_REACHED"] if flow else [])
            + ["_KEY", "PATTERN", "FOUND_IN", "MISSING_FROM", "MISMATCH_IN",
               "MISMATCH_DETAIL", "DUPLICATE_KEY"])
    cmp_view = []
    for j, rule in enumerate(compares):
        for i, n in enumerate(names):
            c = f"{n}._C{j}"
            if c in r.columns:
                r = r.with_columns(pl.col(c).alias(f"{n} {rule['label']}"))
                cmp_view.append(f"{n} {rule['label']}")
    rest = [c for n in names for c in r.columns
            if c.startswith(f"{n}.") and not c.split(".", 1)[1].startswith("_C")]
    order = {"MISSING": 0, "VALUE_MISMATCH": 1, "MATCHED": 2}
    result = (r.with_columns(_O=pl.col("RECON_STATUS").replace_strict(order, default=9))
               .sort(["_O", "_KEY"])
               .select(lead + cmp_view + rest + [f"_IN_{i}" for i in range(len(names))])
               .rename({"_KEY": "KEY"}))

    no_key = pl.concat([nk.with_columns(DATASET=pl.lit(n)).drop("_KEY")
                        for (_, _, nk, _), n in zip(prepped, names) if nk.height],
                       how="diagonal_relaxed") if any(p[2].height for p in prepped) else pl.DataFrame()

    # ---- summaries
    status = (result.group_by("RECON_STATUS").agg(ROWS=pl.len())
                    .with_columns(SHARE=(pl.col("ROWS") / pl.col("ROWS").sum()).round(4))
                    .sort("RECON_STATUS"))
    stats = pl.DataFrame([p[3] for p in prepped])
    in_all = result.filter(pl.col("RECON_STATUS") != "MISSING")
    stats = stats.with_columns(
        FOUND_IN_ALL_OTHERS=pl.Series([in_all.height] * len(names)),
        MISSING_FROM_SOME_OTHER=pl.Series([result.filter(pl.col(f"_IN_{i}") &
                                                         (pl.col("RECON_STATUS") == "MISSING")).height
                                           for i in range(len(names))]),
    )
    patterns = (result.group_by("PATTERN").agg(KEYS=pl.len())
                      .with_columns(SHARE=(pl.col("KEYS") / pl.col("KEYS").sum()).round(4))
                      .sort("KEYS", descending=True))
    keysets = [set(result.filter(pl.col(f"_IN_{i}"))["KEY"].to_list()) for i in range(len(names))]
    pairwise = pl.DataFrame({"DATASET": names, **{
        n: [f"{len(keysets[i] & keysets[j]):,} ({len(keysets[i] & keysets[j]) / max(len(keysets[i]), 1):.0%})"
            for i in range(len(names))] for j, n in enumerate(names)}})

    result = result.drop([f"_IN_{i}" for i in range(len(names))])
    tidy = {}
    for c in result.columns:
        if c.endswith("._ROWNO"):
            tidy[c] = c.replace("._ROWNO", ".ROW_NO")
        elif c.endswith("._ROWS"):
            tidy[c] = c.replace("._ROWS", ".ROWS_COMBINED")
    result = result.rename(tidy)
    if mode == "pair":
        result = result.drop([c for c in result.columns if c.endswith(".ROWS_COMBINED")])
    flow_tables = flow_summary(result, names, compares) if flow else {}
    return {
        **flow_tables,
        "result": result,
        "matched": result.filter(pl.col("RECON_STATUS") == "MATCHED"),
        "mismatch": result.filter(pl.col("RECON_STATUS") == "VALUE_MISMATCH"),
        "missing": result.filter(pl.col("RECON_STATUS") == "MISSING"),
        "no_key": no_key,
        "status": status, "stats": stats, "patterns": patterns, "pairwise": pairwise,
        "_presence": r.select(["_KEY"] + [f"_IN_{i}" for i in range(len(names))]
                              + [c for c in r.columns if "._C" in c]).rename({"_KEY": "KEY"}),
    }


# ====================================================================== flow tracing
def add_flow_columns(r: pl.DataFrame, names: list) -> pl.DataFrame:
    """Treat the datasets as consecutive stages of one flow and say where each item stopped.

    FLOW_STATUS  COMPLETE                     present at every stage
                 STUCK AT <stage>              present up to <stage>, not at any later stage
                 SKIPPED <stages>              present at a later stage but missing at an earlier one
                 EXTRA POSTING AT <stage>      a second copy of a key that was already traced
                 NOT IN <first stage>          never entered the first stage (appears later only)
    STAGES_REACHED  number of stages reached in order from the first one."""
    n = len(names)
    inn = [pl.col(f"_IN_{i}") for i in range(n)]
    reached = pl.sum_horizontal([pl.all_horizontal(inn[:k + 1]).cast(pl.Int32) for k in range(n)])
    r = r.with_columns(STAGES_REACHED=reached)
    later_present = [pl.any_horizontal(inn[k + 1:]) if k + 1 < n else pl.lit(False) for k in range(n)]
    gaps = pl.concat_str(
        [pl.when(~inn[k] & later_present[k]).then(pl.lit(names[k])) for k in range(n)],
        separator=", ", ignore_nulls=True)
    stuck_at = pl.lit(None, pl.String)
    for k in range(n - 1, -1, -1):
        stuck_at = pl.when(pl.col("STAGES_REACHED") == k + 1).then(pl.lit(names[k])).otherwise(stuck_at)
    first_seen = pl.lit(None, pl.String)
    for k in range(n - 1, -1, -1):
        first_seen = pl.when(inn[k]).then(pl.lit(names[k])).otherwise(first_seen)
    return r.with_columns(
        FLOW_STATUS=pl.when(pl.col("STAGES_REACHED") == n).then(pl.lit("COMPLETE"))
                      .when(~inn[0] & pl.col("_IN_0").any().over("_KEY"))
                      .then(pl.concat_str([pl.lit("EXTRA POSTING AT "), first_seen,
                                           pl.lit(" (same key already traced)")]))
                      .when(~inn[0]).then(pl.concat_str([pl.lit(f"NOT IN {names[0]} (first seen at "),
                                                         first_seen, pl.lit(")")]))
                      .when(gaps.str.len_chars() > 0).then(pl.concat_str([pl.lit("SKIPPED "), gaps]))
                      .otherwise(pl.concat_str([pl.lit("STUCK AT "), stuck_at])),
        STUCK_AT=pl.when((pl.col("STAGES_REACHED") < n) & inn[0] & (gaps.str.len_chars() == 0))
                   .then(stuck_at),
    )


def flow_summary(result: pl.DataFrame, names: list, compares: list) -> dict:
    """Funnel per stage: how many items reached it, how many stopped there, and their value."""
    num = next((r["label"] for r in compares if r["type"] == "number"), None)
    value = (pl.coalesce([pl.col(f"{n} {num}") for n in names if f"{n} {num}" in result.columns])
             if num else pl.lit(None, pl.Float64))
    res = result.with_columns(_VAL=value)
    started = res.filter(pl.col("STAGES_REACHED") >= 1).height
    rows = []
    for k, n in enumerate(names):
        here = res.filter(pl.col("STUCK_AT") == n)
        rows.append({
            "STAGE": k + 1, "DATASET": n,
            "REACHED_IN_ORDER": res.filter(pl.col("STAGES_REACHED") >= k + 1).height,
            "SHARE_OF_STAGE_1": round(res.filter(pl.col("STAGES_REACHED") >= k + 1).height / max(started, 1), 4),
            "STOPPED_HERE": here.height if k < len(names) - 1 else None,
            f"VALUE_STOPPED_HERE{' (' + num + ')' if num else ''}":
                round(here["_VAL"].sum() or 0, 2) if k < len(names) - 1 else None,
        })
    funnel = pl.DataFrame(rows, infer_schema_length=None)
    paths = (result.group_by("FLOW_STATUS").agg(ITEMS=pl.len())
                   .with_columns(SHARE=(pl.col("ITEMS") / pl.col("ITEMS").sum()).round(4))
                   .sort("ITEMS", descending=True))
    stuck = result.filter(pl.col("FLOW_STATUS") != "COMPLETE").sort("STAGES_REACHED", "KEY")
    return {"flow_funnel": funnel, "flow_paths": paths, "flow_open": stuck}


# ====================================================================== near-key proposals
def _variants(k: str) -> list:
    if k is None or len(k) > 40:
        return []
    return [k] + [k[:i] + k[i + 1:] for i in range(len(k))]


def propose_near_keys(out: dict, names: list, compares: list) -> pl.DataFrame:
    """For each pair of datasets, pair keys found in one but not the other that are one
    edit apart (a character changed, added, dropped, or two swapped). When a number is
    compared, the values must also agree, which raises confidence."""
    pres = out["_presence"]
    num_rule = next((j for j, r in enumerate(compares) if r["type"] == "number"), None)
    rows = []
    for a in range(len(names)):
        for b in range(a + 1, len(names)):
            left = pres.filter(pl.col(f"_IN_{a}") & ~pl.col(f"_IN_{b}"))
            right = pres.filter(pl.col(f"_IN_{b}") & ~pl.col(f"_IN_{a}"))
            if not left.height or not right.height:
                continue
            va = f"{names[a]}._C{num_rule}" if num_rule is not None else None
            vb = f"{names[b]}._C{num_rule}" if num_rule is not None else None
            L = left.select(KA=pl.col("KEY"), VA=pl.col(va) if va in left.columns else pl.lit(None, pl.Float64))
            R = right.select(KB=pl.col("KEY"), VB=pl.col(vb) if vb in right.columns else pl.lit(None, pl.Float64))
            L = L.with_columns(_V=pl.col("KA").map_elements(_variants, return_dtype=pl.List(pl.String))).explode("_V")
            R = R.with_columns(_V=pl.col("KB").map_elements(_variants, return_dtype=pl.List(pl.String))).explode("_V")
            cand = L.join(R, on="_V").unique(["KA", "KB"]).filter(pl.col("KA") != pl.col("KB"))
            if not cand.height:
                continue
            cand = cand.filter(pl.struct("KA", "KB").map_elements(
                lambda s: _osa_distance(s["KA"], s["KB"]) <= 1, return_dtype=pl.Boolean))
            for ka, kb, x, y in cand.select("KA", "KB", "VA", "VB").rows():
                same_val = x is not None and y is not None and abs(float(x) - float(y)) <= \
                    float(compares[num_rule].get("tolerance") or 0) + 1e-9 if num_rule is not None else None
                if num_rule is not None and x is not None and y is not None and not same_val:
                    continue                      # key looks like a typo but the amounts differ
                rows.append({
                    "CONFIDENCE": "HIGH" if same_val else "MEDIUM",
                    "DATASET_A": names[a], "KEY_A": ka, "DATASET_B": names[b], "KEY_B": kb,
                    "DIFFERENCE": describe_ref_difference(ka, kb)[1],
                    "VALUE_CHECK": ("same " + compares[num_rule]["label"].lower()) if same_val
                                   else "no value compared",
                    "VALUE_A": None if x is None else float(x),
                    "VALUE_B": None if y is None else float(y),
                })
    if not rows:
        return pl.DataFrame()
    # one proposal per key on each side, best confidence first
    rows.sort(key=lambda r: r["CONFIDENCE"] != "HIGH")
    used, keep = set(), []
    for r in rows:
        ka, kb = (r["DATASET_A"], r["KEY_A"]), (r["DATASET_B"], r["KEY_B"])
        if ka in used or kb in used:
            continue
        used |= {ka, kb}
        keep.append(r)
    return pl.DataFrame(keep, infer_schema_length=None).with_columns(
        OFFICER_DECISION=pl.lit(""), OFFICER_COMMENT=pl.lit(""))
