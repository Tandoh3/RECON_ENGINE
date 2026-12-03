"""
Template for a new reconciliation widget.

1. Copy this file to recons/<your_id>.py and fill in the two loaders.
2. Add the module to RECON_MODULES in recons/__init__.py.
3. Set status="live". The engine builds the page: uploads, matching,
   branch filter, completeness check and the Excel report.

A loader receives [(file_name, bytes), ...] and returns (polars DataFrame, [log messages]).
A date function receives (df, column_prefix) and returns a datetime expression.
"""
import polars as pl

from core.engine import ReconSpec, Source
from core.io import drop_empty_rows, parse_datetime, read_table, to_int_key


def load_a(files):
    df = pl.concat([drop_empty_rows(read_table(raw, name)) for name, raw in files])
    return df.with_columns(KEY=to_int_key("REFERENCE")), [f"{df.height:,} rows"]


def load_b(files):
    df = pl.concat([drop_empty_rows(read_table(raw, name)) for name, raw in files])
    return df.with_columns(KEY=to_int_key("ID")), [f"{df.height:,} rows"]


SPEC = ReconSpec(
    id="template", title="New recon", icon="🧩", category="Other",
    summary="One line on what is reconciled against what.",
    status="planned",
    a=Source(label="T24", description="Bank side", loader=load_a, key="KEY", amount="AMOUNT",
             currency="CURRENCY", date=lambda df, p="": parse_datetime(df, f"{p}DATE")),
    b=Source(label="OTHER", description="Counterparty side", multiple=True, loader=load_b,
             key="KEY", amount="AMOUNT", currency="CURRENCY",
             date=lambda df, p="": parse_datetime(df, f"{p}DATE")),
    matching_rules=["Describe each rule in plain language."],
)
