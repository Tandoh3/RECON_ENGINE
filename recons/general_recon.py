"""
General reconciliation — LIVE (flexible tool).

Reconcile any number of datasets (2 to 10). Each dataset can be one or more
CSV/TXT files with any delimiter, Excel workbooks (any sheet, .xlsx/.xls/.xlsb/.ods),
Parquet or JSON. You build the match key from one or more columns, choose
how keys are cleaned, optionally pick columns whose values must agree, and the
tool shows what matched, what disagrees, what is missing where, and keys that
look like typos of each other. Setups can be saved and loaded as JSON.
"""
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import polars as pl
import streamlit as st

from core.engine import excel_report
from core.generic import (ALL_TYPES, DELIMITERS, EXCEL_EXT, list_sheets, propose_near_keys,
                          read_file, run_recon, stack, suggest_keys)


@dataclass
class ToolSpec:
    id: str
    title: str
    icon: str
    category: str
    summary: str
    status: str
    render: Callable
    kind: str = "tool"


P = "gr"                    # session-state prefix
NONE = "— not in this dataset —"
LETTERS = ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"]


# ------------------------------------------------------------------ cached helpers
@st.cache_data(show_spinner=False)
def _sheets(sig, _raw):
    return list_sheets(_raw)


@st.cache_data(show_spinner="Reading files...")
def _read(sig, opts_json, _files):
    opts = json.loads(opts_json)
    frames, log = [], []
    for name, raw in _files:
        try:
            got = read_file(raw, name, {**opts, "sheets": opts.get("sheets", {}).get(name, [])})
            frames += got
            log += [f"✅ {lbl}: {df.height:,} rows, {df.width} columns" for lbl, df in got]
        except Exception as e:
            log.append(f"❌ {name}: {e}")
    return stack(frames), log


@st.cache_data(show_spinner="Reconciling...")
def _run(sig, cfg_json, _datasets):
    cfg = json.loads(cfg_json)
    out = run_recon(_datasets, cfg["keys"], cfg["key_opts"], cfg["compares"], cfg["mode"],
                    flow=cfg.get("flow", False))
    out["proposals"] = (propose_near_keys(out, [d["name"] for d in _datasets], cfg["compares"])
                        if cfg["propose"] else pl.DataFrame())
    return out


def _sig(files):
    h = hashlib.md5()
    for name, raw in files:
        h.update(name.encode()); h.update(hashlib.md5(raw).digest())
    return h.hexdigest()


def _safe_name(s, i):
    s = "".join(ch if ch.isalnum() else "_" for ch in (s or "").strip().upper()).strip("_")
    return s or LETTERS[i]


