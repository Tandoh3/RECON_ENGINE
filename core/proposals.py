"""
Proposed matches for likely data-capture errors.

T24 references are typed in by hand, so a T24 posting and its counterparty
record can fail to match only because the reference was mistyped. This
module pairs unmatched items from the two sides when everything except the
reference agrees, for a recon officer to confirm or reject.

Pool:      unmatched T24 rows (MISSING_IN_<B>, <A>_NO_REFERENCE)
           unmatched counterparty rows (MISSING_IN_<A>, <B>_NO_REFERENCE)
Must agree: amount (exactly, using the spec's fee rule), currency,
           and dates within `window_days`.
Confidence: HIGH   reference differs by 1 digit (changed, missing, extra or two swapped)
            MEDIUM reference differs by 2 digits
            LOW    references unrelated or missing, but this is the only
                   candidate on both sides for that amount and date window
Each row is used in at most one proposal (best confidence first).
"""
from __future__ import annotations

import polars as pl

CONF_RANK = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}


# ------------------------------------------------------------------ reference comparison
def _osa_distance(a: str, b: str) -> int:
    """Edit distance counting a swap of two neighbouring digits as one edit."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def describe_ref_difference(a, b) -> tuple:
    """(distance or None, plain-language description)."""
    if a is None or b is None or a == "" or b == "":
        side = "T24" if not a else "counterparty"
        return None, f"no reference on the {side} side"
    a, b = str(a), str(b)
    dist = _osa_distance(a, b)
    if dist == 0:
        return 0, "same reference"
    if len(a) == len(b):
        diffs = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diffs) == 2 and diffs[1] == diffs[0] + 1 and a[diffs[0]] == b[diffs[1]] \
                and a[diffs[1]] == b[diffs[0]]:
            return dist, f"digits {diffs[0] + 1} and {diffs[1] + 1} swapped"
        if len(diffs) == 1:
            k = diffs[0]
            return dist, f"digit {k + 1} differs ({a[k]} vs {b[k]})"
        return dist, f"{len(diffs)} digits differ"
    if dist == 1:
        return dist, "one digit missing" if len(a) < len(b) else "one extra digit"
    return dist, f"{dist} edits apart (length {len(a)} vs {len(b)})"


# ------------------------------------------------------------------ proposals
def propose_matches(spec, unrec: pl.DataFrame, window_days: int = 3):
    """Returns (proposals, used_row_ids). `unrec` must carry a `_ROW` id column."""
    A, B, sa, sb = spec.a.label, spec.b.label, spec.a, spec.b
    a_pool = unrec.filter(pl.col("RECON_STATUS").is_in([f"MISSING_IN_{B}", f"{A}_NO_REFERENCE"]))
    b_pool = unrec.filter(pl.col("RECON_STATUS").is_in([f"MISSING_IN_{A}", f"{B}_NO_REFERENCE"]))
    empty = pl.DataFrame()
    if not a_pool.height or not b_pool.height:
        return empty, set()

    def ccy(df, s, label):
        return (pl.col(f"{label}_{s.currency}").cast(pl.String).str.strip_chars().str.to_uppercase()
                if s.currency and f"{label}_{s.currency}" in df.columns else pl.lit(None, pl.String))

    def dt(df, s, label):
        return s.date(df, f"{label}_") if s.date else pl.lit(None, pl.Datetime)

    a = a_pool.select(
        _ROW_A=pl.col("_ROW"),
        A_REF=pl.col(f"{A}_{sa.key}").cast(pl.String),
        A_CENTS=(pl.col(f"{A}_AMT") * 100).round(0).cast(pl.Int64, strict=False),
        A_CCY=ccy(a_pool, sa, A),
        A_DT=dt(a_pool, sa, A),
        A_PK=(pl.col(f"{A}_{spec.proposal_key[0]}").cast(pl.String)
              if getattr(spec, "proposal_key", None) else pl.lit(None, pl.String)),
    ).filter(pl.col("A_CENTS").is_not_null())

    b_cols = dict(
        _ROW_B=pl.col("_ROW"),
        B_REF=pl.col(f"{B}_{sb.key}").cast(pl.String),
        B_CCY=ccy(b_pool, sb, B),
        B_DT=dt(b_pool, sb, B),
        B_PK=(pl.col(f"{B}_{spec.proposal_key[1]}").cast(pl.String)
              if getattr(spec, "proposal_key", None) else pl.lit(None, pl.String)),
    )
    amt_b = pl.col(f"{B}_AMT")
    fee_b = pl.col(f"{B}_FEE_AMT").fill_null(0.0) if sb.fee else pl.lit(0.0)
    # which counterparty amount the T24 amount should equal, per the spec's fee rule
    bases = [("amount + fee" if sb.fee else "amount", amt_b + fee_b, 2)]
    if sb.fee:
        if spec.fee_mode == "optional":
            bases.append(("amount", amt_b, 2))
            if -1 in getattr(spec, "fee_directions", (1,)):
                bases.append(("amount - fee", amt_b - fee_b, 2))
        else:
            bases.append(("amount only (fee not posted)", amt_b, 1))   # weaker evidence
    b = pl.concat([
        b_pool.select(**b_cols,
                      B_CENTS=(expr * 100).round(0).cast(pl.Int64, strict=False),
                      AMOUNT_BASIS=pl.when(fee_b == 0).then(pl.lit("amount")).otherwise(pl.lit(name)),
                      _BASIS_RANK=pl.lit(rank))
        for name, expr, rank in bases
    ]).filter(pl.col("B_CENTS").is_not_null())

    if getattr(spec, "charges_included", False):
        # the B amount includes the charges: B must cover A, and the charge must be plausible (<= 5% + 1 pesewa)
        b = b_pool.select(**b_cols, B_CENTS=(amt_b * 100).round(0).cast(pl.Int64, strict=False),
                          AMOUNT_BASIS=pl.lit(f"{B} amount = {A} amount + charges"), _BASIS_RANK=pl.lit(2)) \
                  .filter(pl.col("B_CENTS").is_not_null())
        if a.height * b.height > 4_000_000:          # too many open items to compare every pair
            return empty, set()
        cand = (a.join(b, how="cross")
                 .filter((pl.col("B_CENTS") >= pl.col("A_CENTS"))
                         & ((pl.col("B_CENTS") - pl.col("A_CENTS")) <= (pl.col("B_CENTS") * 0.05).round(0) + 1)))
        rows = cand.select("A_REF", "B_REF").rows()
        near = [(x is not None and y is not None and describe_ref_difference(x, y)[0] <= 2) for x, y in rows]
        cand = cand.filter(pl.Series(near, dtype=pl.Boolean) | (pl.col("A_PK").is_not_null()
                                                                & (pl.col("A_PK") == pl.col("B_PK"))))
    else:
        cand = a.join(b, left_on="A_CENTS", right_on="B_CENTS", how="inner")
    cand = cand.with_columns(
        DAYS_APART=((pl.col("A_DT") - pl.col("B_DT")).dt.total_hours().abs() / 24).round(1))
    cand = cand.filter(
        (pl.col("DAYS_APART").is_null() | (pl.col("DAYS_APART") <= window_days))
        & (pl.col("A_CCY").is_null() | pl.col("B_CCY").is_null() | (pl.col("A_CCY") == pl.col("B_CCY")))
        & (pl.col("A_REF").fill_null("") != pl.col("B_REF").fill_null("~"))   # identical refs already handled
    )
    if not cand.height:
        return empty, set()
    # keep the best amount basis per pair
    cand = cand.sort("_BASIS_RANK", descending=True).unique(["_ROW_A", "_ROW_B"], keep="first")

    # reference similarity
    rows = cand.select("A_REF", "B_REF").rows()
    diffs = [describe_ref_difference(x, y) for x, y in rows]
    cand = cand.with_columns(
        REF_DISTANCE=pl.Series([d for d, _ in diffs], dtype=pl.Int64),
        REF_DIFFERENCE=pl.Series([t for _, t in diffs], dtype=pl.String),
    )
    n_for_a = pl.len().over("_ROW_A")
    n_for_b = pl.len().over("_ROW_B")
    cand = cand.with_columns(
        SAME_KEY=(pl.col("A_PK").is_not_null() & (pl.col("A_PK") == pl.col("B_PK"))).fill_null(False),
    )
    cand = cand.with_columns(
        CONFIDENCE=pl.when(pl.col("SAME_KEY") | (pl.col("REF_DISTANCE") == 1)).then(pl.lit("HIGH"))
                     .when(pl.col("REF_DISTANCE") == 2).then(pl.lit("MEDIUM"))
                     .when((n_for_a == 1) & (n_for_b == 1)).then(pl.lit("LOW"))
                     .otherwise(None),
    ).filter(pl.col("CONFIDENCE").is_not_null())
    # "fee not posted" basis lowers confidence by one level
    cand = cand.with_columns(
        CONFIDENCE=pl.when(pl.col("_BASIS_RANK") == 1)
                     .then(pl.col("CONFIDENCE").replace({"HIGH": "MEDIUM", "MEDIUM": "LOW"}))
                     .otherwise(pl.col("CONFIDENCE")),
    )

    # one-to-one: best confidence, then closest dates
    cand = cand.with_columns(_RANK=pl.col("CONFIDENCE").replace_strict(CONF_RANK)) \
               .sort(["_RANK", "_BASIS_RANK", "DAYS_APART"], descending=[True, True, False],
                     nulls_last=True)
    used_a, used_b, keep = set(), set(), []
    for i, (ra, rb) in enumerate(cand.select("_ROW_A", "_ROW_B").rows()):
        if ra in used_a or rb in used_b:
            continue
        used_a.add(ra); used_b.add(rb); keep.append(i)
    picked = cand[keep]

    reason = pl.concat_str([
        pl.lit("Amount matches ("), pl.col("AMOUNT_BASIS"), pl.lit("); reference: "),
        pl.col("REF_DIFFERENCE"),
        pl.when(pl.col("SAME_KEY")).then(pl.lit(f"; same {spec.proposal_key[2]}" if getattr(spec, "proposal_key", None)
                                                else "")).otherwise(pl.lit("")),
        pl.when(pl.col("DAYS_APART").is_not_null())
          .then(pl.format("; {} day(s) apart", pl.col("DAYS_APART"))).otherwise(pl.lit("")),
    ])
    picked = picked.with_columns(REASON=reason).with_row_index("PROPOSAL_ID", offset=1)

    # attach the full row from each side
    a_full = unrec.select(["_ROW"] + [c for c in unrec.columns if c.startswith(f"{A}_")]) \
                  .rename({"_ROW": "_ROW_A"})
    b_full = unrec.select(["_ROW"] + [c for c in unrec.columns if c.startswith(f"{B}_")]) \
                  .rename({"_ROW": "_ROW_B"})
    a_status = unrec.select(_ROW_A=pl.col("_ROW"), **{f"{A}_RECON_STATUS": pl.col("RECON_STATUS")})
    b_status = unrec.select(_ROW_B=pl.col("_ROW"), **{f"{B}_RECON_STATUS": pl.col("RECON_STATUS")})
    head = picked.select("PROPOSAL_ID", "CONFIDENCE", "REASON", "REF_DIFFERENCE", "AMOUNT_BASIS",
                         "DAYS_APART", pl.col("A_REF").alias(f"{A}_MATCH_REF"),
                         pl.col("B_REF").alias(f"{B}_MATCH_REF"), "_ROW_A", "_ROW_B")
    out = (head
           .join(a_status, on="_ROW_A", how="left").join(b_status, on="_ROW_B", how="left")
           .join(a_full, on="_ROW_A", how="left").join(b_full, on="_ROW_B", how="left")
           .with_columns(OFFICER_DECISION=pl.lit(""),     # Accept / Reject
                         OFFICER_COMMENT=pl.lit(""))
           .with_columns(_R=pl.col("CONFIDENCE").replace_strict(CONF_RANK))
           .sort(["_R", "PROPOSAL_ID"], descending=[True, False])
           .drop("_R", "_ROW_A", "_ROW_B"))
    return out, used_a | used_b


def split_unreconciled(spec, unrec: pl.DataFrame, window_days: int = 3):
    """Split unreconciled rows into three non-overlapping sets:
    proposals   pairs that look like data-capture errors (to investigate)
    missing     on one side only, with no possible match (trace manually)
    other       found on both sides but disagreeing, or with no reference
    """
    A, B = spec.a.label, spec.b.label
    unrec = unrec.with_row_index("_ROW")
    proposals, used = propose_matches(spec, unrec, window_days)
    rest = unrec.filter(~pl.col("_ROW").is_in(list(used)))
    missing_statuses = [f"MISSING_IN_{B}", f"MISSING_IN_{A}"]
    missing = rest.filter(pl.col("RECON_STATUS").is_in(missing_statuses)).drop("_ROW")
    other = rest.filter(~pl.col("RECON_STATUS").is_in(missing_statuses)).drop("_ROW")
    return proposals, missing, other
