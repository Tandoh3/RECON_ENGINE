"""
GIP Inward ↔ Outward Correlation — LIVE (review widget, two uploads).

Each direction alone shows half the story. Joined on OUR account, the two
reveal how money moves through the bank:
  pass-through   money in, then out again within hours (mule behaviour)
  round trip     money comes from an external account and goes back to it
  loop           our customer A pays an outsider X, who pays our customer B
  hub            one account collecting from many and paying out to many
  cash-out       in from banks, out to mobile-money wallets
  networks       groups of our accounts tied together through shared outsiders
plus an Isolation Forest on each account's combined in/out profile.
"""
import warnings

import polars as pl

from core.review import Check, ReviewResult, ReviewSpec, compact
from recons.gip_channel import isolation_scores, load_gip_channel, reason

A = "account"            # our customer
X = "external"           # the outside account

T = {
    "PASS_WINDOW": "24h",           # an outward this soon after an inward counts as passing through
    "PASS_RATIO": 0.8,              # share of the money received that leaves within the window
    "PASS_MIN_VALUE": 2_000,        # ignore accounts receiving less
    "FAST_MIN": 60,                 # a fast pass-through: out within this many minutes ...
    "FAST_SHARE": 0.8,              # ... of at least this share of the credit
    "FAST_REPEAT": 2,               # flag an account with this many fast pass-throughs
    "MIRROR_TOLERANCE": 0.02,       # out amount within 2% of the credit = same money
    "LOOP_HOURS": 72,               # A pays X, X pays B within this many hours
    "HUB_SENDERS": 5, "HUB_BENEFICIARIES": 5,
    "CASHOUT_WALLET_SHARE": 0.8, "CASHOUT_MIN_VALUE": 5_000, "CASHOUT_IN_WALLET_MAX": 0.5,
    "SHARED_EXTERNAL": 3,           # an outsider dealing with this many of our accounts
    "NETWORK_MIN_ACCOUNTS": 3,      # a network = this many of our accounts linked through outsiders
    "ANOMALY_SHARE": 0.03,
}


def _sides(data):
    inn = (data["inward"].filter(pl.col("moved"))
           .select(pl.col("dest_account").alias(A), pl.col("src_account").alias(X), "amount", "txn_time",
                   "fi_name", "fi_type", "reference", "system_defect")
           .with_columns(direction=pl.lit("IN")))
    out = (data["outward"].filter(pl.col("moved"))
           .select(pl.col("src_account").alias(A), pl.col("dest_account").alias(X), "amount", "txn_time",
                   "fi_name", "fi_type", "reference", "system_defect")
           .with_columns(direction=pl.lit("OUT")))
    return inn, out


def _networks(inn, out, min_accounts):
    """Union-find over our accounts and outsiders (fintech/aggregator outsiders excluded:
    they link everyone)."""
    edges = (pl.concat([inn, out]).filter(pl.col("fi_type") != "Fintech")
               .select(pl.col(A).cast(pl.String), pl.col(X).cast(pl.String)).unique().drop_nulls().rows())
    parent = {}

    def find(n):
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for a, x in edges:
        ra, rx = find("A:" + a), find("X:" + x)
        if ra != rx:
            parent[ra] = rx
    groups = {}
    for n in list(parent):
        groups.setdefault(find(n), []).append(n)
    rows, member_rows = [], []
    nid = 0
    for members in sorted(groups.values(), key=len, reverse=True):
        ours = sorted(m[2:] for m in members if m.startswith("A:"))
        outs = sorted(m[2:] for m in members if m.startswith("X:"))
        if len(ours) < min_accounts:
            continue
        nid += 1
        rows.append({"network": nid, "our_accounts": len(ours), "outsiders": len(outs),
                     "accounts": ", ".join(ours[:30]) + (" …" if len(ours) > 30 else ""),
                     "outsider_list": ", ".join(outs[:30]) + (" …" if len(outs) > 30 else "")})
        member_rows += [{A: a, "network": nid, "network_size": len(ours)} for a in ours]
    nets = pl.DataFrame(rows) if rows else pl.DataFrame(schema={"network": pl.Int64, "our_accounts": pl.Int64})
    members = (pl.DataFrame(member_rows) if member_rows
               else pl.DataFrame(schema={A: pl.String, "network": pl.Int64, "network_size": pl.Int64}))
    return nets, members


