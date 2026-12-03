"""
Ghana Card — LIVE (Suspense GL).

CR leg  customer -> suspense     'AUTHORIZE GC PAYMENT 233245837637 AMT GHS30 39 CHARGE 0'  ref USSDWL202611306846446ICSJ
DR leg  suspense -> collection   'GH CARD23324583763730001 CHARGE 0'                         ref 101038USSDWL202611306846446ICSJ
The DR reference carries a numeric prefix (101038); it is removed before matching.
Proposal key from the narratives: the phone number (233XXXXXXXXX) + amount.
Matching, proposals and checks are in core/suspense.py; this file only describes the GL.
"""
from core.review import ReviewSpec
from core.suspense import T, SuspenseCfg, checks_doc, make_analyse, make_loader, phone_key

CFG = SuspenseCfg(
    ref_label="USSD reference",
    strip_digit_prefix=True,
    ref_narrative_rx=[r"(USSD[A-Z]{0,4}\d{8,}[A-Z0-9]*)"],
    key_col="PHONE_NUMBER", key_label="phone number",
    key_cr=phone_key, key_dr=phone_key,
    narrative_amount_rx=r"AMT\s*GHS\s*([\d,]+(?:\.\d+)?)",
    cr_meaning="Customer debited for the Ghana Card payment, not passed on from suspense: money sitting in suspense",
    dr_meaning="Paid out of suspense with no customer debit: possible loss",
    destination_label="Ghana Card collection account",
)

SPEC = ReviewSpec(
    id="ghana_card", title="Ghana Card", icon="🪪", category="Suspense GL",
    summary="Recon on Ghana Card payments through suspense",
    status="live", version=2,
    source_description="Ghana Card suspense extracts ('|' or tab separated, no header). Select one or more.",
    file_types=["txt", "csv", "dat", "tsv"],
    loader=make_loader(CFG), analyse=make_analyse(CFG), thresholds=T,
    entity_col="REF", entity_label="USSD reference", time_col="TXN_TIME", amount_col="AMOUNT",
    search_cols=["REFERENCE_AS_POSTED", "FT_REFERENCE", "PHONE_NUMBER", "FUNDING_ACCOUNT", "NARRATIVE"],
    search_label="Search USSD reference, FT reference, phone number, customer account, narrative",
    badge_label="Reconciliation",
    flagged_title="Open items",
    flagged_caption="CR and DR legs with no partner after matching and proposals. CR WITHOUT DR = customer debited "
                    "but not paid on; DR WITHOUT CR = paid out of suspense without a customer debit.",
    drill_label="Reference drill-down",
    checks_doc=checks_doc(CFG, ["**Narrative amount:** the amount in 'AMT GHS30' on the CR narrative must equal the "
                                "posted amount."]),
)
