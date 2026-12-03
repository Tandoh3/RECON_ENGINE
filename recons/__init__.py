"""Registry of widgets (reconciliations and reviews) shown on the engine home page.
Add a new widget by creating recons/<id>.py with a SPEC and listing it here."""
from recons import (at_ova, bog_recon, calfee_collections, express_pay, calpay_momo, calsave_pull, calsave_push, calsave_recurring, atm, branch_cash, card_scheme, ecommerce, general_recon, ghana_card, gip, gip_correlation,
                    gip_inward_review, gip_outward_review, gip_review, mtn_inward_review, mtn_outward_review, mtn_ova, nostro, pos, prepaid_deposits, suspense_gl, telecel_ova)

RECON_MODULES = [
    mtn_ova, calsave_recurring, calsave_push, calsave_pull, calpay_momo, mtn_inward_review, mtn_outward_review, telecel_ova, at_ova,          # Mobile money (OVA)
    atm, pos, ecommerce, card_scheme,      # Cards & channels
    gip_review, gip_inward_review, gip_outward_review, gip_correlation, gip, bog_recon, nostro,   # Payments & interbank
    general_recon, branch_cash,            # Branch & GL
    prepaid_deposits, ghana_card, express_pay, calfee_collections, suspense_gl,   # Suspense GL
]
SPECS = [m.SPEC for m in RECON_MODULES]