def analyse(data: dict) -> ReviewResult:
    inn, out = _sides(data)
    c, t = pl.col("amount"), pl.col("txn_time")
    checks, reasons, notes = [], [], []

    def add(name, text, result, level="account", why=None, ent=A):
        checks.append(Check(name, text, result, level))
        if why:
            reasons.append(reason(result, ent, why))

    # ---- per-account profile on both sides
    pin = inn.group_by(A).agg(in_count=pl.len(), in_value=c.sum().round(2), senders=pl.col(X).n_unique(),
                              in_institutions=pl.col("fi_name").n_unique(),
                              in_wallet_share=(c.filter(pl.col("fi_type") == "Wallet").sum() / c.sum()).round(2),
                              first_in=t.min())
    pout = out.group_by(A).agg(out_count=pl.len(), out_value=c.sum().round(2), beneficiaries=pl.col(X).n_unique(),
                               out_institutions=pl.col("fi_name").n_unique(),
                               out_wallet_share=(c.filter(pl.col("fi_type") == "Wallet").sum() / c.sum()).round(2),
                               last_out=t.max())
    prof = pin.join(pout, on=A, how="full", coalesce=True).with_columns(
        pl.col("in_count", "out_count").fill_null(0), pl.col("in_value", "out_value").fill_null(0.0))
    both = prof.filter((pl.col("in_count") > 0) & (pl.col("out_count") > 0))

    # ---- pass-through: each outward matched to the latest earlier inward on the same account
    ti = inn.filter(t.is_not_null()).sort(A, "txn_time").select(
        A, in_time=t, in_amount=c, sender=pl.col(X), in_institution=pl.col("fi_name"), in_reference=pl.col("reference"),
        txn_time=t)
    to = out.filter(t.is_not_null()).sort(A, "txn_time")
    warnings.filterwarnings("ignore", message="Sortedness of columns cannot be checked")
    matched = (to.join_asof(ti, on="txn_time", by=A, strategy="backward", tolerance=T["PASS_WINDOW"])
                 .filter(pl.col("in_time").is_not_null())
                 .with_columns(mins_after_in=(t - pl.col("in_time")).dt.total_minutes()))
    pt = (matched.group_by(A).agg(out_after_in=c.sum().round(2), median_minutes=pl.col("mins_after_in").median())
                 .join(pin.select(A, "in_value", "senders"), on=A)
                 .with_columns(passed_share=(pl.col("out_after_in") / pl.col("in_value")).round(2))
                 .filter((pl.col("passed_share") >= T["PASS_RATIO"]) & (pl.col("in_value") >= T["PASS_MIN_VALUE"]))
                 .sort("in_value", descending=True))
    add("Pass-through", f"{T['PASS_RATIO']:.0%}+ of the money received left again within {T['PASS_WINDOW']} "
        f"(accounts receiving GHS {T['PASS_MIN_VALUE']:,}+): the account is a channel, not a destination.",
        pt, why="Pass-through")
    fast = (matched.filter((pl.col("mins_after_in") <= T["FAST_MIN"]) & (c >= T["FAST_SHARE"] * pl.col("in_amount")))
                   .select(A, "in_time", "in_amount", "sender", "in_institution", "txn_time", "mins_after_in",
                           pl.col("amount").alias("out_amount"), pl.col(X).alias("beneficiary"),
                           pl.col("fi_name").alias("out_institution"), "fi_type", "in_reference", "reference")
                   .sort("mins_after_in"))
    add("Fast pass-through", f"An outward of at least {T['FAST_SHARE']:.0%} of a credit within "
        f"{T['FAST_MIN']} minutes of receiving it. Accounts with {T['FAST_REPEAT']}+ such pairs are flagged.",
        fast, "transaction")
    reasons.append(reason(fast.filter(pl.len().over(A) >= T["FAST_REPEAT"]), A, "Repeated fast pass-through"))
    mirror = fast.filter(((pl.col("out_amount") - pl.col("in_amount")).abs()
                          <= T["MIRROR_TOLERANCE"] * pl.col("in_amount")))
    add("Same money out as in", f"The outward amount is within {T['MIRROR_TOLERANCE']:.0%} of the credit just "
        "received.", mirror, "transaction", why="Same money out as in")

    # ---- round trip and loops through outsiders
    rt = (inn.select(A, X, in_time=t, in_amount=c, in_institution=pl.col("fi_name"))
             .join(out.select(A, X, out_time=t, out_amount=c), on=[A, X])
             .with_columns(hours_apart=((pl.col("out_time") - pl.col("in_time")).dt.total_minutes() / 60).round(1))
             .sort(A, "in_time"))
    add("Round trip", "Money received from an outside account and sent back to the same account (or the other "
        "way round).", rt, "transaction", why="Round trip")
    loop = (out.select(pl.col(A).alias("from_account"), X, out_time=t, out_amount=c,
                       out_institution=pl.col("fi_name"))
               .join(inn.select(pl.col(A).alias("to_account"), X, in_time=t, in_amount=c), on=X)
               .filter(pl.col("from_account") != pl.col("to_account"))
               .with_columns(hours_apart=((pl.col("in_time") - pl.col("out_time")).dt.total_minutes() / 60).round(1))
               .filter(pl.col("hours_apart").is_between(0, T["LOOP_HOURS"]))
               .sort("hours_apart"))
    add("Loop through an outsider", f"Our customer A pays an outside account, which pays our customer B within "
        f"{T['LOOP_HOURS']} hours: layering through an account at another institution.", loop, "transaction")
    if loop.height:
        reasons.append(pl.concat([loop.select(pl.col("from_account").cast(pl.String).alias(A)),
                                  loop.select(pl.col("to_account").cast(pl.String).alias(A))]).unique()
                         .with_columns(reason=pl.lit("Loop through an outsider")))

    # ---- profile checks
    hub = (inn.with_columns(day=t.dt.date()).group_by(A, "day").agg(senders=pl.col(X).n_unique(), in_value=c.sum().round(2))
              .join(out.with_columns(day=t.dt.date()).group_by(A, "day")
                       .agg(beneficiaries=pl.col(X).n_unique(), out_value=c.sum().round(2)), on=[A, "day"])
              .filter((pl.col("senders") >= T["HUB_SENDERS"]) & (pl.col("beneficiaries") >= T["HUB_BENEFICIARIES"]))
              .sort("in_value", descending=True))
    add("Collector and distributor", f"On one day, receives from {T['HUB_SENDERS']}+ senders and pays "
        f"{T['HUB_BENEFICIARIES']}+ beneficiaries: a hub moving many people's money.", hub,
        why="Collector and distributor")
    add("Bank in, wallet out", f"Money mostly arrives from banks (under {T['CASHOUT_IN_WALLET_MAX']:.0%} from "
        f"wallets) and {T['CASHOUT_WALLET_SHARE']:.0%}+ leaves to wallets, GHS {T['CASHOUT_MIN_VALUE']:,}+: "
        "cash-out through mobile money.",
        both.filter((pl.col("in_wallet_share").fill_null(0) < T["CASHOUT_IN_WALLET_MAX"])
                    & (pl.col("out_wallet_share") >= T["CASHOUT_WALLET_SHARE"])
                    & (pl.col("out_value") >= T["CASHOUT_MIN_VALUE"])).sort("out_value", descending=True),
        why="Bank in, wallet out")
    ext = (pl.concat([inn, out]).filter(pl.col("fi_type") != "Fintech")
             .group_by(X).agg(our_accounts=pl.col(A).n_unique(), directions=pl.col("direction").unique().sort()
                              .str.join("+"), value=c.sum().round(2), institution=pl.col("fi_name").first(),
                              accounts=pl.col(A).unique().sort().str.join(", "))
             .filter(pl.col("our_accounts") >= T["SHARED_EXTERNAL"]).sort("our_accounts", descending=True))
    add("Outsider shared by many of our accounts", f"An outside bank or wallet account dealing with "
        f"{T['SHARED_EXTERNAL']}+ of our customers (fintechs excluded).", ext, "outsider")

    nets, members = _networks(inn, out, T["NETWORK_MIN_ACCOUNTS"])
    add("Network of linked accounts", f"{T['NETWORK_MIN_ACCOUNTS']}+ of our accounts tied together through shared "
        "outside accounts (fintechs excluded): possibly one group operating several accounts.", nets, "network")
    if members.height:
        reasons.append(members.select(pl.col(A).cast(pl.String),
                                      reason=pl.format("Network {} ({} accounts)", pl.col("network"),
                                                       pl.col("network_size"))))

    # ---- machine learning on the combined profile
    anom = None
    gap = matched.group_by(A).agg(med_gap=pl.col("mins_after_in").median())
    feat = (prof.join(gap, on=A, how="left")
                .join(data["inward"].group_by(pl.col("dest_account").alias(A))
                      .agg(in_declined=(~pl.col("moved")).sum(), in_defects=pl.col("system_defect").sum()), on=A, how="left")
                .join(data["outward"].group_by(pl.col("src_account").alias(A))
                      .agg(out_declined=(~pl.col("moved")).sum(), out_defects=pl.col("system_defect").sum()),
                      on=A, how="left")
                .with_columns(
                    f_in_n=pl.col("in_count").cast(pl.Float64).log1p(), f_out_n=pl.col("out_count").cast(pl.Float64).log1p(),
                    f_in_v=pl.col("in_value").log1p(), f_out_v=pl.col("out_value").log1p(),
                    f_ratio=(pl.col("out_value") / (pl.col("in_value") + 1)).clip(0, 10),
                    f_senders=pl.col("senders").fill_null(0).cast(pl.Float64),
                    f_bens=pl.col("beneficiaries").fill_null(0).cast(pl.Float64),
                    f_in_wallet=pl.col("in_wallet_share").fill_null(0), f_out_wallet=pl.col("out_wallet_share").fill_null(0),
                    f_gap=pl.col("med_gap").fill_null(1e4).clip(0, 1e4).log1p(),
                    f_declined=(pl.col("in_declined").fill_null(0) + pl.col("out_declined").fill_null(0)).cast(pl.Float64),
                    f_defects=(pl.col("in_defects").fill_null(0) + pl.col("out_defects").fill_null(0)).cast(pl.Float64)))
    if feat.height >= 50:
        sc = isolation_scores(feat, [x for x in feat.columns if x.startswith("f_")], T["ANOMALY_SHARE"])
        if sc is None:
            notes.append("ℹ️ Machine-learning scoring skipped: install scikit-learn to enable it.")
        else:
            anom = (feat.with_columns(risk_score=sc[0], is_anomaly=sc[1]).filter("is_anomaly")
                        .sort("risk_score", descending=True)
                        .select("risk_score", A, "in_count", "in_value", "senders", "out_count", "out_value",
                                "beneficiaries", "in_wallet_share", "out_wallet_share",
                                pl.col("med_gap").alias("median_minutes_in_to_out")))
            reasons.append(reason(anom, A, "Unusual in/out profile (ML)"))

    # ---- flagged accounts with a one-line story
    base = (prof.join(pt.select(A, "passed_share", "median_minutes"), on=A, how="left")
                .join(members.select(A, "network"), on=A, how="left")
                .with_columns(story=pl.format(
                    "In GHS {} from {} sender(s); out GHS {} to {} beneficiary(ies), {}% to wallets{}",
                    pl.col("in_value").round(0).cast(pl.Int64), pl.col("senders").fill_null(0),
                    pl.col("out_value").round(0).cast(pl.Int64), pl.col("beneficiaries").fill_null(0),
                    (pl.col("out_wallet_share").fill_null(0) * 100).round(0).cast(pl.Int64),
                    pl.when(pl.col("passed_share").is_not_null())
                      .then(pl.format("; {}% left within 24h, median {} min",
                                      (pl.col("passed_share") * 100).round(0).cast(pl.Int64),
                                      pl.col("median_minutes").round(0).cast(pl.Int64)))
                      .otherwise(pl.lit("")))))
    rs = [r for r in reasons if r is not None and r.height]
    if rs:
        r = (pl.concat(rs).unique().group_by(A)
               .agg(indicator_count=pl.len(), reasons=pl.col("reason").sort().str.join("; ")))
        flagged = (r.join(base.with_columns(pl.col(A).cast(pl.String)), on=A, how="left")
                    .select(A, "indicator_count", "story", "in_value", "out_value", "senders", "beneficiaries",
                            "network", "reasons")
                    .sort(["indicator_count", "in_value"], descending=True, nulls_last=True))
    else:
        flagged = pl.DataFrame(schema={A: pl.String, "indicator_count": pl.UInt32, "reasons": pl.String})

    tx = (pl.concat([inn, out]).select(A, "direction", "txn_time", "amount", X, "fi_name", "fi_type", "reference")
            .sort(A, "txn_time", nulls_last=True))
    strong = flagged.filter(pl.col("indicator_count") >= 2).height if flagged.height else 0
    overview = {
        "Accounts in both directions": (compact(both.height), f"{both.height:,} of our accounts both received and sent"),
        "Pass-through accounts": (compact(pt.height), f"GHS {pt['out_after_in'].sum():,.2f} left within {T['PASS_WINDOW']}"),
        "Loops and round trips": (compact(loop.height + rt.height), f"{loop.height:,} loops, {rt.height:,} round trips"),
        "Networks": (compact(nets.height), f"{nets.height:,} groups of {T['NETWORK_MIN_ACCOUNTS']}+ linked accounts"),
        "Flagged, 2+ indicators": (compact(strong), f"{flagged.height:,} with at least 1 indicator"),
    }
    tt = tx["txn_time"].drop_nulls()
    period = (f"Period: {tt.min():%d %b %Y %H:%M} → {tt.max():%d %b %Y %H:%M} · " if tt.len() else "") + \
             f"{inn.height:,} inward and {out.height:,} outward transactions that went through (approved + system defect)"
    return ReviewResult(
        transactions=tx, flagged_accounts=flagged, checks=checks, anomalies=anom, notes=notes,
        overview=overview, period=period,
        extra_tabs=[("Pass-through", "Accounts where most of the money received left again within "
                     f"{T['PASS_WINDOW']}. passed_share = money out after a credit ÷ money in.", pt),
                    ("Networks", "Groups of our accounts linked through shared outside accounts. Review a network "
                     "as one case: the same people may control every account in it.", nets)])