# ------------------------------------------------------------------ page
def render(spec, home_page, badge):
    left, right = st.columns([5, 1])
    left.title(f"{spec.icon} {spec.title}")
    left.markdown(f"{badge} &nbsp; :violet-badge[Any files] &nbsp; {spec.category}")
    if home_page is not None:
        right.page_link(home_page, label="← All recons")
    st.caption(spec.summary)

    # ---- load a saved setup (widgets are re-created with its values)
    v = st.session_state.get(f"{P}_v", 0)
    cfg = st.session_state.get(f"{P}_cfg", {})
    with st.expander("💾 Load a saved setup"):
        up = st.file_uploader("Setup file (.json) saved from this page", type=["json"], key=f"{P}_cfgfile")
        if up is not None and st.session_state.get(f"{P}_cfgsig") != up.file_id:
            try:
                st.session_state[f"{P}_cfg"] = json.loads(up.getvalue())
                st.session_state[f"{P}_cfgsig"] = up.file_id
                st.session_state[f"{P}_v"] = v + 1
                st.rerun()
            except Exception as e:
                st.error(f"Not a valid setup file: {e}")
        if cfg:
            st.success(f"Setup loaded: {cfg.get('title', 'unnamed')}. Upload the files for each dataset.")

    def k(name):                        # widget key, reset when a setup is loaded
        return f"{P}_{name}_{v}"

    # ================================================================ 1. datasets
    st.subheader("1 · Datasets")
    n = int(st.number_input("How many datasets?", 2, 10, int(cfg.get("n", 2)), key=k("n")))
    saved_ds = cfg.get("datasets", [])
    datasets, raw_sets, ok = [], [], True
    tabs = st.tabs([f"Dataset {i + 1}" for i in range(n)])
    for i, tab in enumerate(tabs):
        dc = saved_ds[i] if i < len(saved_ds) else {}
        with tab:
            c1, c2 = st.columns([1, 3])
            name = _safe_name(c1.text_input("Short name", dc.get("name", f"DS{i + 1}"),
                                            key=k(f"name{i}"), help="Used as a column prefix, e.g. GL, BANK"), i)
            files = c2.file_uploader("Files (stacked together if several)", type=ALL_TYPES,
                                     accept_multiple_files=True, key=k(f"files{i}"))
            o1, o2, o3, o4 = st.columns(4)
            dl_names = list(DELIMITERS)
            dl = o1.selectbox("Delimiter (text files)", dl_names,
                              index=dl_names.index(dc.get("delimiter_label", "Auto-detect")), key=k(f"dl{i}"))
            custom = o1.text_input("Custom delimiter", dc.get("custom_delimiter", ""), key=k(f"cd{i}"),
                                   help="Any character(s), e.g. ¦ or ||") if dl == "Custom…" else ""
            encs = ["auto", "utf-8", "cp1252", "latin-1", "utf-16"]
            enc = o2.selectbox("Encoding", encs, index=encs.index(dc.get("encoding", "auto")), key=k(f"enc{i}"))
            header = o3.checkbox("First row is the header", dc.get("header", True), key=k(f"hdr{i}"))
            quotes = o3.checkbox('Honour "quotes"', dc.get("quotes", True), key=k(f"q{i}"))
            skip = int(o4.number_input("Rows to skip above the header", 0, 1000,
                                       int(dc.get("skip_rows", 0)), key=k(f"skip{i}")))
            opts = {"delimiter": (custom or None) if dl == "Custom…" else DELIMITERS[dl],
                    "encoding": enc, "header": header, "quotes": quotes, "skip_rows": skip, "sheets": {}}
            meta = {"name": name, "delimiter_label": dl, "custom_delimiter": custom, "encoding": enc,
                    "header": header, "quotes": quotes, "skip_rows": skip}
            if not files:
                st.info("Upload this dataset's file(s).")
                ok = False
                datasets.append(None); raw_sets.append(meta)
                continue
            fl = tuple((f.name, f.getvalue()) for f in files)
            for fname, raw in fl:
                if fname.lower().endswith(EXCEL_EXT):
                    try:
                        sh = _sheets(_sig([(fname, raw)]), raw)
                    except Exception as e:
                        st.error(f"{fname}: {e}")
                        continue
                    saved = [s for s in dc.get("sheets", {}).get(fname, []) if s in sh] or sh[:1]
                    opts["sheets"][fname] = st.multiselect(f"Sheets to use from {fname}", sh, saved,
                                                           key=k(f"sh{i}_{fname}"))
            df, log = _read(_sig(fl), json.dumps(opts), fl)
            meta["sheets"] = opts["sheets"]
            with st.expander(f"Load log and preview: {df.height:,} rows, {df.width} columns"):
                for m in log:
                    st.write(m)
                st.dataframe(df.head(8), hide_index=True, width="stretch")
            if not df.height:
                ok = False
            datasets.append({"name": name, "df": df, "files": fl})
            raw_sets.append(meta)

    names = [m["name"] for m in raw_sets]
    if len(set(names)) < len(names):
        st.error("Each dataset needs a different short name.")
        ok = False
    if not ok:
        return

    # ================================================================ 2. keys
    st.subheader("2 · Match key")
    st.caption("Pick the column(s) that identify a record in each dataset. Several columns are joined "
               "into one key (e.g. reference + date). Order matters: pick them in the same order everywhere.")
    sv = st.session_state.get(f"{P}_suggest")
    if st.button("🔍 Suggest key columns", key=k("suggest"),
                 help="Looks for the columns whose values overlap most across the datasets"):
        sug = suggest_keys(datasets, {"trim": True, "ignore_case": True})
        st.session_state[f"{P}_suggest"] = sug.to_dicts() if sug.height else []
        sv = st.session_state[f"{P}_suggest"]
    if sv:
        st.dataframe(pl.DataFrame(sv).with_columns(pl.col("COLUMNS").list.join(" ↔ ")),
                     hide_index=True, width="stretch")
        if st.button("Use the top suggestion", key=k("apply_sug")):
            new = {**_collect_cfg(cfg, n, raw_sets, None, None, None, None), }
            new["keys"] = [[c] for c in sv[0]["COLUMNS"]]
            st.session_state[f"{P}_cfg"] = new
            st.session_state[f"{P}_v"] = v + 1
            st.session_state[f"{P}_suggest"] = None
            st.rerun()

    saved_keys = cfg.get("keys", [])
    keys = []
    kcols = st.columns(min(n, 3))
    for i, d in enumerate(datasets):
        cols = [c for c in d["df"].columns if c != "SOURCE"]
        default = [c for c in (saved_keys[i] if i < len(saved_keys) else []) if c in cols]
        keys.append(kcols[i % len(kcols)].multiselect(f"{d['name']} key column(s)", cols, default,
                                                      key=k(f"key{i}")))
    ko = cfg.get("key_opts", {})
    with st.expander("Key cleaning (applied to every dataset)", expanded=False):
        a1, a2, a3, a4 = st.columns(4)
        key_opts = {
            "trim": a1.checkbox("Trim spaces", ko.get("trim", True), key=k("trim")),
            "ignore_case": a1.checkbox("Ignore upper/lower case", ko.get("ignore_case", True), key=k("case")),
            "excel_float": a2.checkbox("Fix Excel numbers (12345.0 → 12345)", ko.get("excel_float", True), key=k("xf")),
            "strip_zeros": a2.checkbox("Drop leading zeros", ko.get("strip_zeros", False), key=k("zeros")),
            "remove_spaces": a3.checkbox("Remove all spaces", ko.get("remove_spaces", False), key=k("sp")),
            "alnum_only": a3.checkbox("Letters and digits only", ko.get("alnum_only", False), key=k("alnum")),
            "digits_only": a4.checkbox("Digits only", ko.get("digits_only", False), key=k("dig")),
            "regex": a4.text_input("Extract with a pattern (regex)", ko.get("regex", ""), key=k("rx"),
                                   help=r"e.g. FT\w{10} or (\d{8,15}) to pull a reference out of a narration"),
        }
    if not all(keys):
        st.info("Choose at least one key column for every dataset.")
        return
    if len({len(x) for x in keys}) > 1:
        st.warning("The datasets use a different number of key columns, so keys will rarely match.")

    # ================================================================ 3. compare
    st.subheader("3 · Columns that must agree (optional)")
    st.caption("Leave at 0 to match on the key alone. Otherwise, for each matched key, these values must agree.")
    saved_cmp = cfg.get("compares", [])
    ncmp = int(st.number_input("How many columns to compare?", 0, 8, len(saved_cmp), key=k("ncmp")))
    compares = []
    for j in range(ncmp):
        sc = saved_cmp[j] if j < len(saved_cmp) else {}
        with st.container(border=True):
            h1, h2, h3, h4 = st.columns([2, 1, 1, 1])
            label = h1.text_input("Label", sc.get("label", f"Value {j + 1}"), key=k(f"cl{j}"))
            types = ["number", "text", "date"]
            typ = h2.selectbox("Type", types, index=types.index(sc.get("type", "number")), key=k(f"ct{j}"))
            tol = h3.number_input("Tolerance (±)", 0.0, value=float(sc.get("tolerance", 0.0)), step=0.01,
                                  key=k(f"tol{j}"), disabled=typ != "number",
                                  help="0 means the values must be exactly equal")
            absval = h4.checkbox("Ignore sign", sc.get("absolute", False), key=k(f"abs{j}"),
                                 disabled=typ != "number", help="Treat -100 and 100 as equal")
            ccols = st.columns(min(n, 4))
            picks = []
            for i, d in enumerate(datasets):
                opts_ = [NONE] + [c for c in d["df"].columns if c != "SOURCE"]
                saved = (sc.get("cols") or [None] * n)
                saved = saved[i] if i < len(saved) and saved[i] in opts_ else NONE
                p = ccols[i % len(ccols)].selectbox(d["name"], opts_, index=opts_.index(saved),
                                                    key=k(f"cc{j}_{i}"))
                picks.append(None if p == NONE else p)
            compares.append({"label": label.strip() or f"Value {j + 1}", "type": typ,
                             "tolerance": tol, "absolute": absval, "ignore_case": True, "cols": picks})

    # ================================================================ 4. options
    st.subheader("4 · Options")
    m1, m2 = st.columns(2)
    modes = {"Pair duplicates one-to-one": "pair", "Add up rows with the same key first": "sum"}
    mode_label = m1.radio("When a key appears more than once in a dataset", list(modes),
                          index=list(modes.values()).index(cfg.get("mode", "pair")), key=k("mode"),
                          help="Adding up suits batch or summary matching (many rows to one)")
    flow = m1.checkbox("Trace a flow: the datasets are stages, in order (Dataset 1 → 2 → … → final)",
                       cfg.get("flow", False), key=k("flow"),
                       help="Shows where each item stopped, e.g. STUCK AT GL2, and items that skipped a stage")
    propose = m2.checkbox("Propose matches for keys that look mistyped", cfg.get("propose", True),
                          key=k("prop"), help="Pairs missing keys that are one character apart")
    title = m2.text_input("Name this setup (for saving)", cfg.get("title", ""), key=k("title"))

    setup = _collect_cfg(cfg, n, raw_sets, keys, key_opts, compares,
                         {"mode": modes[mode_label], "propose": propose, "title": title, "flow": flow})
    st.download_button("💾 Save this setup (.json)", json.dumps(setup, indent=2),
                       file_name=f"recon_setup_{(title or 'general').replace(' ', '_')}.json",
                       mime="application/json", key=k("save"))

    if not st.toggle("Run the reconciliation", key=k("run"),
                     help="Stays on: results refresh as you change the setup"):
        return

    # ================================================================ results
    run_cfg = {"keys": keys, "key_opts": key_opts, "compares": compares,
               "mode": modes[mode_label], "propose": propose, "flow": flow}
    dsets = [{"name": d["name"], "df": d["df"]} for d in datasets]
    sig = _sig([f for d in datasets for f in d["files"]]) + json.dumps([d["name"] for d in datasets])
    try:
        out = _run(sig, json.dumps(run_cfg), dsets)
    except Exception as e:
        st.error(f"Could not run the reconciliation: {e}")
        return
    _results(out, datasets, run_cfg, title)


