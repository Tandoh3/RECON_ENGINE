"""
CalFee Collections — LIVE (Suspense GL).

Fee collections (school fees, invoices, Ghana Card, admission vouchers…) pass through suspense 1400004576359:
CR leg  payer -> suspense         '21019549---ACADEMIC-FEES---BERNICE-MAWUKOENYA-GADRI----FOR-KNUST-FEES'
DR leg  suspense -> beneficiary   '21019549 - ACADEMIC FEES - BERNICE MAWUKOENYA GADRI -  FOR KNUST FEES'
Both legs carry the same reference (20261201TEJLIKF1JFAO). The two narratives are written differently, so the
proposal key is the payer's ID / invoice / phone number in the narrative, or else the payer's name.
Matching, proposals and checks are in core/suspense.py; this file only describes the GL.
"""
import re

import polars as pl

from core.review import ReviewSpec
from core.suspense import T, SuspenseCfg, checks_doc, make_analyse, make_loader

GENERIC = {"FOR", "FEE", "FEES", "PAYMENT", "ACADEMIC", "CHARGE", "GH", "CARD", "REGULAR", "FIRST", "FIR",
           "ISSUANCE", "REPLACEMENT", "INVOICE", "ADMISSION", "E", "VOU", "CDP", "KNUST", "THE", "AND", "OF",
           "LIMITED", "LTD", "VENTURES", "JR"}


def _payer_key(nar):
    """First ID-like token (8+ digits, or 6+ letters-and-digits: 21019549, 0550203292, GS20210157, invoice
    numbers), else the first two name words. Amounts (20000, 200.00) are never used. Separators (---, -, spaces) are ignored, so both legs give the same key."""
    if not nar:
        return None
    t = re.sub(r"\bCHARGE\s+\d+\s*$", "", nar.upper())
    words = [w for w in re.split(r"[\s\-]+", t) if w]
    for w in words:
        w = w.strip(".,")
        if (w.isdigit() and len(w) >= 8) or (len(w) >= 6 and re.search(r"\d", w) and re.search(r"[A-Z]", w)):
            return w                       # 21019549, 0550203292, 261117192417517, GS20210157
    names = [w for w in words if w.isalpha() and len(w) >= 3 and w not in GENERIC]
    return " ".join(names[:2]) or None


def payer_key(nar: pl.Expr) -> pl.Expr:
    return nar.map_elements(_payer_key, return_dtype=pl.String)


CFG = SuspenseCfg(
    ref_label="reference",
    ref_starts_with_date=True,       # 20261117WQMM… -> open items are aged from 17 Nov, not the booking date
    key_col="PAYER_KEY", key_label="payer ID / name",
    key_cr=payer_key, key_dr=payer_key,
    cr_meaning="Payer debited (fee collected into suspense), not paid on to the beneficiary: money sitting in suspense",
    dr_meaning="Paid to the beneficiary from suspense with no matching collection: possible loss",
    destination_label="beneficiary account (school, NIA, institution…)",
)

SPEC = ReviewSpec(
    id="calfee_collections", title="CalFee Collections", icon="🏫", category="Suspense GL",
    summary="Fee collections through suspense (school fees, invoices, Ghana Card, vouchers): every CR (fee "
            "collected) must have a DR (paid to the beneficiary) with the same reference and amount.",
    status="live", version=1, badge_label="Reconciliation",
    source_description="CalFee collections suspense extracts ('|' or tab separated, no header). Select one or more.",
    file_types=["txt", "csv", "dat", "tsv", "xlsx", "xls"],
    loader=make_loader(CFG), analyse=make_analyse(CFG), thresholds=T,
    entity_col="REF", entity_label="reference", time_col="TXN_TIME", amount_col="AMOUNT",
    search_cols=["REFERENCE_AS_POSTED", "FT_REFERENCE", "PAYER_KEY", "FUNDING_ACCOUNT", "DESTINATION_ACCOUNT",
                 "NARRATIVE"],
    search_label="Search reference, FT reference, payer ID or name, account, narrative",
    flagged_title="Open items",
    flagged_caption="CR and DR legs with no partner after matching and proposals. CR WITHOUT DR = fee collected but "
                    "not paid on; DR WITHOUT CR = paid to the beneficiary without a collection.",
    drill_label="Reference drill-down",
    checks_doc=checks_doc(CFG),
)
