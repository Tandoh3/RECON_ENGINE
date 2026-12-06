"""Streamlit pages: the engine home (widget grid) and the child recon page."""
from datetime import datetime

import polars as pl
import streamlit as st

from core.proposals import split_unreconciled
from core.review import render_review
from core.engine import (ReconSpec, by_branch, completeness, excel_report,
                         flag_outside_period, reconcile, status_info, summarise)

STATUS_BADGE = {"live": ":green-badge[● Live]", "planned": ":orange-badge[◌ Planned]"}


# ===================================================================== home
def render_home(specs: list, pages: dict):
    st.title("🏦 Reconciliation Engine")
    st.caption("Pick a reconciliation or review to open it. Each one runs on its own page.")

    live = sum(s.status == "live" for s in specs)
    c1, c2, c3 = st.columns(3)
    c1.metric("Widgets", len(specs))
    c2.metric("Live", live)
    c3.metric("Planned", len(specs) - live)

    q = st.text_input("Search", placeholder="e.g. ATM, MTN, card, nostro",
                      label_visibility="collapsed")
    shown = [s for s in specs
             if not q or q.lower() in f"{s.title} {s.summary} {s.category}".lower()]

    for category in dict.fromkeys(s.category for s in shown):
        st.subheader(category)
        group = [s for s in shown if s.category == category]
        for row in range(0, len(group), 3):
            cols = st.columns(3)
            for col, spec in zip(cols, group[row:row + 3]):
                with col.container(border=True, height=210):
                    st.markdown(f"### {spec.icon} {spec.title}")
                    label = getattr(spec, "badge_label", "Review")
                    colour = "gray" if label == "Reconciliation" else "blue"
                    kind = {"review": f":{colour}-badge[{label}]",
                            "tool": ":violet-badge[Any files]"} \
                        .get(getattr(spec, "kind", ""), ":gray-badge[Reconciliation]")
                    st.markdown(f"{STATUS_BADGE[spec.status]} {kind}")
                    st.caption(spec.summary)
                    st.page_link(pages[spec.id], label="Open →", icon=None)
    if not shown:
        st.info("No reconciliation matches that search.")


def _header(spec: ReconSpec, home_page):
    left, right = st.columns([5, 1])
    left.title(f"{spec.icon} {spec.title}")
    left.markdown(f"{STATUS_BADGE[spec.status]} &nbsp; {spec.category}")
    if home_page is not None:
        right.page_link(home_page, label="← All recons")
    st.caption(spec.summary)


# ===================================================================== planned
def render_planned(spec: ReconSpec, home_page):
    _header(spec, home_page)
    st.info("This reconciliation is designed but not built yet. Below is how it will work.")

    c1, c2 = st.columns(2)
    for col, s in ((c1, spec.a), (c2, spec.b)):
        with col.container(border=True):
            st.markdown(f"**{s.label}**: {s.description}")
            st.markdown(f"- Match key: `{s.key or 'TBD'}`\n"
                        f"- Amount: `{s.amount or 'TBD'}`"
                        + (f"\n- Fee: `{s.fee}`" if s.fee else "")
                        + (f"\n- Status: `{s.status}` must be {', '.join(s.success_statuses)}"
                           if s.status else "")
                        + (f"\n- Branch: `{s.branch}`" if s.branch else ""))

    st.subheader("Matching rules")
    for rule in spec.matching_rules:
        st.markdown(f"- {rule}")

    st.subheader("Exception statuses")
    st.dataframe(pl.DataFrame({"RECON_STATUS": list(status_info(spec)),
                               "MEANING": list(status_info(spec).values())}),
                 hide_index=True, width="stretch")

    #st.subheader("Implementation sketch")
    #st.code(spec.pseudo.strip(), language="python")
    #st.caption(f"To build it: fill in the loaders in `recons/{spec.id}.py`, "
               #"set status=\"live\", and the engine provides the rest of this page.")


# ===================================================================== live
@st.cache_data(show_spinner="Reading files...")
def _load(_spec_side, spec_id, side, version, files):
    return _spec_side.loader(list(files))


def _upload(source, key):
    files = st.file_uploader(f"{source.label}: {source.description}",
                             type=source.file_types, accept_multiple_files=source.multiple,
                             key=key)
    if not files:
        return None
    files = files if isinstance(files, list) else [files]
    return tuple((f.name, f.getvalue()) for f in files)


