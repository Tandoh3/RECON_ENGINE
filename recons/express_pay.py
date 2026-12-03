"""
Express Pay — LIVE (Suspense GL).

CR leg  customer -> suspense   'Airtime Purchase For 233553219285'           ref USSD202611291795910687XECMAD
DR leg  suspense -> provider   '9489621807510MTN PREPAID TO 233553219285'    ref MTN-USSD202611291795910687XECMAD
The prefix before the dash (MTN-, EXP-, HUB-…) is the processing institution: it is removed before matching
and reported as PROCESSING_INSTITUTION. A numeric prefix (e.g. 101024OBBP82886) is removed too.
Proposal key from the narratives: the phone number after FOR / TO + amount.
Matching, proposals and checks are in core/suspense.py; this file only describes the GL.
"""
import polars as pl

from core.review import ReviewSpec
from core.suspense import T, SuspenseCfg, checks_doc, make_analyse, make_loader


def phone_after_for_to(nar: pl.Expr) -> pl.Expr:
    """The number after FOR / TO in the narrative, as 233XXXXXXXXX (0XXXXXXXXX is converted)."""
    n = nar.str.extract(r"\b(?:FOR|TO)\s+\+?(\d{9,12})\b", 1)
    return (pl.when(n.str.len_chars() == 10).then(pl.lit("233") + n.str.slice(1))
              .when(n.str.len_chars() == 9).then(pl.lit("233") + n)
              .otherwise(n))


CFG = SuspenseCfg(
    ref_label="USSD reference",
    institution_prefix=True,
    strip_digit_prefix=True,
    key_col="PHONE_NUMBER", key_label="phone number",
    key_cr=phone_after_for_to, key_dr=phone_after_for_to,
    cr_meaning="Customer debited for airtime, data or a bill, not paid on to the processing institution: "
               "money sitting in suspense",
    dr_meaning="Paid to the processing institution with no customer debit: possible loss",
    destination_label="processing institution (MTN, EXP, HUB…)",
)

SPEC = ReviewSpec(
    id="express_pay", title="Express Pay", icon="📶", category="Suspense GL",
    summary="Express Pay suspense: every CR (customer debited) must have a DR (paid to the processing "
            "institution) with the same reference and amount. The MTN-/EXP-/HUB- prefix is set aside as the "
            "processing institution before matching.",
    status="live", version=1, badge_label="Reconciliation",
    source_description="Express Pay suspense extracts ('|' or tab separated, no header). Select one or more.",
    file_types=["txt", "csv", "dat", "tsv", "xlsx", "xls"],
    loader=make_loader(CFG), analyse=make_analyse(CFG), thresholds=T,
    entity_col="REF", entity_label="reference", time_col="TXN_TIME", amount_col="AMOUNT",
    search_cols=["REFERENCE_AS_POSTED", "FT_REFERENCE", "PHONE_NUMBER", "PROCESSING_INSTITUTION", "NARRATIVE"],
    search_label="Search reference, FT reference, phone number, institution, narrative",
    flagged_title="Open items",
    flagged_caption="CR and DR legs with no partner after matching and proposals. CR WITHOUT DR = customer debited "
                    "but not paid on; DR WITHOUT CR = paid to the institution without a customer debit.",
    drill_label="Reference drill-down",
    checks_doc=checks_doc(CFG),
)