SPEC = ReviewSpec(
    id="gip_correlation", title="GIP In ↔ Out Corr", icon="🔗", category="Payments & interbank",
    summary="Inward and outward GIP together, joined on our account",
    status="live", version=1,
    source_description="GIP inward and outward files",
    inputs=[{"key": "inward", "label": "GIP inward files (CSV/TXT or Excel)", "loader": load_gip_channel},
            {"key": "outward", "label": "GIP outward files (CSV/TXT or Excel)", "loader": load_gip_channel}],
    file_types=["csv", "txt", "xlsx", "xls", "xlsb"],
    loader=load_gip_channel, analyse=analyse, thresholds=T,
    entity_col=A, entity_label="our account", time_col="txn_time", amount_col="amount",
    search_cols=[A, X, "reference", "fi_name"], search_label="Search account, outside account, reference or institution",
    checks_doc=[
        "Upload the same period's inward and outward files. Approved + System defect count as money that moved.",
        "**Pass-through:** most of the money received leaves again within 24 hours; **fast pass-through** and "
        "**same money out as in** show the individual pairs.",
        "**Round trip:** money comes from an outside account and goes back to it. **Loop:** our customer A pays an "
        "outsider who pays our customer B.",
        "**Collector and distributor:** many senders in, many beneficiaries out. **Bank in, wallet out:** cash-out "
        "through mobile money.",
        "**Networks:** our accounts tied together through shared outside accounts (fintechs and aggregators excluded "
        "because they connect everyone).",
        "**Machine learning:** an Isolation Forest scores each account's combined in/out profile.",
        "Every flag is a lead for review, not a finding.",
    ],
)