def _collect_cfg(old, n, raw_sets, keys, key_opts, compares, extra):
    cfg = {**old, "n": n, "datasets": raw_sets}
    if keys is not None:
        cfg["keys"] = keys
    if key_opts is not None:
        cfg["key_opts"] = key_opts
    if compares is not None:
        cfg["compares"] = compares
    if extra:
        cfg.update(extra)
    cfg["saved_at"] = datetime.now().isoformat(timespec="minutes")
    return cfg


def _results(out, datasets, cfg, title):
    st.divider()
    st.subheader("Results")
    res, names = out["result"], [d["name"] for d in datasets]
    total = res.height
    matched, mism, miss = out["matched"].height, out["mismatch"].height, out["missing"].height
    props = out["proposals"].height
    c = st.columns(5)
    c[0].metric("Keys compared", f"{total:,}")
    c[1].metric("Matched in all", f"{matched:,}", help=f"{matched / max(total, 1):.1%} of keys")
    c[2].metric("Value mismatches", f"{mism:,}")
    c[3].metric("Missing somewhere", f"{miss:,}")
    c[4].metric("Proposed (typos)", f"{props:,}")

    if cfg.get("flow"):
        _flow_section(out, names)
    tabs = st.tabs(["Overview", f"Mismatches ({mism:,})", f"Missing ({miss:,})",
                    f"Proposed matches ({props:,})", f"Matched ({matched:,})",
                    f"No key ({out['no_key'].height:,})", "All results"])
    with tabs[0]:
        st.markdown("**By dataset**")
        st.dataframe(out["stats"], hide_index=True, width="stretch")
        a, b = st.columns(2)
        with a:
            st.markdown("**Where each key was found**")
            st.dataframe(out["patterns"], hide_index=True, width="stretch")
        with b:
            st.markdown("**Keys in common (row dataset vs column dataset)**")
            st.dataframe(out["pairwise"], hide_index=True, width="stretch")
        st.dataframe(out["status"], hide_index=True, width="stretch")
    with tabs[1]:
        st.caption("Key found in every dataset, but at least one compared column disagrees. "
                   "MISMATCH_DETAIL shows each dataset's value.")
        st.dataframe(out["mismatch"], hide_index=True, width="stretch")
    with tabs[2]:
        st.caption("Key missing from at least one dataset. PATTERN shows where it was found.")
        pick = st.multiselect("Missing from", names, key=f"{P}_missfilter")
        view = out["missing"]
        for nme in pick:
            view = view.filter(pl.col("MISSING_FROM").str.contains(rf"\b{nme}\b"))
        st.caption(f"{view.height:,} keys")
        st.dataframe(view, hide_index=True, width="stretch")
    with tabs[3]:
        st.caption("Keys missing on one side that are one character away from a key missing on the other "
                   "(changed, added, dropped or two swapped). HIGH = the compared amount also agrees. "
                   "Confirm or reject each one.")
        if props:
            st.dataframe(out["proposals"], hide_index=True, width="stretch")
        else:
            st.info("No proposals." if cfg["propose"] else "Proposals are switched off.")
    with tabs[4]:
        st.dataframe(out["matched"], hide_index=True, width="stretch")
    with tabs[5]:
        st.caption("Rows with a blank key after cleaning. They can't be matched.")
        st.dataframe(out["no_key"], hide_index=True, width="stretch")
    with tabs[6]:
        q = st.text_input("Search key", key=f"{P}_search")
        view = res.filter(pl.col("KEY").str.contains(q.strip().upper(), literal=True)) if q.strip() else res
        st.dataframe(view, hide_index=True, width="stretch")

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    tag = (title or "GENERAL").replace(" ", "_").upper()
    sheets = {}
    if cfg.get("flow"):
        sheets.update({"Flow funnel": out["flow_funnel"], "Flow paths": out["flow_paths"],
                       "Open items (not complete)": out["flow_open"]})
    sheets |= {"Overview": out["stats"], "Patterns": out["patterns"], "Keys in common": out["pairwise"],
              "Mismatches": out["mismatch"], "Missing": out["missing"],
              "Proposed matches": out["proposals"], "Matched": out["matched"], "No key": out["no_key"]}
    d1, d2 = st.columns(2)
    d1.download_button("⬇️ Results (Excel)", excel_report(sheets), file_name=f"{tag}_RECON_{stamp}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    d2.download_button("⬇️ All results (CSV)", res.write_csv(), file_name=f"{tag}_RECON_{stamp}.csv",
                       mime="text/csv")


