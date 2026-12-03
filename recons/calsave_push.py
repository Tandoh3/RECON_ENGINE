"""
Calsave Push vs MTN OVA — LIVE.

T24  DEP-<MTN Id>-<phone>, reference field = MTN Id      MTN  customer MSISDN -> Calsave push wallet
Loaders are shared in recons/calsave_family.py; matching, fee handling and proposals are the engine's
(same as Branch MTN OVA).
"""
import polars as pl

from core.engine import ReconSpec, Source
from recons.calsave_family import mtn_date, mtn_loader, t24_date, t24_loader

SPEC = ReconSpec(
    id="calsave_push",
    title="Calsave Push",
    icon="⏫",
    category="Mobile money (OVA)",
    summary="Calsave push deposits: T24 suspense postings vs the MTN OVA, by MTN Id, with the bank's income on each match.",
    status="live",
    version=2,
    charges_included=True,        # MTN Amount includes the charges: match on the reference alone
    fee_mode="optional",
    proposal_key=("PHONE_NUMBER", "PHONE_NUMBER", "phone number"),
    a=Source(label="T24", description="T24 Calsave push suspense extract ('|' or tab separated, no header)",
             multiple=True, file_types=["txt", "csv", "dat", "tsv"],
             loader=t24_loader('^\\d{8,15}$', ['DEP-(\\d{8,15})']),
             key="MATCH_REF", amount="AMOUNT", currency="CURRENCY", date=t24_date, branch="BRANCH"),
    b=Source(label="MTN", description="MTN portal statements for the Calsave push wallet (select all files)",
             multiple=True, file_types=["csv", "txt", "xlsx", "xls"],
             loader=mtn_loader(lambda df: pl.col("ID")),
             key="MATCH_REF", amount="AMOUNT", currency="CURRENCY", date=mtn_date,
             status="STATUS", success_statuses=("SUCCESSFUL",), fee="FEE"),
    matching_rules=[
        "T24 reference (or the number after DEP- in the narrative) is matched to the MTN `Id`.",
        "The MTN `Amount` includes the charges, so a match is on the reference alone; the amounts are "
        "expected to differ. For every match: charges = MTN Amount - T24 amount; MTN service charge = MTN fee "
        "(From / Fee or To / Fee); bank income = MTN Amount - T24 amount - MTN fee.",
        "`INCOME_CHECK` flags a loss: T24 more than the MTN Amount, or the MTN fee more than the charges.",
        "Amount signs are ignored (MTN debits are negative). The MTN status must be SUCCESSFUL.",
        "Unmatched items are proposed when the MTN Amount covers the T24 amount plus a charge of up to 5%, within "
        "3 days, and the reference is 1-2 characters off or the phone number agrees (HIGH: phone or 1 character).",
    ],
)
