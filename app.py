"""
Reconciliation Engine: one front end, one page per reconciliation.

Run:  streamlit run app.py
"""
import streamlit as st

from core.ui import render, render_home
from recons import SPECS

st.set_page_config(page_title="Reconciliation Engine", page_icon="🏦", layout="wide")


def _recon_page(spec):
    def page():
        render(spec, home)
    page.__name__ = f"page_{spec.id}"
    # the sidebar accepts only real emoji; a text symbol such as the cedi sign ₵ shows on the
    # tile and page heading, and the sidebar falls back to a coin icon
    try:
        from streamlit.string_util import validate_icon_or_emoji
        icon = validate_icon_or_emoji(spec.icon)
    except Exception:
        icon = ":material/payments:"
    return st.Page(page, title=spec.title, icon=icon, url_path=spec.id)


def _home():
    render_home(SPECS, recon_pages)


home = st.Page(_home, title="Home", icon="🏠", default=True)
recon_pages = {s.id: _recon_page(s) for s in SPECS}

# sidebar groups: Home, then one section per category
nav = {"": [home]}
for spec in SPECS:
    nav.setdefault(spec.category, []).append(recon_pages[spec.id])

st.navigation(nav).run()