def _unrec_view(spec, df, statuses, key):
    f1, f2, f3 = st.columns([2, 1, 1])
    pick = f1.multiselect("Status", statuses, key=f"{spec.id}_{key}_status")
    ref = f2.text_input("Search reference", key=f"{spec.id}_{key}_ref")
    period = f3.selectbox("Common period", ["All", "Inside only", "Outside only"],
                          key=f"{spec.id}_{key}_period")
    if pick:
        df = df.filter(pl.col("RECON_STATUS").is_in(pick))
    if ref.strip():
        df = df.filter(pl.col("REF").cast(pl.String).str.contains(ref.strip(), literal=True))
    if period != "All":
        out = pl.col("OUTSIDE_COMMON_PERIOD").fill_null(False)
        df = df.filter(out if period == "Outside only" else ~out)
    st.caption(f"{df.height:,} rows")
    st.dataframe(df, hide_index=True, width="stretch")


def render_live(spec: ReconSpec, home_page):
    _header(spec, home_page)
    A, B = spec.a.label, spec.b.label

    with st.container(border=True):
        u1, u2 = st.columns(2)
        with u1:
            a_files = _upload(spec.a, f"{spec.id}_a")
        with u2:
            b_files = _upload(spec.b, f"{spec.id}_b")
    with st.expander("How this reconciliation works"):
        for rule in spec.matching_rules:
            st.markdown(f"- {rule}")

    if not a_files or not b_files:
        st.info(f"Upload the {A} and {B} files to run the reconciliation.")
        return

    try:
        a_df, a_msgs = _load(spec.a, spec.id, "a", spec.version, a_files)
        b_df, b_msgs = _load(spec.b, spec.id, "b", spec.version, b_files)
    except Exception as e:
        st.error(f"Could not load the data: {e}")
        return

    recon = reconcile(spec, a_df, b_df)
    coverage, daily, cov_msgs, common = completeness(spec, a_df, b_df, recon)
    unrec_all = flag_outside_period(spec, recon.filter(pl.col("RECON_STATUS") != "MATCHED"), common)

    # ---- branch filter (applies to every view below)
    branches = sorted(b for b in recon["BRANCH"].drop_nulls().unique().to_list())
    branch = "All branches"
    if branches:
        branch = st.selectbox("Branch", ["All branches"] + branches, key=f"{spec.id}_branch")
    if branch != "All branches":
        recon = recon.filter(pl.col("BRANCH") == branch)
        unrec_all = unrec_all.filter(pl.col("BRANCH") == branch)
    matched = recon.filter(pl.col("RECON_STATUS") == "MATCHED")
    summary = summarise(spec, recon)

    # ---- headline numbers
    cols = st.columns(6 if (spec.b.fee or getattr(spec, "charges_included", False)) else 5)
    cols[0].metric(f"{A} rows", f"{a_df.height:,}")
    cols[1].metric(f"{B} rows", f"{b_df.height:,}")
    cols[2].metric("Matched", f"{matched.height:,}")
    cols[3].metric("Unreconciled", f"{unrec_all.height:,}")
    cols[4].metric("Match rate", f"{matched.height / max(recon.height, 1):.1%}")
    if getattr(spec, "charges_included", False):
        m = recon.filter(pl.col("RECON_STATUS") == "MATCHED")
        income, svc, chg = m["BANK_INCOME"].sum(), m[f"{B}_SERVICE_CHARGE"].sum(), m["CUSTOMER_CHARGES"].sum()
        cols[5].metric("Bank income", f"{income:,.2f}",
                       help=f"On matched items: charges {chg:,.2f} ({B} amount − {A} amount) − {B} service "
                            f"charge {svc:,.2f} = bank income {income:,.2f}")
    elif spec.b.fee:
        with_fee = (recon["FEE_APPLIED"] & (recon["RECON_STATUS"] == "MATCHED")).sum()
        cols[5].metric("Matched with fee", f"{int(with_fee):,}")

    if getattr(spec, "charges_included", False):
        loss = recon.filter((pl.col("RECON_STATUS") == "MATCHED") & pl.col("INCOME_CHECK").str.starts_with("LOSS"))
        if loss.height:
            st.warning(f"{loss.height:,} matched item(s) show a loss for the bank (GHS {loss['BANK_INCOME'].sum():,.2f}): "
                       f"{A} more than the {B} amount, or the {B} fee more than the charges. Filter the Matched tab "
                       "on INCOME_CHECK.")

    with st.expander("Load log"):
        for m in a_msgs + b_msgs:
            st.write(m)

    missing_statuses = [f"MISSING_IN_{B}", f"MISSING_IN_{A}"]
    other_statuses = [s for s in status_info(spec) if s not in missing_statuses + ["MATCHED"]]
    proposals, missing, exceptions = split_unreconciled(spec, unrec_all, spec.proposal_window_days)

    p1, p2, p3 = st.columns(3)
    p1.metric("Proposed matches (to investigate)", f"{proposals.height:,}",
              help="Pairs that look like a mistyped T24 reference")
    p2.metric("Missing: trace manually", f"{missing.height:,}")
    p3.metric("Other exceptions", f"{exceptions.height:,}")

    tabs = st.tabs(["Summary", f"Proposed matches ({proposals.height:,})",
                    f"Missing: trace manually ({missing.height:,})",
                    f"Other exceptions ({exceptions.height:,})",
                    f"Matched ({matched.height:,})", "By branch", "Data completeness", "Source data"])
    with tabs[0]:
        st.dataframe(summary, hide_index=True, width="stretch")
    with tabs[1]:
        st.caption(f"Unmatched {A} and {B} items that agree on amount, currency and date "
                   f"(within {spec.proposal_window_days} days) but not on reference: likely a "
                   f"data-capture error. A recon officer must confirm or reject each one. "
                   "HIGH = reference 1 digit off, MEDIUM = 2 digits off, "
                   "LOW = only possible candidate for that amount.")
        if proposals.height:
            conf = st.multiselect("Confidence", ["HIGH", "MEDIUM", "LOW"],
                                  key=f"{spec.id}_conf")
            view = proposals.filter(pl.col("CONFIDENCE").is_in(conf)) if conf else proposals
            st.caption(f"{view.height:,} proposals")
            st.dataframe(view, hide_index=True, width="stretch")
        else:
            st.info("No proposed matches.")
    with tabs[2]:
        st.caption(f"On one side only, with no possible match on the other side: "
                   f"in {A} but not {B}, or in {B} but not {A}. These need manual tracing.")
        _unrec_view(spec, missing, missing_statuses, "missing")
    with tabs[3]:
        st.caption("Found on both sides but disagreeing (amount, fee, currency, status), "
                   "or with no usable reference and no proposed match.")
        _unrec_view(spec, exceptions, other_statuses, "other")
    with tabs[4]:
        st.dataframe(matched, hide_index=True, width="stretch")
    with tabs[5]:
        st.dataframe(by_branch(recon), hide_index=True, width="stretch")
    with tabs[6]:
        for m in cov_msgs:
            st.write(m)
        if common[0] is not None:
            st.write(f"**Common period:** {common[0]} → {common[1]}")
        if coverage.width:
            st.dataframe(coverage, hide_index=True, width="stretch")
        if daily.height:
            issues = st.checkbox("Show only days with issues", value=True, key=f"{spec.id}_days")
            st.dataframe(daily.filter(pl.col("CHECK") != "OK") if issues else daily,
                         hide_index=True, width="stretch")
    with tabs[7]:
        st.subheader(A)
        st.dataframe(a_df, hide_index=True, width="stretch")
        st.subheader(B)
        st.dataframe(b_df, hide_index=True, width="stretch")

    st.divider()
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    tag = f"{spec.id.upper()}" + ("" if branch == "All branches" else f"_{branch}")
    sheets = {"Summary": summary,
              "Proposed matches": proposals,
              "Missing - trace manually": missing}
    for s in other_statuses:                       # one sheet per other exception type
        part = exceptions.filter(pl.col("RECON_STATUS") == s)
        if part.height:
            sheets[s] = part
    sheets.update({"Matched": matched, "By branch": by_branch(recon),
                   "Coverage": coverage, "Daily": daily})
    d1, d2, d3 = st.columns(3)
    d1.download_button("⬇️ Full recon report (Excel)", excel_report(sheets),
                       file_name=f"{tag}_RECON_{stamp}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    d2.download_button("⬇️ Proposed matches (CSV)", proposals.write_csv() if proposals.width else "",
                       file_name=f"{tag}_PROPOSED_{stamp}.csv", mime="text/csv")
    d3.download_button("⬇️ Missing: trace manually (CSV)", missing.write_csv(),
                       file_name=f"{tag}_MISSING_{stamp}.csv", mime="text/csv")


def render(spec: ReconSpec, home_page):
    if getattr(spec, "kind", "") == "tool":
        spec.render(spec, home_page, STATUS_BADGE[spec.status])
    elif getattr(spec, "kind", "") == "review":
        render_review(spec, home_page, STATUS_BADGE[spec.status])
    else:
        (render_live if spec.status == "live" else render_planned)(spec, home_page)
