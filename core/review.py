"""
Review widgets: one data source, a set of checks, results for the team to review.

Unlike a reconciliation (two sides matched against each other), a review
loads files of one kind and runs analytical checks over them. A ReviewSpec
gives the loader and an `analyse` function; this module draws the page.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

import polars as pl
import streamlit as st

from core.engine import excel_report


@dataclass
class ReviewSpec:
    id: str
    title: str
    icon: str
    category: str
    summary: str
    status: str                                  # "live" | "planned"
    source_description: str
    loader: Callable                             # [(name, bytes)] -> (df, [messages])
    analyse: Callable                            # df -> ReviewResult
    file_types: list = field(default_factory=lambda: ["txt", "csv", "dat"])
    thresholds: dict = field(default_factory=dict)   # shown read-only on the page
    checks_doc: list = field(default_factory=list)   # plain-language description of each check
    version: int = 1
    kind: str = "review"
    badge_label: str = "Review"                  # word on the badge and the Excel button, e.g. "Reconciliation"
    # column names used by the drill-down and search (defaults = the GIP '*' extract)
    entity_col: str = "credit_account"
    entity_label: str = "credited account"
    time_col: str = "txn_datetime"
    amount_col: str = "credited"
    search_cols: list = field(default_factory=lambda: ["credit_account", "txn_ref", "external_ref", "narration"])
    search_label: str = "Search account, reference or narration"
    notice: str = ""                                # shown above the results, e.g. a data-quality warning
    # several uploads (e.g. inward + outward): [{"key", "label", "loader"}]; analyse then gets {key: df}
    inputs: list = None
    flagged_title: str = "Flagged accounts"      # name of the first tab and its Excel sheet
    flagged_caption: str = ""                    # caption on that tab (default: the flagged-accounts text)
    drill_label: str = "Account drill-down"


@dataclass
class Check:
    name: str
    description: str
    result: pl.DataFrame
    level: str = "account"           # "account" | "transaction" | "amount" | "sender"


@dataclass
class ReviewResult:
    transactions: pl.DataFrame
    flagged_accounts: pl.DataFrame
    checks: list                       # [Check]
    anomalies: Optional[pl.DataFrame] = None
    notes: list = field(default_factory=list)
    overview: dict = field(default_factory=dict)   # label -> value, or (value, tooltip)
    period: str = ""                                # shown under the headline numbers
    warnings: list = field(default_factory=list)    # data problems shown prominently
    extra_tabs: list = field(default_factory=list)  # [(title, caption, DataFrame)] shown after Flagged


def compact(x: float) -> str:
    """50088904.12 -> '50.09M', 3934 -> '3,934'"""
    a = abs(x)
    if a >= 1e9:
        return f"{x / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{x / 1e6:,.2f}M"
    if a >= 1e5:
        return f"{x / 1e3:,.1f}K"
    return f"{x:,.0f}" if float(x).is_integer() else f"{x:,.2f}"


@st.cache_data(show_spinner="Reading files...")
def _load(_loader, spec_id, input_key, version, files):
    return _loader(list(files))


@st.cache_data(show_spinner="Running the checks...")
def _analyse(_spec, spec_id, version, files, _data):
    return _spec.analyse(_data)


def render_review(spec: ReviewSpec, home_page, badge: str):
    left, right = st.columns([5, 1])
    left.title(f"{spec.icon} {spec.title}")
    colour = "gray" if spec.badge_label == "Reconciliation" else "blue"
    left.markdown(f"{badge} &nbsp; :{colour}-badge[{spec.badge_label}] &nbsp; {spec.category}")
    if home_page is not None:
        right.page_link(home_page, label="← All recons")
    st.caption(spec.summary)

    inputs = spec.inputs or [{"key": "files", "label": spec.source_description, "loader": spec.loader}]
    cols_up = st.columns(len(inputs))
    uploads = {}
    for col, inp in zip(cols_up, inputs):
        uploads[inp["key"]] = col.file_uploader(inp["label"], type=spec.file_types,
                                                accept_multiple_files=True, key=f"{spec.id}_{inp['key']}")
    with st.expander("Checks and thresholds"):
        for line in spec.checks_doc:
            st.markdown(f"- {line}")
        if spec.thresholds:
            st.dataframe(pl.DataFrame({"SETTING": list(spec.thresholds),
                                       "VALUE": [str(v) for v in spec.thresholds.values()]}),
                         hide_index=True, width="stretch")
    if not all(uploads.values()):
        st.info("Upload " + (" and ".join(i["label"].split(" (")[0] for i in inputs) if spec.inputs
                             else "one or more files") + f" to run the {spec.badge_label.lower()}.")
        return

    data, msgs, key = {}, [], []
    for inp in inputs:
        files = tuple((f.name, f.getvalue()) for f in uploads[inp["key"]])
        key.append(files)
        try:
            df, m = _load(inp["loader"], spec.id, inp["key"], spec.version, files)
        except Exception as e:
            st.error(f"Could not load the data ({inp['label']}): {e}")
            return
        if not df.height:
            st.warning(f"{inp['label']}: the files contain no transactions.")
            return
        data[inp["key"]] = df
        msgs += m
    res: ReviewResult = _analyse(spec, spec.id, spec.version, tuple(key),
                                 data if spec.inputs else data["files"])

    # ---- headline
    cols = st.columns(len(res.overview) or 1)
    for col, (label, value) in zip(cols, res.overview.items()):
        value, tip = value if isinstance(value, tuple) else (value, None)
        col.metric(label, value, help=tip)
    if res.period:
        st.caption(res.period)
    for w in res.warnings + [m[1:] for m in msgs if m.startswith("!")]:
        st.warning(w)
    with st.expander("Load log"):
        for m in msgs + res.notes:
            if not m.startswith("!"):
                st.write(m)

    checks_hit = [c for c in res.checks if c.result.height]
    tab_names = [f"{spec.flagged_title} ({res.flagged_accounts.height:,})"]
    tab_names += [f"{title} ({df_.height:,})" for title, _, df_ in res.extra_tabs]
    tab_names += [f"Checks ({len(checks_hit)} of {len(res.checks)} with hits)"]
    if res.anomalies is not None:
        tab_names.append(f"Anomalies ({res.anomalies.height:,})")
    tab_names += [spec.drill_label, "All transactions"]
    tabs = st.tabs(tab_names)
    t = iter(tabs)

    with next(t):
        st.caption(spec.flagged_caption or f"One row per {spec.entity_label} that tripped at least one check, "
                   "most indicators first. Use the drill-down tab to see an account's transactions.")
        fa = res.flagged_accounts
        if fa.height and "indicator_count" in fa.columns and int(fa["indicator_count"].max()) > 1:
            top = int(fa["indicator_count"].max())
            m = st.select_slider("Show accounts with at least this many indicators",
                                 options=list(range(1, top + 1)), value=min(2, top),
                                 key=f"{spec.id}_min_ind")
            fa = fa.filter(pl.col("indicator_count") >= m)
        st.caption(f"{fa.height:,} rows")
        st.dataframe(fa, hide_index=True, width="stretch")

    for title, caption, df_ in res.extra_tabs:
        with next(t):
            st.caption(caption)
            st.dataframe(df_, hide_index=True, width="stretch")

    with next(t):
        summary = pl.DataFrame({
            "CHECK": [c.name for c in res.checks],
            "LEVEL": [c.level for c in res.checks],
            "HITS": [c.result.height for c in res.checks],
            "WHAT IT LOOKS FOR": [c.description for c in res.checks],
        })
        st.dataframe(summary, hide_index=True, width="stretch")
        pick = st.selectbox("Show check", [c.name for c in res.checks], key=f"{spec.id}_check")
        chosen = next(c for c in res.checks if c.name == pick)
        st.caption(chosen.description)
        st.dataframe(chosen.result, hide_index=True, width="stretch")

    if res.anomalies is not None:
        with next(t):
            st.caption("Transactions an Isolation Forest model scores as most unlike the rest "
                       "(amount, timing, posting type and the account's activity). "
                       "A high score is a prompt to look, not a finding.")
            st.dataframe(res.anomalies, hide_index=True, width="stretch")

    with next(t):
        E = spec.entity_col
        accounts = res.flagged_accounts[E].to_list() if res.flagged_accounts.height else []
        c1, c2 = st.columns([2, 1])
        default_drill = spec.drill_label == "Account drill-down"
        acct = c1.selectbox("Flagged account" if default_drill else f"Pick from {spec.flagged_title.lower()}",
                            [""] + accounts, key=f"{spec.id}_acct")
        typed = c2.text_input("…or type any account" if default_drill else f"…or type any {spec.entity_label}",
                              key=f"{spec.id}_acct_typed")
        acct = typed.strip() or acct
        if acct:
            tx = res.transactions.filter(pl.col(E).cast(pl.String) == acct).sort(spec.time_col, nulls_last=True)
            row = res.flagged_accounts.filter(pl.col(E).cast(pl.String) == acct)
            if row.height and "reasons" in row.columns:
                st.markdown(f"**Indicators:** {row['reasons'][0]}")
            st.caption(f"{tx.height:,} transactions, total {tx[spec.amount_col].sum():,.2f}")
            st.dataframe(tx, hide_index=True, width="stretch")

    with next(t):
        q = st.text_input(spec.search_label, key=f"{spec.id}_search")
        view = res.transactions
        if q.strip():
            ql = q.strip().lower()
            view = view.filter(pl.any_horizontal(
                pl.col(c).cast(pl.String).str.to_lowercase().str.contains(ql, literal=True)
                for c in spec.search_cols))
        st.caption(f"{view.height:,} transactions")
        st.dataframe(view, hide_index=True, width="stretch")

    # ---- downloads
    st.divider()
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    sheets = {spec.flagged_title[:31]: res.flagged_accounts,
              **{title[:31]: df_ for title, _, df_ in res.extra_tabs},
              "Check summary": pl.DataFrame({"CHECK": [c.name for c in res.checks],
                                             "HITS": [c.result.height for c in res.checks],
                                             "WHAT IT LOOKS FOR": [c.description for c in res.checks]})}
    for c in checks_hit:
        sheets[c.name[:31]] = c.result
    if res.anomalies is not None:
        sheets["Anomalies"] = res.anomalies
    sheets["Settings"] = pl.DataFrame({"SETTING": list(spec.thresholds),
                                       "VALUE": [str(v) for v in spec.thresholds.values()]})
    d1, d2 = st.columns(2)
    d1.download_button(f"⬇️ {spec.badge_label} report (Excel)", excel_report(sheets),
                       file_name=f"{spec.id.upper()}_{stamp}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    d2.download_button("⬇️ Flagged accounts (CSV)", res.flagged_accounts.write_csv(),
                       file_name=f"{spec.id.upper()}_FLAGGED_{stamp}.csv", mime="text/csv")
