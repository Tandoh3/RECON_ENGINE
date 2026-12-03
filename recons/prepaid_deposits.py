"""
Prepaid Deposits — LIVE (Suspense GL).

CR leg  customer -> suspense      'PREPAID TOPUP TO <card account> CHARGE 0'          ref PPRDJ54XLJMZ
DR leg  suspense -> prepaid card  '<stan>-<PPRD ref><hhmmss>-…-PREPAID CARD DEPOSIT'  ref PPRDJ54XLJMZ
Matching, proposals and checks are in core/suspense.py; this file only describes the GL.
"""
import polars as pl

from core.review import ReviewSpec
from core.suspense import T, SuspenseCfg, checks_doc, make_analyse, make_loader

CFG = SuspenseCfg(
    ref_label="PPRD reference",
    ref_field_rx=r"^PPRD",
    ref_narrative_rx=[r"-(PPRD[A-Z0-9]+?)\d{6}-",      # DR narrative: <stan>-<ref><hhmmss>-…
                      r"(PPRD[A-Z0-9]{8})"],
    key_col="CARD_ACCOUNT", key_label="card account",
    key_cr=lambda nar: nar.str.extract(r"TO\s+(\d{10,16})", 1),
    key_dr=lambda nar: pl.col("CREDIT_ACCOUNT"),
    cr_meaning="Customer debited, card not loaded: money sitting in suspense",
    dr_meaning="Card loaded with no customer debit: possible loss",
    destination_label="prepaid card",
)

SPEC = ReviewSpec(
    id="prepaid_deposits", title="Prepaid Deposits", icon="💳", category="Suspense GL",
    summary="Recon on Prepaid card top-ups through suspense",
    status="live", version=3,
    source_description="Prepaid deposit suspense extracts ('|' or tab separated, no header). Select one or more.",
    file_types=["txt", "csv", "dat", "tsv"],
    loader=make_loader(CFG), analyse=make_analyse(CFG), thresholds=T,
    entity_col="REF", entity_label="PPRD reference", time_col="TXN_TIME", amount_col="AMOUNT",
    search_cols=["REFERENCE_AS_POSTED", "FT_REFERENCE", "CARD_ACCOUNT", "FUNDING_ACCOUNT", "NARRATIVE"],
    search_label="Search PPRD reference, FT reference, card or customer account, narrative",
    badge_label="Reconciliation",
    flagged_title="Open items",
    flagged_caption="CR and DR legs with no partner after matching and proposals. CR WITHOUT DR = money in suspense "
                    "(customer debited, card not loaded); DR WITHOUT CR = card loaded without funding.",
    drill_label="Reference drill-down",
    checks_doc=checks_doc(CFG),
)
