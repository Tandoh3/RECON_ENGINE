"""
Calsave Pull vs MTN OVA — LIVE.

T24  WDL-<W ref>-<phone>-<name>-<account>, reference field = W ref\nMTN  cspull.sp -> customer MSISDN, To message '<W ref>_<FT>_Snap Save withdrawal_MTN'
Loaders are shared in recons/calsave_family.py; matching, fee handling and proposals are the engine's
(same as Branch MTN OVA).
"""
import polars as pl

from core.engine import ReconSpec, Source
from recons.calsave_family import mtn_date, mtn_loader, t24_date, t24_loader

SPEC = ReconSpec(
    id="calsave_pull",
    title="Calsave Pull",
    icon="⏬",
    category="Mobile money (OVA)",
    summary="Calsave withdrawals to MoMo: T24 suspense postings vs the MTN OVA, by the W reference and amount.",
    status="live",
    version=1,
    fee_mode="optional",          # T24 may equal Amount, Amount + fee or Amount - fee (all exact)
    fee_directions=(1, -1),
    proposal_key=("PHONE_NUMBER", "PHONE_NUMBER", "phone number"),
    a=Source(label="T24", description="T24 Calsave pull suspense extract ('|' or tab separated, no header)",
             multiple=True, file_types=["txt", "csv", "dat", "tsv"],
             loader=t24_loader('^W\\d{8,16}$', ['WDL-(W\\d{8,16})']),
             key="MATCH_REF", amount="AMOUNT", currency="CURRENCY", date=t24_date, branch="BRANCH"),
    b=Source(label="MTN", description="MTN portal statements for Calsave Pull (cspull.sp) (select all files)",
             multiple=True, file_types=["csv", "txt", "xlsx", "xls"],
             loader=mtn_loader(lambda df: pl.col("W_REF")),
             key="MATCH_REF", amount="AMOUNT", currency="CURRENCY", date=mtn_date,
             status="STATUS", success_statuses=("SUCCESSFUL",), fee="FEE"),
    matching_rules=[
        "T24 W reference (field, or after WDL- in the narrative) is matched to the W reference at the start of the MTN `To message`.",
        "Amounts must agree exactly: T24 = MTN Amount, or Amount + fee, or Amount - fee "
        "(the fee is From / Fee or To / Fee). A fee match is marked `FEE_APPLIED` with `FEE_HOW`.",
        "Amount signs are ignored (MTN debits are negative). The MTN status must be SUCCESSFUL.",
        "Unmatched items with the same amount (or amount ± fee) within 3 days are proposed: HIGH when the "
        "phone number agrees or the reference is one character off.",
    ],
)
