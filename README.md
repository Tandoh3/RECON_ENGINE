# Reconciliation Engine

One Streamlit front end. Each reconciliation is a widget on the home page;
clicking it opens that reconciliation on its own page.

    pip install -r requirements.txt
    streamlit run app.py

## Layout
    app.py              entry point: home page + one page per widget (st.navigation)
    core/engine.py      generic engine: matching, statuses, summary, completeness, report
    core/ui.py          home grid, live recon page, planned-widget page
    core/io.py          shared file reading/cleaning helpers
    recons/__init__.py  registry: the list of widgets on the home page
    recons/mtn_ova.py   MTN MoMo OVA vs T24 (live)
    recons/*.py         planned widgets: design + implementation sketch
    recons/_template.py starting point for a new widget

## Adding or finishing a widget
1. Write the two loaders in `recons/<id>.py` (each returns `(DataFrame, [messages])`).
2. Set `status="live"` on its SPEC.
3. If it is new, add the module to `RECON_MODULES` in `recons/__init__.py`.

The engine then builds the page: uploads, matching, branch filter, completeness
check, unreconciled list and the Excel/CSV downloads.

## Widget kinds
- **Reconciliation** (`ReconSpec`, `core/engine.py`): two fixed sides, e.g. MTN OVA vs T24.
- **Review** (`ReviewSpec`, `core/review.py`): one source, analytical checks, e.g. GIP Transactions Review.
- **Tool** (`ToolSpec`, `recons/general_recon.py`): General reconciliation of any 2–10 files,
  with keys, cleaning and compared columns chosen on the page; setups save/load as JSON.