def _flow_section(out, names):
    st.markdown("#### 🔀 Flow trace")
    st.caption(" → ".join(names) + ". Each item is followed stage by stage; STUCK AT shows the last stage "
               "it reached. SKIPPED means it appears later in the flow without passing an earlier stage.")
    f = out["flow_funnel"]
    complete = out["flow_paths"].filter(pl.col("FLOW_STATUS") == "COMPLETE")["ITEMS"].sum()
    cols = st.columns(len(names) + 1)
    for col, row in zip(cols, f.iter_rows(named=True)):
        delta = None if row["STOPPED_HERE"] in (None, 0) else f"{row['STOPPED_HERE']:,} stuck here"
        col.metric(f"{row['STAGE']}. {row['DATASET']}", f"{row['REACHED_IN_ORDER']:,}",
                   delta=delta, delta_color="inverse")
    cols[-1].metric("Complete", f"{complete:,}")
    a, b = st.columns([3, 2])
    with a:
        st.dataframe(f, hide_index=True, width="stretch")
    with b:
        st.dataframe(out["flow_paths"], hide_index=True, width="stretch")
    opts = out["flow_paths"].filter(pl.col("FLOW_STATUS") != "COMPLETE")["FLOW_STATUS"].to_list()
    pick = st.multiselect("Open items: show", opts, key=f"{P}_flowpick")
    view = out["flow_open"].filter(pl.col("FLOW_STATUS").is_in(pick)) if pick else out["flow_open"]
    st.caption(f"{view.height:,} items not complete")
    st.dataframe(view, hide_index=True, width="stretch")


SPEC = ToolSpec(
    id="general_recon",
    title="General reconciliation",
    icon="🧮",
    category="Branch & GL",
    summary="Reconcile any 2–10 files: CSV/TXT with any delimiter, Excel sheets, Parquet or JSON. "
            "Build your own key, choose what must agree, save the setup for next time.",
    status="live",
    render=render,
)
