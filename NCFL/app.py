from __future__ import annotations

import html
import hashlib
import re
import unicodedata
from datetime import date, datetime, timedelta
from functools import lru_cache, wraps
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st

from data import LEAGUES, POSITIONS, load_all_rosters as fetch_all_rosters
from data import get_future_draft_picks as fetch_future_draft_picks
from data import get_weekly_projections as fetch_weekly_projections
from data import load_branding_data as fetch_branding_data
from data import load_published_starters as fetch_published_starters
from play import get_weekly_starters as fetch_weekly_starters


LEAGUE_NAME = "NCAA/NFL Crossover"
LEAGUE_LOGO = "https://upload.wikimedia.org/wikipedia/en/c/cf/NCAA_football_icon_logo.svg"
SILHOUETTE_PLAYER_HEADSHOT = (
    "data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 200 200%27%3E"
    "%3Crect width=%27200%27 height=%27200%27 fill=%27%23eef2f7%27/%3E"
    "%3Ccircle cx=%27100%27 cy=%2772%27 r=%2742%27 fill=%27%2305070b%27/%3E"
    "%3Cpath d=%27M30 200c4-55 30-82 70-82s66 27 70 82z%27 fill=%27%2305070b%27/%3E%3C/svg%3E"
)
PLAYER_PICTURE_LOOKUP: dict[str, str] = {}
LEAGUE_ROSTER_ORDER = [
    "Big 12",
    "B1G",
    "SEC",
    "Pac-12",
    "ACC",
    "G6",
    "MW",
    "MAC",
    "C-USA",
    "SBC",
    "American",
    "F12",
]
SUPERFLEX_CONFERENCES = {"Big 12", "B1G", "SEC", "Pac-12", "ACC", "G6"}
ACTIVE_CONFERENCE_COUNT_BY_YEAR = {2022: 3, 2023: 4, 2024: 6, 2025: 6, 2026: 12}
DYNASTY_PLAYER_VALUES_URL = "https://raw.githubusercontent.com/dynastyprocess/data/master/files/values-players.csv"
DYNASTY_PICK_VALUES_URL = "https://raw.githubusercontent.com/dynastyprocess/data/master/files/values-picks.csv"
DYNASTY_PLAYER_ALIASES = {
    "marquisebrown": "hollywoodbrown",
}
ROSTER_STATUS_ORDER = {"Starter": 0, "Bench": 1, "Taxi": 2, "Reserve": 3}
POSITION_LABELS = {
    "QB": "Quarterback",
    "RB": "Running Back",
    "WR": "Wide Receiver",
    "TE": "Tight End",
}
SCHEDULE_STATUS_COLORS = {
    "win": "#166534",
    "loss": "#991b1b",
    "tie": "#4a5a78",
    "pending": "#8a96b0",
}
# Published scores invalidate immediately (the cache key includes the CSV's
# modified time); this TTL only governs Google Sheets and Sleeper roster data.
CACHE_TTL_SECONDS = 60 * 60 * 2
# Published scores are re-read from GitHub main this often, so a nightly publish
# reaches the hosted app without a redeploy.
PUBLISHED_SCORES_REFRESH_SECONDS = 60 * 10
LIVE_WEEK_CACHE_KEY = "live_weekly_starters"
DATA_CACHE_VERSION = "week-two-published-scores-v1"
STANDINGS_CACHE_VERSION = "npl-resilient-team-lookup-v1"
NPL_SEASON = 2026
NPL_TIER_DIVISIONS = {
    1: ["Premier League"],
    2: ["Champions League"],
    3: ["National League Division 1", "National League Division 2"],
    4: [
        "Feed League Division 1",
        "Feed League Division 2",
        "Feed League Division 3",
        "Feed League Division 4",
    ],
}
NPL_PROMOTION_SLOTS = {2: 3, 3: 3}
NPL_RELEGATION_SLOTS = {1: 3, 2: 6, 3: 6}
NPL_FEEDER_AT_LARGE_PROMOTIONS = 8
NPL_DIVISION_ROMAN = {
    "National League Division 1": "National League Division I",
    "National League Division 2": "National League Division II",
    "Feed League Division 1": "Feeder League Division I",
    "Feed League Division 2": "Feeder League Division II",
    "Feed League Division 3": "Feeder League Division III",
    "Feed League Division 4": "Feeder League Division IV",
}
NPL_DIVISION_ABBREVIATIONS = {
    "Premier League": "PL",
    "Champions League": "CL",
    "National League Division 1": "NL I",
    "National League Division 2": "NL II",
    "National League Division I": "NL I",
    "National League Division II": "NL II",
    "Feed League Division 1": "FL I",
    "Feed League Division 2": "FL II",
    "Feed League Division 3": "FL III",
    "Feed League Division 4": "FL IV",
    "Feeder League Division I": "FL I",
    "Feeder League Division II": "FL II",
    "Feeder League Division III": "FL III",
    "Feeder League Division IV": "FL IV",
}


@lru_cache(maxsize=262144)
def _clean_str(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw)
    text = text.replace("\u00a0", " ").replace("\u200b", "").strip()
    text = re.sub(r"\s+", " ", text)
    if text.lower() in {"", "nan", "none"}:
        return ""
    return text


def clean_text(value: object, fallback: str = "") -> str:
    if pd.isna(value):
        return fallback
    return _clean_str(str(value)) or fallback


def year_week_mask(frame: pd.DataFrame, pairs: set) -> pd.Series:
    """Fast replacement for a row-wise apply checking (Year, Week) membership."""
    if frame.empty:
        return pd.Series(False, index=frame.index, dtype=bool)
    return pd.Series(
        [
            (year, week) in pairs
            for year, week in zip(frame["Year"].tolist(), frame["Week"].tolist())
        ],
        index=frame.index,
        dtype=bool,
    )


def esc(value: object, fallback: str = "") -> str:
    return html.escape(clean_text(value, fallback))


def img_tag(src: object, alt: object, class_name: str = "", title: object = "") -> str:
    src_text = clean_text(src)
    alt_text = clean_text(alt)
    fallback_text = alt_text or "Logo"
    classes = "logo-frame"
    if class_name:
        classes = f"{classes} {clean_text(class_name)}"
    missing_class = " logo-missing" if not src_text else ""
    title_text = clean_text(title)
    title_attr = f' title="{esc(title_text)}"' if title_text else ""
    image_html = (
        f'<img src="{esc(src_text)}" alt="{esc(alt_text)}"{title_attr} '
        'referrerpolicy="no-referrer" '
        'onerror="this.style.display=\'none\';this.parentElement.classList.add(\'logo-missing\');">'
        if src_text
        else ""
    )
    return (
        f'<span class="{esc(classes)}{missing_class}"{title_attr}>'
        f'{image_html}<span class="logo-fallback">{esc(fallback_text)}</span></span>'
    )


def loading_spinner(message: str):
    def decorator(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with st.spinner(message, show_time=True):
                return function(*args, **kwargs)

        return wrapped

    return decorator


# Per-rerun memo. app.py is re-executed on every interaction, so this dict starts
# empty each run. Helpers that are called once per game card (hundreds of times)
# use it to avoid re-hashing the same DataFrames through st.cache_data each call.
_RUN_MEMO: dict[tuple, tuple[tuple, object]] = {}


def run_memo(function):
    @wraps(function)
    def wrapped(*args):
        key = (function.__name__,) + tuple(
            ("ref", id(arg)) if isinstance(arg, (pd.DataFrame, pd.Series, dict, list))
            else ("value", arg)
            for arg in args
        )
        hit = _RUN_MEMO.get(key)
        if hit is not None:
            return hit[1]
        result = function(*args)
        # Keep references to the arguments so their ids cannot be reused this run.
        _RUN_MEMO[key] = (args, result)
        return result

    return wrapped


def first_text(values, fallback: str = "") -> str:
    for value in values:
        if value is None or (not isinstance(value, str) and pd.isna(value)):
            continue
        text = str(value).strip()
        if text.lower() not in ("", "nan", "none"):
            return text
    return fallback


def first_value(frame: pd.DataFrame, column: str, fallback: str = "") -> str:
    if frame.empty or column not in frame.columns:
        return fallback
    return first_text(frame[column].tolist(), fallback)


def match_key(value: object) -> str:
    return clean_text(value).casefold()


def player_picture_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean_text(value).casefold())


def player_picture(player: object) -> str:
    return PLAYER_PICTURE_LOOKUP.get(
        player_picture_key(player),
        SILHOUETTE_PLAYER_HEADSHOT,
    )


def player_picture_fallback() -> str:
    return f"this.onerror=null;this.src='{SILHOUETTE_PLAYER_HEADSHOT}';"


def dynasty_player_key(value: object) -> str:
    words = re.findall(r"[a-z0-9]+", clean_text(value).casefold())
    while words and words[-1] in {"jr", "sr", "ii", "iii", "iv", "v"}:
        words.pop()
    key = "".join(words)
    return DYNASTY_PLAYER_ALIASES.get(key, key)


def canonical_team_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", clean_text(value).casefold())


def official_team_resolver(schools: pd.DataFrame) -> dict[str, str]:
    resolver = {
        canonical_team_key(team): team
        for team in schools["School"].dropna().map(clean_text)
        if team
    }
    resolver.update(
        {
            "oregonst": "Oregon State",
            "oregonstate": "Oregon State",
            "fsu": "Florida State",
            "miami": "Miami (FL)",
            "smu": "Southern Methodist",
            "ecu": "East Carolina",
            "easterncarolina": "East Carolina",
            "fau": "Florida Atlantic",
            "fiu": "Florida International",
            "samhousston": "Sam Houston State",
            "samhouston": "Sam Houston State",
            "samhoustonst": "Sam Houston State",
            "southernmiss": "Southern Mississippi",
            "ulmonroe": "Louisiana Monroe",
            "ulmonroemonroe": "Louisiana Monroe",
            "ulmunroe": "Louisiana Monroe",
            "ulmunroemonroe": "Louisiana Monroe",
            "ulmonrue": "Louisiana Monroe",
            "ulmonruemonroe": "Louisiana Monroe",
            "ulm": "Louisiana Monroe",
            "tarletonstate": "Tarleton St.",
            "tarletonst": "Tarleton St.",
        }
    )
    return resolver


def official_team_name(value: object, resolver: dict[str, str]) -> str:
    text = clean_text(value)
    return resolver.get(canonical_team_key(text), text)


def inject_css() -> None:
    st.html(
        """
<style>
@import url('https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Barlow+Condensed:wght@500;600;700;800&family=Barlow:wght@400;500;600;700&family=Rajdhani:wght@600;700&display=swap');

html, body, [class*="css"] {
  font-family: 'Barlow', sans-serif;
  background-color: #f4f6fa;
  color: #1a2030;
}
.stApp { background: #f4f6fa; }
footer { visibility: hidden; }
.block-container {
  max-width: 1780px !important;
  padding-top: 1.25rem !important;
  padding-left: 2.25rem !important;
  padding-right: 2.25rem !important;
}
.app-masthead {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 24px;
  padding: 36px 0 24px;
  border-bottom: 2px solid #e2e6ef;
  width: 100%;
}
.mast-left {
  display: flex;
  align-items: center;
  gap: 20px;
}
.league-logo {
  width: 112px;
  height: 112px;
  object-fit: contain;
  filter: drop-shadow(0 4px 12px rgba(15,23,42,0.18));
}
.mast-kicker {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 15px;
  font-weight: 800;
  letter-spacing: 5px;
  text-transform: uppercase;
  color: #c8102e;
}
.mast-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 82px;
  letter-spacing: 4px;
  line-height: 0.95;
  color: #111827;
}
.season-select-wrap {
  min-width: 180px;
}
.season-select-wrap label,
.season-select-wrap div[data-testid="stWidgetLabel"],
.season-select-wrap div[data-testid="stWidgetLabel"] * {
  color: #111827 !important;
  opacity: 1 !important;
}
.mast-chip {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 17px;
  font-weight: 800;
  letter-spacing: 3px;
  text-transform: uppercase;
  color: #6b7a99;
  background: #fff;
  border: 1px solid #dde2ed;
  border-radius: 5px;
  padding: 9px 16px;
  box-shadow: 0 1px 4px rgba(0,0,0,0.06);
}
.stTabs [data-baseweb="tab-list"] {
  background: #ffffff;
  border-bottom: 2px solid #e2e6ef;
  gap: 0;
}
.stTabs [data-baseweb="tab"] {
  background: #ffffff !important;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 21px;
  font-weight: 800;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #111827 !important;
  padding: 16px 28px;
}
.stTabs [role="tab"],
.stTabs [role="tab"] * {
  color: #111827 !important;
  -webkit-text-fill-color: #111827 !important;
}
.stTabs [data-baseweb="tab"] p,
.stTabs [data-baseweb="tab"] span,
.stTabs [data-baseweb="tab"] div,
.stTabs [role="tab"] p,
.stTabs [role="tab"] span,
.stTabs [role="tab"] div {
  color: #111827 !important;
  -webkit-text-fill-color: #111827 !important;
}
.stTabs [data-baseweb="tab"] * {
  color: #111827 !important;
  -webkit-text-fill-color: #111827 !important;
}
.stTabs [data-baseweb="tab"]:hover,
.stTabs [data-baseweb="tab"]:hover * {
  color: #111827 !important;
}
.stTabs [aria-selected="true"] {
  color: #111827 !important;
  background: #ffffff !important;
  border-bottom: 2px solid #c8102e !important;
}
.stTabs [aria-selected="true"] * {
  color: #111827 !important;
}
.stTabs [data-baseweb="tab-highlight"] { display: none; }
.st-key-main-nav {
  border-bottom: 2px solid #e2e6ef;
  margin-bottom: 18px;
}
.st-key-main-nav [data-testid="stButtonGroup"] > div {
  flex-wrap: wrap;
  gap: 0;
}
.st-key-main-nav button {
  background: #ffffff !important;
  border: none !important;
  border-bottom: 2px solid transparent !important;
  border-radius: 0 !important;
  box-shadow: none !important;
  margin-bottom: -2px;
  padding: 16px 28px !important;
}
.st-key-main-nav button p {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 21px;
  font-weight: 800;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #111827 !important;
}
.st-key-main-nav button[kind="segmented_controlActive"] {
  border-bottom: 2px solid #c8102e !important;
}
@media (max-width: 760px) {
  .st-key-main-nav button { padding: 10px 12px !important; }
  .st-key-main-nav button p { font-size: 15px; letter-spacing: 1px; }
}
.stTabs [data-baseweb="tab-panel"] { padding-top: 18px; }
div[data-testid="stWidgetLabel"] p {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 16px;
  font-weight: 800;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: #111827 !important;
}
div[data-testid="stWidgetLabel"],
div[data-testid="stWidgetLabel"] *,
label[data-testid="stWidgetLabel"],
label[data-testid="stWidgetLabel"] * {
  color: #111827 !important;
  opacity: 1 !important;
}
.logo-frame {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  min-width: 44px;
  vertical-align: middle;
  border-radius: 8px;
  overflow: hidden;
  background: #ffffff;
}
.logo-frame > img {
  display: block;
  max-width: 100%;
  max-height: 100%;
  width: auto;
  height: auto;
  object-fit: contain;
}
.logo-fallback {
  display: none;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  padding: 2px;
  box-sizing: border-box;
  color: #111827;
  background: #eef2f7;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 12px;
  font-weight: 900;
  letter-spacing: 0.8px;
  text-align: center;
  text-transform: uppercase;
  line-height: 1;
}
.logo-frame.logo-missing .logo-fallback {
  display: inline-flex;
}
.brand-panel {
  background: #fff;
  border: 1px solid #e2e6ef;
  border-radius: 8px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.07);
  padding: 22px 24px;
  margin: 12px 0 18px;
}
.conf-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 22px;
  border-left: 8px solid var(--accent);
}
.conf-title-wrap {
  display: flex;
  align-items: center;
  gap: 18px;
}
.conf-logo {
  width: 84px;
  height: 84px;
  min-width: 84px;
}
.conf-logo .logo-fallback {
  font-size: 20px;
}
.conf-title-wrap .logo-fallback,
.standings-title .logo-fallback,
.draft-round-title .logo-fallback,
.league-draft-header .logo-fallback,
.history-hero .logo-fallback {
  display: none;
  letter-spacing: 0.8px;
  line-height: 1;
}
.conf-title-wrap .logo-frame.logo-missing .logo-fallback,
.standings-title .logo-frame.logo-missing .logo-fallback,
.draft-round-title .logo-frame.logo-missing .logo-fallback,
.league-draft-header .logo-frame.logo-missing .logo-fallback,
.history-hero .logo-frame.logo-missing .logo-fallback {
  display: inline-flex;
}
.conf-kicker {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 5px;
  text-transform: uppercase;
  color: #9aa5be;
}
.conf-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 58px;
  letter-spacing: 3px;
  line-height: 1;
  color: #111827;
}
.team-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 10px;
  margin: 12px 0 22px;
}
.team-tile {
  background: #fff;
  border: 1px solid #e2e6ef;
  border-top: 5px solid var(--team-color);
  border-radius: 8px;
  min-height: 90px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 12px;
  box-shadow: 0 1px 6px rgba(15,23,42,0.06);
}
.team-tile img {
  max-width: 100%;
  max-height: 54px;
  object-fit: contain;
}
.roster-section {
  margin: 22px 0 30px;
}
.position-label {
  display: flex;
  align-items: center;
  gap: 16px;
  margin-bottom: 10px;
}
.position-label span {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 44px;
  letter-spacing: 3px;
  line-height: 1;
  color: #111827;
}
.position-label div {
  flex: 1;
  height: 1px;
  background: #dde2ed;
}
.roster-scroll {
  overflow-x: auto;
  border: 1px solid #e2e6ef;
  border-radius: 8px;
  background: #fff;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
}
.roster-table {
  border-collapse: collapse;
  width: 100%;
  min-width: 0;
  table-layout: fixed;
}
.roster-table th {
  min-width: 0;
  background: #f8fafc;
  border-bottom: 2px solid #e2e6ef;
  border-right: 1px solid #e8ecf3;
  padding: 8px 5px;
  vertical-align: bottom;
}
.team-head {
  border-top: 5px solid var(--team-color);
}
.team-head img {
  max-width: 72px;
  max-height: 38px;
  object-fit: contain;
}
.roster-table td {
  border-right: 1px solid #edf0f7;
  border-bottom: 1px solid #edf0f7;
  padding: 6px 5px;
  font-family: 'Barlow', sans-serif;
  font-size: 12px;
  font-weight: 600;
  color: #1a2030;
  white-space: nowrap;
}
.roster-table tr:nth-child(even) td { background: #fbfcff; }
.team-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  color: #fff;
  background: linear-gradient(135deg, var(--team-color), var(--team-color2));
  border-radius: 10px;
  padding: 26px 30px;
  margin: 12px 0 22px;
  box-shadow: 0 12px 28px rgba(15,23,42,0.16);
}
.team-hero-wordmark {
  max-width: 340px;
  max-height: 96px;
  object-fit: contain;
  filter: drop-shadow(0 5px 12px rgba(0,0,0,0.25));
}
.team-hero-logo {
  width: 118px;
  height: 118px;
  object-fit: contain;
  filter: drop-shadow(0 5px 12px rgba(0,0,0,0.24));
}
.team-hero-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 68px;
  letter-spacing: 3px;
  line-height: 1;
}
.team-hero-sub {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 15px;
  font-weight: 800;
  letter-spacing: 4px;
  text-transform: uppercase;
  opacity: 0.85;
}
.team-hero-record {
  margin-top: 10px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 26px;
  font-weight: 800;
  letter-spacing: 1px;
  color: rgba(255,255,255,0.92);
}
.team-hero-owner {
  display: inline-flex;
  margin-top: 10px;
  border-radius: 999px;
  background: rgba(255,255,255,0.16);
  border: 1px solid rgba(255,255,255,0.28);
  color: #ffffff;
  padding: 5px 11px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 900;
  letter-spacing: 0.8px;
}
.team-roster-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 16px;
}
.position-card {
  background: #fff;
  border: 1px solid #e2e6ef;
  border-top: 5px solid var(--team-color);
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
  overflow: hidden;
}
.position-card-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  letter-spacing: 3px;
  color: #111827;
  padding: 12px 16px 6px;
  border-bottom: 1px solid #edf0f7;
}
.player-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 9px 16px;
  border-bottom: 1px solid #edf0f7;
}
.player-row:nth-child(even) { background: #fbfcff; }
.player-main {
  display: flex;
  align-items: center;
  gap: 10px;
}
.player-avatar {
  width: 34px;
  height: 34px;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  background: #f8fafc;
  border: 2px solid #e2e8f0;
  flex-shrink: 0;
}
.player-name {
  font-family: 'Barlow', sans-serif;
  font-size: 14px;
  font-weight: 700;
  color: #1a2030;
}
.player-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 700;
  color: #8a96b0;
}
.nfl-chip {
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 700;
  color: #4a5a78;
  background: #eef2f7;
  border-radius: 4px;
  padding: 2px 7px;
}
.injury-chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 22px;
  border-radius: 50%;
  background: #fee2e2;
  color: #991b1b;
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 800;
}
.league-matrix {
  min-width: 0;
  table-layout: fixed;
}
.league-matrix .player-col {
  min-width: 0;
  width: 170px;
  max-width: 170px;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
}
.league-matrix .value-col {
  min-width: 0;
  width: 58px;
  max-width: 58px;
  text-align: center;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 900;
  color: #334155;
}
.league-player {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
.league-player img {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  flex-shrink: 0;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}
.league-player span {
  overflow: hidden;
  text-overflow: ellipsis;
}
.league-matrix .taken-col {
  min-width: 0;
  width: 42px;
  text-align: center;
}
.league-matrix th {
  min-width: 0;
  padding: 6px 4px;
}
.league-matrix td {
  padding: 5px 4px;
}
.taken-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 24px;
  border-radius: 5px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 16px;
  font-weight: 800;
  color: #fff;
}
.league-matrix .conf-head .logo-frame {
  width: 58px;
  height: 42px;
  min-width: 58px;
}
.league-matrix .conf-head .logo-fallback {
  font-size: 11px;
}
.conf-head-label {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 14px;
  font-weight: 800;
  letter-spacing: 1.4px;
  text-transform: uppercase;
  color: #4a5a78;
}
.team-logo-cell {
  text-align: center;
  vertical-align: middle;
}
.team-logo-cell img {
  max-width: 28px;
  max-height: 28px;
  object-fit: contain;
}
.roster-player-cell {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
}
.roster-player-cell img {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  flex-shrink: 0;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}
.roster-player-cell span {
  overflow: hidden;
  text-overflow: ellipsis;
}
.team-roster-board {
  display: grid;
  grid-template-columns: repeat(var(--roster-card-count), minmax(0, 1fr));
  gap: 16px;
  align-items: start;
}
.team-roster-status {
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-top: 7px solid var(--team-color);
  border-radius: 10px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
  overflow: hidden;
}
.team-roster-status-title {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  background: #05070b;
  color: #ffffff;
  padding: 12px 14px 8px;
}
.team-roster-status-title span:first-child {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 34px;
  letter-spacing: 2px;
  line-height: 1;
}
.team-roster-status-title span:last-child {
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 900;
  color: #b0baca;
}
.team-roster-player {
  display: grid;
  grid-template-columns: 44px minmax(0, 1fr) auto;
  gap: 10px;
  align-items: center;
  padding: 10px 12px;
  border-bottom: 1px solid #edf0f7;
}
.team-roster-player:nth-child(even) {
  background: #fbfcff;
}
.team-roster-player img {
  width: 44px;
  height: 44px;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  background: #f8fafc;
  border: 2px solid #e2e8f0;
}
.team-roster-player img.draft-pick-roster-logo {
  border-radius: 0;
  object-fit: contain;
  object-position: center;
  border: 0;
  background: transparent;
}
.team-roster-player-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 21px;
  font-weight: 800;
  letter-spacing: 0.8px;
  text-transform: uppercase;
  color: #111827;
  line-height: 1.05;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.team-roster-player-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 4px;
}
.position-chip {
  display: inline-flex;
  border-radius: 999px;
  padding: 2px 8px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 900;
  color: #111827;
  background: #eef2f7;
}
.team-roster-empty {
  padding: 18px 14px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 800;
  color: #9aa5be;
  text-align: center;
}
.draft-capital {
  margin-top: 24px;
}
.draft-capital-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
}
.draft-pick-card {
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-top: 5px solid var(--team-color);
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
  padding: 11px 12px;
}
.draft-pick-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.draft-pick-year {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 31px;
  letter-spacing: 1.5px;
  color: #111827;
  line-height: 1;
}
.draft-pick-round {
  border-radius: 999px;
  background: #05070b;
  color: #ffffff;
  padding: 3px 8px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 900;
  text-transform: uppercase;
}
.draft-pick-origin {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
  min-width: 0;
}
.draft-pick-origin img {
  width: 36px;
  height: 36px;
  object-fit: contain;
  flex-shrink: 0;
}
.draft-pick-origin-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 16px;
  font-weight: 800;
  letter-spacing: 0.6px;
  text-transform: uppercase;
  color: #4a5a78;
  line-height: 1.05;
}
.roster-snapshot-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-left: 7px solid var(--accent);
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
  padding: 10px 14px;
  margin: 4px 0 16px;
}
.roster-snapshot-title {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 18px;
  font-weight: 800;
  letter-spacing: 1.4px;
  text-transform: uppercase;
  color: #111827;
}
.roster-snapshot-pill {
  border-radius: 999px;
  background: var(--accent);
  color: #ffffff;
  padding: 4px 10px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 900;
  text-transform: uppercase;
}
.empty-state {
  min-height: 260px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  background: #fff;
  border: 1px solid #e2e6ef;
  border-radius: 8px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.07);
  margin-top: 14px;
}
.empty-state img {
  width: 112px;
  height: 112px;
  object-fit: contain;
  margin-bottom: 18px;
}
.empty-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 58px;
  letter-spacing: 3px;
  color: #111827;
}
.empty-sub {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 15px;
  font-weight: 800;
  letter-spacing: 4px;
  text-transform: uppercase;
  color: #9aa5be;
}
.schedule-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  margin: 10px 0 18px;
}
.schedule-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(390px, 1fr));
  gap: 18px;
}
.schedule-card {
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-radius: 10px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
  overflow: hidden;
  margin-bottom: 8px;
}
.schedule-card.align-card {
  display: flex;
  flex-direction: column;
  min-height: 280px;
}
.schedule-card.bowl-game {
  border: 1px solid #d7b65d;
  border-top: 5px solid #d4a72c;
  box-shadow: 0 7px 24px rgba(111, 78, 10, 0.20);
}
.schedule-card.rivalry-game:not(.bowl-game) {
  border: 1px solid #c7d2fe;
  border-top: 5px solid #4f46e5;
  box-shadow: 0 7px 24px rgba(79, 70, 229, 0.16);
}
.schedule-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  background: #f8fafc;
  border-bottom: 1px solid #e2e6ef;
}
.schedule-card.bowl-game .schedule-card-top {
  background: #111827;
  border-bottom-color: #2b3445;
}
.schedule-card.bowl-game .week-chip {
  color: #f8e7aa;
}
.schedule-card.bowl-game .game-badge {
  color: #17120a;
  background: #f2cf68;
}
.schedule-card.rivalry-game:not(.bowl-game) .schedule-card-top {
  background: #111827;
  border-bottom-color: #2b3445;
}
.schedule-card.rivalry-game:not(.bowl-game) .week-chip {
  color: #c7d2fe;
}
.schedule-card.rivalry-game:not(.bowl-game) .game-badge {
  background: #c7d2fe;
  color: #111827;
}
.bowl-banner {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 13px;
  min-height: 78px;
  padding: 10px 14px;
  color: #ffffff;
  background: #05070b;
  border-bottom: 1px solid #303849;
  text-align: left;
}
.bowl-banner img {
  width: 72px;
  height: 58px;
  padding: 4px;
  object-fit: contain;
  border-radius: 6px;
  background: #ffffff;
}
.bowl-kicker {
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #f2cf68;
}
.bowl-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 25px;
  font-weight: 800;
  line-height: 1.05;
  letter-spacing: 0;
  text-transform: uppercase;
}
.rivalry-banner {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 68px;
  padding: 12px 16px;
  overflow: hidden;
  color: #ffffff;
  background:
    radial-gradient(circle at top left, rgba(242,207,104,0.30), transparent 34%),
    linear-gradient(135deg, #111827, #312e81 55%, #4c1d95);
  border-bottom: 1px solid rgba(255,255,255,0.18);
  text-align: center;
}
.rivalry-banner::before,
.rivalry-banner::after {
  content: "";
  position: absolute;
  width: 82px;
  height: 2px;
  background: #f2cf68;
  opacity: 0.75;
}
.rivalry-banner::before { left: 18px; }
.rivalry-banner::after { right: 18px; }
.rivalry-kicker {
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 900;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #f2cf68;
}
.rivalry-name {
  margin-top: 2px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 25px;
  font-weight: 900;
  line-height: 1;
  letter-spacing: 1.2px;
  text-transform: uppercase;
}
.rivalry-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  border-radius: 999px;
  padding: 3px 10px 4px;
  background: #eef2ff;
  border: 1px solid #c7d2fe;
  color: #312e81;
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 900;
  letter-spacing: 1.1px;
  text-transform: uppercase;
  white-space: nowrap;
}
.schedule-rivalry-note {
  padding: 8px 14px;
  background: #fff7ed;
  border-bottom: 1px solid #fed7aa;
  text-align: center;
}
.schedule-event-placeholder {
  height: 68px;
  background: #fbfcff;
  border-bottom: 1px solid #edf0f7;
}
.week-chip {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #4a5a78;
}
.game-badge {
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 800;
  letter-spacing: 1.2px;
  color: #fff;
  background: #1a2030;
  border-radius: 4px;
  padding: 2px 8px;
  max-width: 58%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.matchup-row {
  display: grid;
  grid-template-columns: 1fr 76px;
  align-items: center;
  gap: 12px;
  padding: 13px 14px;
  border-bottom: 1px solid #edf0f7;
  border-left: 6px solid var(--team-color);
}
.schedule-card.align-card .matchup-row {
  min-height: 76px;
}
.matchup-row:last-child { border-bottom: none; }
.matchup-row.winner { background: linear-gradient(90deg, rgba(22,101,52,0.08), #fff 45%); }
.matchup-row.loser { opacity: 0.74; }
.matchup-team {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.matchup-team > div {
  min-width: 0;
}
.matchup-team img {
  width: 44px;
  height: 44px;
  object-fit: contain;
  flex-shrink: 0;
}
.matchup-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 21px;
  font-weight: 800;
  letter-spacing: 1.1px;
  text-transform: uppercase;
  color: #1a2030;
  line-height: 1.05;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.matchup-conf {
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 700;
  color: #8a96b0;
  margin-top: 2px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.score-box {
  justify-self: end;
  min-width: 58px;
  border-radius: 8px;
  background: #f1f5f9;
  color: #1a2030;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 38px;
  letter-spacing: 1px;
  line-height: 1;
  text-align: center;
  padding: 9px 10px 6px;
}
.score-box.win { background: #dcfce7; color: #166534; }
.score-box.loss { background: #fee2e2; color: #991b1b; }
.score-box.tie { background: #e2e8f0; color: #4a5a78; }
.schedule-notes {
  padding: 10px 14px 12px;
  font-family: 'Barlow', sans-serif;
  font-size: 13px;
  font-weight: 600;
  color: #64748b;
  background: #fbfcff;
}
.schedule-card.align-card .schedule-notes {
  min-height: 42px;
}
.schedule-notes-empty {
  color: transparent;
}
.schedule-card-divider {
  height: 1px;
  background: #dde2ed;
  margin: 2px 0 18px;
}
div[data-testid="stDialog"] {
  width: 95vw !important;
  max-width: 95vw !important;
}
div[data-testid="stDialog"] > div {
  width: 95vw !important;
  max-width: 95vw !important;
}
div[data-testid="stButton"] button {
  background: #05070b !important;
  color: #ffffff !important;
  border: 1px solid #05070b !important;
  border-radius: 4px !important;
  font-family: 'Barlow Condensed', sans-serif !important;
  font-size: 15px !important;
  font-weight: 800 !important;
  letter-spacing: 1.8px !important;
  text-transform: uppercase !important;
}
.st-key-live_week_refresh button {
  min-height: 58px !important;
  background: linear-gradient(180deg, #e31b23 0%, #b50920 100%) !important;
  border: 2px solid #8e0719 !important;
  border-radius: 8px !important;
  box-shadow: 0 7px 0 #760514, 0 11px 24px rgba(181, 9, 32, 0.28) !important;
  font-size: 20px !important;
  letter-spacing: 2.2px !important;
}
.st-key-live_week_refresh button:hover {
  background: linear-gradient(180deg, #f52a32 0%, #c8102e 100%) !important;
  border-color: #760514 !important;
  transform: translateY(-1px);
}
.st-key-live_week_refresh button:active {
  box-shadow: 0 3px 0 #760514, 0 6px 14px rgba(181, 9, 32, 0.24) !important;
  transform: translateY(4px);
}
.boxscore-matchup-card {
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-radius: 14px;
  box-shadow: 0 8px 30px rgba(15,23,42,0.13);
  overflow: hidden;
  margin-bottom: 18px;
}
.boxscore-bowl-masthead {
  position: relative;
  display: grid;
  grid-template-columns: 132px minmax(0, 1fr) 132px;
  align-items: center;
  min-height: 142px;
  margin: 2px 0 18px;
  padding: 18px 28px;
  overflow: hidden;
  color: #ffffff;
  background: #05070b;
  border: 1px solid #d7b65d;
  border-top: 7px solid #f2cf68;
  border-bottom: 7px solid #f2cf68;
  border-radius: 12px;
  box-shadow: 0 9px 32px rgba(111, 78, 10, 0.28);
}
.boxscore-bowl-logo {
  width: 116px;
  height: 94px;
  padding: 8px;
  object-fit: contain;
  justify-self: center;
  border-radius: 8px;
  background: #ffffff;
  box-shadow: 0 4px 18px rgba(0,0,0,0.28);
}
.boxscore-bowl-copy {
  min-width: 0;
  text-align: center;
}
.boxscore-bowl-kicker {
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 900;
  letter-spacing: 4px;
  text-transform: uppercase;
  color: #f2cf68;
}
.boxscore-bowl-title {
  margin-top: 3px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 58px;
  line-height: 0.95;
  letter-spacing: 3px;
  text-transform: uppercase;
  color: #ffffff;
}
.boxscore-bowl-meta {
  margin-top: 8px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 14px;
  font-weight: 800;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #cbd5e1;
}
.boxscore-rivalry-masthead {
  margin: 2px 0 18px;
  padding: 18px 22px;
  color: #ffffff;
  background:
    radial-gradient(circle at 12% 18%, rgba(242,207,104,0.28), transparent 28%),
    linear-gradient(135deg, #111827, #312e81 55%, #4c1d95);
  border: 1px solid #c7d2fe;
  border-top: 6px solid #4f46e5;
  border-radius: 12px;
  box-shadow: 0 9px 32px rgba(79, 70, 229, 0.23);
  text-align: center;
}
.boxscore-rivalry-masthead.compact {
  margin-top: -8px;
  padding: 9px 16px;
  background: #111827;
  border-top-width: 0;
  box-shadow: 0 4px 14px rgba(15,23,42,0.18);
}
.boxscore-rivalry-kicker {
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 900;
  letter-spacing: 3px;
  text-transform: uppercase;
  color: #f2cf68;
}
.boxscore-rivalry-title {
  margin-top: 3px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  line-height: 1;
  letter-spacing: 2px;
  text-transform: uppercase;
}
.boxscore-rivalry-masthead.compact .boxscore-rivalry-title {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 20px;
  letter-spacing: 1.4px;
}
.boxscore-matchup-top {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 170px minmax(0, 1fr);
  align-items: stretch;
}
.boxscore-team-panel {
  display: grid;
  grid-template-columns: 104px minmax(0, 1fr);
  align-items: center;
  gap: 18px;
  padding: 22px 24px;
  background: linear-gradient(90deg, color-mix(in srgb, var(--team-color) 16%, white), #ffffff 70%);
  border-top: 8px solid var(--team-color);
}
.boxscore-team-panel.right {
  grid-template-columns: minmax(0, 1fr) 104px;
  text-align: right;
  background: linear-gradient(270deg, color-mix(in srgb, var(--team-color) 16%, white), #ffffff 70%);
}
.boxscore-team-panel img {
  width: 104px;
  height: 104px;
  object-fit: contain;
}
.boxscore-rank {
  font-family: 'Rajdhani', sans-serif;
  font-size: 15px;
  font-weight: 800;
  color: #ffffff;
  background: #05070b;
  border-radius: 4px;
  padding: 3px 8px;
  display: inline-block;
  margin-bottom: 6px;
}
.boxscore-team-name {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 56px;
  letter-spacing: 3px;
  line-height: 0.95;
  color: #111827;
}
.boxscore-team-sub {
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 800;
  color: #8a96b0;
}
.boxscore-record {
  display: inline-flex;
  margin-top: 8px;
  border-radius: 999px;
  background: #eef2f7;
  color: #4a5a78;
  padding: 4px 10px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 900;
}
.boxscore-center {
  background: #05070b;
  color: #ffffff;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 18px 12px;
}
.boxscore-week-label {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 14px;
  font-weight: 800;
  letter-spacing: 4px;
  text-transform: uppercase;
  color: #b0baca;
}
.boxscore-week-number {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 62px;
  letter-spacing: 4px;
  line-height: 0.95;
}
.boxscore-vs {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 32px;
  letter-spacing: 4px;
  color: #8a96b0;
  line-height: 1;
  margin-top: 5px;
}
.boxscore-score-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 170px minmax(0, 1fr);
  align-items: center;
  border-top: 1px solid #e2e6ef;
}
.boxscore-score-cell {
  padding: 12px 24px 16px;
  background: #fbfcff;
}
.boxscore-score-cell.right {
  text-align: right;
}
.boxscore-score-label {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 2.5px;
  text-transform: uppercase;
  color: #8a96b0;
}
.boxscore-score-value {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 82px;
  letter-spacing: 3px;
  line-height: 0.95;
  color: #111827;
}
.boxscore-score-mid {
  height: 100%;
  background: #f8fafc;
  border-left: 1px solid #e2e6ef;
  border-right: 1px solid #e2e6ef;
}
.win-prob {
  position: relative;
  height: 46px;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--left-color) 0%, var(--left-color) var(--left-pct), var(--right-color) var(--left-pct), var(--right-color) 100%);
  box-shadow: inset 0 0 0 2px rgba(255,255,255,0.75), 0 2px 12px rgba(15,23,42,0.12);
  margin: 6px 0 22px;
}
.win-prob-marker {
  position: absolute;
  top: 50%;
  left: var(--left-pct);
  transform: translate(-50%, -50%);
  width: 28px;
  height: 28px;
  border-radius: 50%;
  background: #ffffff;
  border: 4px solid #05070b;
  box-shadow: 0 2px 10px rgba(15,23,42,0.25);
}
.win-prob-label {
  position: absolute;
  top: 50%;
  left: var(--label-pct);
  transform: translate(-50%, -50%);
  background: #05070b;
  color: #ffffff;
  border-radius: 5px;
  padding: 5px 9px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 800;
  white-space: nowrap;
}
.boxscore-section-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 40px;
  letter-spacing: 2px;
  color: #ffffff;
  background: #05070b;
  border-radius: 8px;
  padding: 8px 14px 5px;
  margin: 12px 0 8px;
}
.boxscore-table {
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-radius: 10px;
  overflow: hidden;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
}
.boxscore-table th:nth-child(1),
.boxscore-table td:nth-child(1),
.boxscore-table th:nth-child(5),
.boxscore-table td:nth-child(5) {
  width: 33%;
}
.boxscore-table th:nth-child(2),
.boxscore-table td:nth-child(2),
.boxscore-table th:nth-child(4),
.boxscore-table td:nth-child(4) {
  width: 11%;
}
.boxscore-table th:nth-child(3),
.boxscore-table td:nth-child(3) {
  width: 12%;
  text-align: center;
}
.boxscore-table th {
  background: #f8fafc;
  border-bottom: 2px solid #e2e6ef;
  padding: 10px 12px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: #8a96b0;
}
.boxscore-table td {
  border-bottom: 1px solid #edf0f7;
  padding: 9px 12px;
  vertical-align: middle;
}
.boxscore-player-left,
.boxscore-player-right {
  font-family: 'Barlow Condensed', sans-serif;
  font-weight: 800;
  letter-spacing: 0.8px;
  text-transform: uppercase;
  color: #111827;
}
.boxscore-player-right {
  text-align: right;
}
.boxscore-player-wrap {
  display: flex;
  align-items: center;
  gap: 10px;
}
.boxscore-player-right .boxscore-player-wrap {
  justify-content: flex-end;
}
.boxscore-headshot {
  width: 42px;
  height: 42px;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  border: 2px solid #e2e8f0;
  background: #f8fafc;
  flex-shrink: 0;
}
.boxscore-player-name {
  font-size: 20px;
  line-height: 1.05;
}
.boxscore-stat-row {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}
.boxscore-player-right .boxscore-stat-row {
  justify-content: flex-end;
}
.boxscore-stat-pill {
  display: inline-flex;
  border-radius: 999px;
  background: #eef2f7;
  color: #4a5a78;
  padding: 2px 6px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 800;
  text-transform: none;
  letter-spacing: 0;
}
.boxscore-points {
  font-family: 'Rajdhani', sans-serif;
  font-size: 22px;
  font-weight: 800;
  color: #111827;
  text-align: center;
}
.boxscore-proj {
  display: inline-flex;
  margin-top: 3px;
  border-radius: 999px;
  background: #eef2f7;
  color: #64748b;
  padding: 1px 7px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 900;
}
.boxscore-slot {
  text-align: center;
}
.slot-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 54px;
  border-radius: 999px;
  padding: 4px 10px;
  color: #111827;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 900;
}
.boxscore-total td {
  background: #05070b !important;
  color: #ffffff !important;
  border-bottom: none;
}
.boxscore-total .boxscore-player-left,
.boxscore-total .boxscore-player-right,
.boxscore-total .boxscore-points {
  color: #ffffff !important;
}
.boxscore-mobile-lineups {
  display: none;
}
.mobile-lineup-team {
  overflow: hidden;
  margin: 12px 0;
  border: 1px solid #e2e6ef;
  border-top: 6px solid var(--team-color);
  border-radius: 10px;
  background: #ffffff;
  box-shadow: 0 2px 10px rgba(15,23,42,0.08);
}
.mobile-lineup-team-head {
  display: grid;
  grid-template-columns: 40px minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  background: color-mix(in srgb, var(--team-color) 10%, white);
}
.mobile-lineup-team-head img {
  width: 40px;
  height: 40px;
  object-fit: contain;
}
.mobile-lineup-team-name,
.mobile-lineup-total {
  font-family: 'Bebas Neue', sans-serif;
  color: #111827;
  line-height: 1;
}
.mobile-lineup-team-name {
  font-size: 28px;
  letter-spacing: 1px;
}
.mobile-lineup-record {
  margin-top: 2px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 800;
  color: #475569;
}
.mobile-lineup-total {
  font-size: 34px;
}
.mobile-lineup-section-title {
  padding: 7px 10px 5px;
  background: #111827;
  color: #ffffff;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 12px;
  font-weight: 900;
  letter-spacing: 1.8px;
  text-transform: uppercase;
}
.mobile-lineup-row {
  display: grid;
  grid-template-columns: 38px minmax(0, 1fr) 58px;
  align-items: center;
  gap: 8px;
  min-height: 38px;
  padding: 5px 10px;
  border-bottom: 1px solid #edf0f7;
}
.mobile-lineup-position {
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 900;
  color: #64748b;
}
.mobile-lineup-player {
  overflow: hidden;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 17px;
  font-weight: 800;
  color: #111827;
  text-overflow: ellipsis;
  text-transform: uppercase;
  white-space: nowrap;
}
.mobile-lineup-points {
  font-family: 'Rajdhani', sans-serif;
  font-size: 17px;
  font-weight: 900;
  color: #111827;
  text-align: right;
}
@media (max-width: 760px) {
  .boxscore-matchup-card,
  .boxscore-desktop-lineups {
    display: none;
  }
  .boxscore-mobile-lineups {
    display: block;
  }
  .boxscore-bowl-masthead {
    grid-template-columns: 48px minmax(0, 1fr);
    padding: 12px;
  }
  .boxscore-bowl-logo {
    width: 48px;
    height: 48px;
  }
  .boxscore-bowl-title {
    font-size: 34px;
  }
  .boxscore-rivalry-masthead {
    margin-bottom: 10px;
    padding: 10px 12px;
  }
  .boxscore-rivalry-title {
    font-size: 28px;
  }
}
.team-schedule-stack {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
}
.schedule-matrix-wrap {
  margin-top: 26px;
}
.schedule-matrix-title {
  display: flex;
  align-items: center;
  gap: 16px;
  margin-bottom: 10px;
}
.schedule-matrix-title span {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  letter-spacing: 3px;
  line-height: 1;
  color: #111827;
}
.schedule-matrix-title div {
  flex: 1;
  height: 1px;
  background: #dde2ed;
}
.schedule-matrix-scroll {
  overflow-x: auto;
  border: 1px solid #e2e6ef;
  border-radius: 10px;
  background: #fff;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
}
.schedule-matrix {
  border-collapse: collapse;
  width: 100%;
  min-width: 1180px;
}
.schedule-matrix th {
  background: #f8fafc;
  border-right: 1px solid #e8ecf3;
  border-bottom: 2px solid #e2e6ef;
  padding: 10px 8px;
  text-align: center;
}
.schedule-matrix th:first-child {
  min-width: 92px;
}
.schedule-matrix-team-head img {
  width: 48px;
  height: 48px;
  object-fit: contain;
}
.schedule-week-cell {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 15px;
  font-weight: 800;
  letter-spacing: 1.4px;
  text-transform: uppercase;
  color: #4a5a78;
  background: #f8fafc;
  border-right: 1px solid #e8ecf3;
  border-bottom: 1px solid #edf0f7;
  padding: 10px 12px;
  white-space: nowrap;
}
.schedule-opponent-cell {
  border-right: 1px solid #edf0f7;
  border-bottom: 1px solid #edf0f7;
  padding: 8px;
  text-align: center;
  min-width: 84px;
  height: 58px;
}
.schedule-opponent-cell.win { background: #dcfce7; }
.schedule-opponent-cell.loss { background: #fee2e2; }
.schedule-opponent-cell.tie { background: #fef9c3; }
.schedule-opponent-cell.pending { background: #ffffff; }
.schedule-opponent-cell img {
  width: 42px;
  height: 42px;
  object-fit: contain;
}
.schedule-matrix-rivalry {
  display: block;
  margin-top: 3px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 9px;
  font-weight: 900;
  letter-spacing: 0.9px;
  text-transform: uppercase;
  color: #312e81;
}
.schedule-bye {
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 800;
  color: #b0baca;
}
.standings-wrap {
  margin: 18px 0 30px;
}
.standings-title {
  display: flex;
  align-items: center;
  gap: 16px;
  margin: 18px 0 10px;
}
.standings-title .logo-frame {
  width: 54px;
  height: 54px;
  min-width: 54px;
}
.standings-title span {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 48px;
  letter-spacing: 3px;
  line-height: 1;
  color: #111827;
}
.standings-title div {
  flex: 1;
  height: 1px;
  background: #dde2ed;
}
.standings-scroll {
  overflow-x: auto;
  border: 1px solid #e2e6ef;
  border-radius: 10px;
  background: #fff;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
}
.standings-table {
  border-collapse: collapse;
  width: 100%;
  min-width: 1180px;
  table-layout: fixed;
}
.standings-table.with-draft {
  min-width: 1440px;
}
.standings-table col.standings-team-column {
  width: 380px;
}
.standings-table th {
  background: #f8fafc;
  border-bottom: 2px solid #e2e6ef;
  border-right: 1px solid #e8ecf3;
  padding: 10px 12px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 12px;
  font-weight: 800;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: #8a96b0;
  text-align: right;
  white-space: nowrap;
}
.standings-table th,
.standings-table th *,
.standings-table td,
.standings-table td * {
  color: #111827 !important;
  -webkit-text-fill-color: #111827 !important;
}
.standings-table th {
  color: #111827 !important;
}
.standings-table th.team-col {
  text-align: left;
  width: 380px;
}
.standings-table td {
  border-bottom: 1px solid #edf0f7;
  border-right: 1px solid #edf0f7;
  padding: 10px 12px;
  text-align: right;
  vertical-align: middle;
}
.standings-table tr:nth-child(even) td { background: #fbfcff; }
.standings-table tr.championship-row td {
  background: #ecfdf5;
  box-shadow: inset 0 1px 0 rgba(22,101,52,0.12), inset 0 -1px 0 rgba(22,101,52,0.12);
}
.standings-table.npl-table tr.npl-promote td,
.standings-table.npl-table tr.npl-promote-winner td,
.standings-table.npl-table tr.npl-promote-pf td {
  background: #ecfdf5;
}
.standings-table.npl-table tr.npl-relegate td {
  background: #fff1f2;
}
.standings-table.npl-table tr.npl-gold td {
  background: #fef3c7;
}
.standings-table.npl-table tr.npl-silver td {
  background: #f1f5f9;
}
.standings-table.npl-table tr.npl-bronze td {
  background: #ffedd5;
}
.npl-wrap .standings-title {
  margin-bottom: 0;
  padding: 10px 14px;
  border-radius: 10px 10px 0 0;
}
.npl-wrap .standings-title span {
  color: #ffffff !important;
  -webkit-text-fill-color: #ffffff !important;
  font-size: 42px;
}
.npl-wrap .standings-title div {
  opacity: 0.35;
  background: #ffffff;
}
.npl-wrap .standings-scroll,
.npl-wrap .npl-logo-grid {
  border-radius: 0 0 10px 10px;
}
.npl-wrap.tier-1 .standings-title {
  background: linear-gradient(90deg, #17120a, #7c5807);
}
.npl-wrap.tier-1 .standings-scroll,
.npl-wrap.tier-1 .npl-logo-grid {
  border: 1px solid #d6a51f;
  box-shadow: 0 8px 24px rgba(124,88,7,0.18);
}
.npl-wrap.tier-1 .standings-title span {
  color: #fef3c7 !important;
  -webkit-text-fill-color: #fef3c7 !important;
}
.npl-wrap.tier-2 .standings-title {
  background: linear-gradient(90deg, #1e293b, #475569);
}
.npl-wrap.tier-3 .standings-title {
  background: linear-gradient(90deg, #334155, #64748b);
}
.npl-wrap.tier-4 .standings-title {
  background: linear-gradient(90deg, #64748b, #94a3b8);
}
.npl-wrap.tier-4 .standings-scroll,
.npl-wrap.tier-4 .npl-logo-grid {
  box-shadow: none;
}
.npl-logo-grid {
  display: grid;
  grid-template-columns: repeat(18, minmax(42px, 1fr));
  gap: 7px;
  padding: 14px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-top: 0;
}
.npl-logo-slot {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 118px;
  gap: 5px;
  padding: 8px 4px;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  background: #f8fafc;
  text-align: center;
}
.npl-logo-slot img {
  max-width: 42px;
  max-height: 42px;
  object-fit: contain;
}
.npl-logo-sub {
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 800;
  line-height: 1.05;
  color: #334155;
}
.npl-logo-sub strong {
  display: block;
  color: #111827;
  font-size: 12px;
}
.npl-logo-fallback {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 11px;
  font-weight: 900;
  letter-spacing: 0.8px;
  color: #111827;
  text-align: center;
}
.npl-status-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 82px;
  padding: 5px 9px;
  border-radius: 999px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 14px;
  font-weight: 900;
  letter-spacing: 1.2px;
  text-transform: uppercase;
}
.npl-status-pill.promote,
.npl-status-pill.promote-winner,
.npl-status-pill.promote-pf {
  background: #bbf7d0;
  color: #166534 !important;
  -webkit-text-fill-color: #166534 !important;
}
.npl-status-pill.gold {
  background: #facc15;
  color: #713f12 !important;
  -webkit-text-fill-color: #713f12 !important;
}
.npl-status-pill.silver {
  background: #cbd5e1;
  color: #334155 !important;
  -webkit-text-fill-color: #334155 !important;
}
.npl-status-pill.bronze {
  background: #fdba74;
  color: #7c2d12 !important;
  -webkit-text-fill-color: #7c2d12 !important;
}
.npl-status-pill.relegate {
  background: #fecdd3;
  color: #9f1239 !important;
  -webkit-text-fill-color: #9f1239 !important;
}
.npl-status-pill.stay {
  background: #e2e8f0;
  color: #334155 !important;
  -webkit-text-fill-color: #334155 !important;
}
.standings-team-cell {
  border-left: 6px solid var(--team-color);
  text-align: left !important;
}
.standings-team {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}
.standings-team > div {
  min-width: 0;
}
.standings-team img {
  width: 42px;
  height: 42px;
  object-fit: contain;
  flex-shrink: 0;
}
.standings-rank {
  width: 28px;
  height: 28px;
  border-radius: 50%;
  background: #eef2f7;
  color: #4a5a78;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 800;
}
.standings-team-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 20px;
  font-weight: 800;
  letter-spacing: 1px;
  text-transform: uppercase;
  color: #1a2030;
  line-height: 1.05;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.standings-team-sub {
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 700;
  color: #9aa5be;
}
.record-main {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 28px;
  letter-spacing: 1px;
  color: #1a2030;
  line-height: 1;
}
.record-sub {
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 800;
  color: #8a96b0;
  margin-top: 2px;
}
.metric-main {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 28px;
  font-weight: 400;
  letter-spacing: 1px;
  color: #1a2030;
  line-height: 1;
}
.metric-rank {
  margin-top: 2px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 800;
  color: #8a96b0;
}
.rules-hero {
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-left: 8px solid #c8102e;
  border-radius: 10px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
  padding: 28px 32px;
  margin: 14px 0 22px;
}
.rules-kicker {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 14px;
  font-weight: 800;
  letter-spacing: 5px;
  text-transform: uppercase;
  color: #c8102e;
}
.rules-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 68px;
  letter-spacing: 3px;
  line-height: 1;
  color: #111827;
  margin-top: 4px;
}
.rules-sub {
  font-family: 'Barlow', sans-serif;
  font-size: 16px;
  font-weight: 600;
  color: #64748b;
  max-width: 980px;
  line-height: 1.6;
  margin-top: 8px;
}
.rules-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
  gap: 16px;
  margin: 18px 0;
}
.rules-grid-thirds {
  grid-template-columns: 1fr 2fr;
}
.rules-card {
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-top: 5px solid var(--accent);
  border-radius: 10px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
  padding: 18px 20px;
}
.rules-card-wide {
  grid-column: 1 / -1;
}
.rules-card-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 38px;
  letter-spacing: 2px;
  color: #111827;
  line-height: 1;
  margin-bottom: 8px;
}
.rules-card p,
.rules-card li {
  font-family: 'Barlow', sans-serif;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.55;
  color: #4a5a78;
}
.rules-card ul {
  margin: 8px 0 0 18px;
  padding: 0;
}
.rules-table-wrap {
  overflow-x: auto;
  border: 1px solid #e2e6ef;
  border-radius: 10px;
  background: #fff;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
  margin-top: 12px;
}
.rules-table {
  border-collapse: collapse;
  width: 100%;
  min-width: 720px;
  table-layout: auto;
}
.rules-table th {
  background: #f8fafc;
  border-bottom: 2px solid #e2e6ef;
  border-right: 1px solid #e8ecf3;
  padding: 10px 14px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: #8a96b0;
  text-align: left;
}
.rules-table td {
  border-bottom: 1px solid #edf0f7;
  border-right: 1px solid #edf0f7;
  padding: 10px 14px;
  font-family: 'Barlow', sans-serif;
  font-size: 14px;
  font-weight: 600;
  color: #1a2030;
  white-space: normal;
  overflow-wrap: anywhere;
  vertical-align: top;
}
.rules-table tr:nth-child(even) td { background: #fbfcff; }
.rules-table-ranking {
  min-width: 0;
  table-layout: fixed;
}
.rules-table-ranking th:nth-child(1),
.rules-table-ranking td:nth-child(1) {
  width: 18%;
}
.rules-table-ranking th:nth-child(2),
.rules-table-ranking td:nth-child(2) {
  width: 14%;
}
.rules-table-ranking th:nth-child(3),
.rules-table-ranking td:nth-child(3) {
  width: 68%;
}
.rules-note {
  margin-top: 12px;
  padding: 12px 14px;
  background: #fff7ed;
  border: 1px solid #fed7aa;
  border-left: 5px solid #f97316;
  border-radius: 8px;
  font-family: 'Barlow', sans-serif;
  font-size: 14px;
  font-weight: 700;
  color: #9a3412;
}
.rules-pill-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}
.rules-pill {
  font-family: 'Rajdhani', sans-serif;
  font-size: 14px;
  font-weight: 800;
  color: #1a2030;
  background: #eef2f7;
  border-radius: 5px;
  padding: 5px 10px;
}
.rankings-layout {
  display: grid;
  grid-template-columns: minmax(0, 3.25fr) minmax(420px, 2fr);
  gap: 18px;
  align-items: start;
  --poll-panel-height: 1960px;
  --poll-row-height: 66px;
}
.rankings-layout.ap-only {
  grid-template-columns: minmax(0, 1fr);
}
.poll-panel {
  background: #fff;
  border: 1px solid #e2e6ef;
  border-radius: 10px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
  overflow: hidden;
  height: var(--poll-panel-height);
  display: flex;
  flex-direction: column;
}
.poll-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 16px 18px;
  background: #f8fafc;
  border-bottom: 2px solid #e2e6ef;
}
.poll-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 46px;
  letter-spacing: 3px;
  color: #111827;
  line-height: 1;
}
.poll-subtitle {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 3px;
  text-transform: uppercase;
  color: #8a96b0;
}
.poll-table-wrap {
  overflow-x: auto;
  overflow-y: hidden;
  flex: 1;
}
.poll-table {
  border-collapse: collapse;
  width: 100%;
  min-width: 1000px;
  table-layout: fixed;
}
.poll-table.ap th:nth-child(1),
.poll-table.ap td:nth-child(1) {
  width: 54px;
}
.poll-table.ap th:nth-child(2),
.poll-table.ap td:nth-child(2) {
  width: 58px;
  text-align: center;
}
.poll-table.ap th:nth-child(3),
.poll-table.ap td:nth-child(3) {
  width: 260px;
}
.poll-table.ap th:nth-child(4),
.poll-table.ap td:nth-child(4),
.poll-table.ap th:nth-child(5),
.poll-table.ap td:nth-child(5),
.poll-table.ap th:nth-child(6),
.poll-table.ap td:nth-child(6),
.poll-table.ap th:nth-child(7),
.poll-table.ap td:nth-child(7),
.poll-table.ap th:nth-child(8),
.poll-table.ap td:nth-child(8) {
  width: 92px;
}
.poll-table.ap th:nth-child(9),
.poll-table.ap td:nth-child(9) {
  width: 170px;
}
.poll-table.coaches {
  min-width: 560px;
}
.poll-table.coaches th:nth-child(1),
.poll-table.coaches td:nth-child(1) {
  width: 54px;
}
.poll-table.coaches th:nth-child(2),
.poll-table.coaches td:nth-child(2) {
  width: 58px;
  text-align: center;
}
.poll-table.coaches th:nth-child(3),
.poll-table.coaches td:nth-child(3) {
  width: 230px;
}
.poll-table.coaches th:nth-child(4),
.poll-table.coaches td:nth-child(4) {
  width: 108px;
}
.poll-table.coaches th:nth-child(5),
.poll-table.coaches td:nth-child(5) {
  width: 88px;
  text-align: center;
}
.poll-table th {
  background: #fbfcff;
  border-bottom: 1px solid #e2e6ef;
  border-right: 1px solid #edf0f7;
  padding: 9px 10px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 12px;
  font-weight: 800;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: #8a96b0;
  text-align: left;
  white-space: nowrap;
  height: 42px;
  box-sizing: border-box;
}
.poll-table td {
  border-bottom: 1px solid #edf0f7;
  border-right: 1px solid #edf0f7;
  padding: 9px 10px;
  vertical-align: middle;
  height: var(--poll-row-height);
  box-sizing: border-box;
}
.poll-table tr {
  height: var(--poll-row-height);
}
.poll-table tr:nth-child(even) td { background: #fbfcff; }
.poll-rank {
  width: 34px;
  height: 34px;
  border-radius: 50%;
  background: #eef2f7;
  color: #1a2030;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-family: 'Rajdhani', sans-serif;
  font-size: 17px;
  font-weight: 800;
}
.poll-rank-cell,
.poll-logo-cell {
  text-align: center;
}
.poll-logo {
  width: 34px;
  height: 34px;
  object-fit: contain;
}
.poll-logo.logo-frame {
  min-width: 34px;
}
.poll-logo .logo-fallback {
  font-size: 9px;
}
.poll-team {
  display: flex;
  align-items: center;
  gap: 10px;
}
.poll-team > div { min-width: 0; }
.poll-team-logo {
  width: 38px;
  height: 38px;
  object-fit: contain;
}
.poll-team-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 19px;
  font-weight: 800;
  letter-spacing: 0.8px;
  text-transform: uppercase;
  color: #1a2030;
  line-height: 1.05;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.poll-team-sub {
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 700;
  color: #8a96b0;
  white-space: nowrap;
}
.poll-metric {
  font-family: 'Rajdhani', sans-serif;
  font-size: 18px;
  font-weight: 800;
  color: #1a2030;
  white-space: nowrap;
}
.trend-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 54px;
  border-radius: 5px;
  padding: 3px 8px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 800;
}
.trend-up { background: #dcfce7; color: #166534; }
.trend-down { background: #fee2e2; color: #991b1b; }
.trend-flat { background: #eef2f7; color: #4a5a78; }
.trend-new { background: #fef3c7; color: #92400e; }
.last-game {
  display: inline-flex;
  flex-direction: column;
  gap: 2px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 800;
  color: #1a2030;
  white-space: nowrap;
}
.last-game span {
  color: #8a96b0;
  font-size: 12px;
}
.orv-box {
  padding: 14px 18px 16px;
  background: #fbfcff;
  border-top: 1px solid #e2e6ef;
  min-height: 96px;
}
.orv-title {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 3px;
  text-transform: uppercase;
  color: #8a96b0;
  margin-bottom: 4px;
}
.orv-text {
  font-family: 'Barlow', sans-serif;
  font-size: 14px;
  font-weight: 700;
  line-height: 1.5;
  color: #1a2030;
}
.rankings-detail-table {
  border-collapse: collapse;
  width: 100%;
  background: #111827;
  border: 1px solid #334155;
  border-radius: 10px;
  overflow: hidden;
  font-family: 'Rajdhani', sans-serif;
}
.rankings-detail-table th {
  background: #1f2937;
  color: #ffffff;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 900;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  padding: 10px 12px;
  text-align: left;
  border-bottom: 1px solid #334155;
}
.rankings-detail-table td {
  color: #f8fafc;
  padding: 9px 12px;
  border-bottom: 1px solid #243044;
  font-size: 15px;
  font-weight: 800;
}
.rankings-detail-table tr:nth-child(even) td {
  background: #172033;
}
.rankings-detail-table td.numeric,
.rankings-detail-table th.numeric {
  text-align: right;
}
.draft-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-left: 8px solid var(--accent);
  border-radius: 10px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
  padding: 20px 24px;
  margin: 10px 0 18px;
}
.draft-hero-main {
  display: flex;
  align-items: center;
  gap: 16px;
}
.draft-hero img {
  width: 72px;
  height: 72px;
  object-fit: contain;
}
.draft-hero .logo-frame {
  width: 72px;
  height: 72px;
  min-width: 72px;
}
.draft-hero .logo-fallback {
  font-size: 16px;
}
.draft-kicker {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 4px;
  text-transform: uppercase;
  color: #8a96b0;
}
.draft-title {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 58px;
  letter-spacing: 3px;
  line-height: 1;
  color: #111827;
}
.standings-title .logo-frame,
.standings-title .logo-frame span {
  letter-spacing: 0;
}
.draft-meta {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  justify-content: flex-end;
}
.draft-chip {
  font-family: 'Rajdhani', sans-serif;
  font-size: 15px;
  font-weight: 800;
  color: #1a2030;
  background: #eef2f7;
  border-radius: 5px;
  padding: 7px 11px;
}
.draft-round {
  margin: 18px 0 24px;
}
.draft-round-title {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 0 0 10px;
}
.draft-round-title span:first-child {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  letter-spacing: 2px;
  color: #111827;
  line-height: 1;
}
.draft-round-title img {
  width: 46px;
  height: 46px;
  object-fit: contain;
}
.draft-round-title .logo-frame {
  width: 46px;
  height: 46px;
  min-width: 46px;
}
.draft-round-title img + span,
.draft-round-title .logo-frame + span {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  letter-spacing: 2px;
  color: #111827;
  line-height: 1;
}
.draft-round-title span:last-child {
  flex: 1;
  height: 1px;
  background: #dde2ed;
}
.draft-grid {
  display: grid;
  grid-template-columns: repeat(12, minmax(112px, 1fr));
  gap: 8px;
  overflow-x: auto;
  padding-bottom: 4px;
}
.draft-card {
  display: grid;
  grid-template-rows: auto auto 76px;
  align-items: start;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-left: 7px solid var(--team-color);
  border-radius: 10px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
  padding: 10px 9px 12px;
  min-height: 214px;
}
.draft-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.draft-pick {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  background: #eef2f7;
  color: #1a2030;
  font-family: 'Rajdhani', sans-serif;
  font-size: 16px;
  font-weight: 800;
}
.draft-team-logo {
  width: 34px;
  height: 34px;
  object-fit: contain;
  flex-shrink: 0;
}
.draft-player-photo {
  display: block;
  width: 72px;
  height: 72px;
  object-fit: cover;
  object-position: top center;
  border-radius: 50%;
  border: 3px solid #eef2f7;
  background: #f8fafc;
  margin: 2px auto 10px;
}
.draft-player {
  display: -webkit-box;
  align-items: center;
  justify-content: center;
  height: 76px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 24px;
  letter-spacing: 1px;
  color: #111827;
  line-height: 1.05;
  overflow-wrap: break-word;
  word-break: normal;
  hyphens: auto;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
  text-align: center;
}
.draft-empty-player {
  color: #b0baca;
}
.draft-type-heading {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 22px 0 12px;
}
.draft-type-heading span:first-child {
  border-radius: 5px;
  padding: 6px 11px;
  color: #ffffff;
  background: #05070b;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 15px;
  font-weight: 900;
  letter-spacing: 2.5px;
  text-transform: uppercase;
}
.draft-type-heading span:last-child {
  flex: 1;
  height: 2px;
  background: #111827;
}
.league-draft-wrap {
  overflow-x: visible;
  padding: 2px 0 18px;
}
.league-draft-phase-headings {
  display: grid;
  grid-template-columns: repeat(var(--conference-count), minmax(0, 1fr));
  gap: 10px;
  margin: 16px 0 12px;
}
.league-draft-phase-title {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
  padding: 4px 10px 4px 12px;
  border-left: 7px solid var(--phase-color);
}
.league-draft-phase-title.phase-start {
  padding-left: 12px;
}
.league-draft-phase-title span:first-child {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  line-height: 1;
  letter-spacing: 2px;
  color: #111827;
  white-space: nowrap;
}
.poll-record-stack { display: flex; flex-direction: column; align-items: stretch; gap: 2px; }
.poll-record-pill {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 7px;
  padding: 2px 6px;
  border-radius: 999px;
  color: #fff;
  font-family: 'Rajdhani', sans-serif;
  font-size: 10px;
  font-weight: 900;
  line-height: 1.05;
  white-space: nowrap;
}
.poll-record-pill b { font-size: 9px; letter-spacing: .6px; opacity: .78; }
.poll-record-pill.total { background: #111827; }
.poll-record-pill.conf { background: #c8102e; }
.poll-record-pill.npl { background: #2563eb; }
.league-draft-phase-title span:last-child {
  flex: 1;
  height: 2px;
  background: var(--phase-color);
}
.league-draft-board {
  --conf-header-height: 82px;
  --conf-logo-size: 38px;
  --conf-font-size: 22px;
  --pick-icon-size: 30px;
  --pick-photo-size: 31px;
  --pick-slot-size: 31px;
  --pick-slot-font: 11px;
  --pick-player-font: 14px;
  --pick-row-height: 82px;
  display: grid;
  grid-template-columns: repeat(var(--conference-count), minmax(0, 1fr));
  gap: 10px;
  width: 100%;
  align-items: start;
}
.league-draft-board.medium {
  --conf-header-height: 98px;
  --conf-logo-size: 50px;
  --conf-font-size: 29px;
  --pick-icon-size: 42px;
  --pick-photo-size: 44px;
  --pick-slot-size: 42px;
  --pick-slot-font: 14px;
  --pick-player-font: 19px;
  --pick-row-height: 112px;
  gap: 14px;
}
.league-draft-board.roomy {
  --conf-header-height: 124px;
  --conf-logo-size: 70px;
  --conf-font-size: 40px;
  --pick-icon-size: 58px;
  --pick-photo-size: 60px;
  --pick-slot-size: 54px;
  --pick-slot-font: 17px;
  --pick-player-font: 26px;
  --pick-row-height: 146px;
  gap: 18px;
}
.league-draft-column {
  min-width: 0;
  overflow: hidden;
  background: #ffffff;
  border: 1px solid #dfe4ed;
  border-radius: 9px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
}
.league-draft-column.phase-start {
  margin-left: 4px;
  border-left: 5px solid #111827;
  border-top-left-radius: 0;
  border-bottom-left-radius: 0;
  box-shadow: -7px 0 0 #ffffff, -9px 0 0 #111827, 0 2px 10px rgba(15,23,42,0.07);
}
.league-draft-header {
  position: sticky;
  top: 0;
  z-index: 2;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: var(--conf-header-height);
  padding: 9px 6px;
  color: #111827;
  background: #f8fafc;
  border-bottom: 5px solid #c8102e;
}
.league-draft-header img {
  width: var(--conf-logo-size);
  height: var(--conf-logo-size);
  object-fit: contain;
}
.league-draft-header .logo-frame {
  width: var(--conf-logo-size);
  height: var(--conf-logo-size);
  min-width: var(--conf-logo-size);
}
.league-draft-header .logo-fallback {
  font-size: calc(var(--conf-logo-size) * 0.28);
}
.league-draft-header span {
  font-family: 'Bebas Neue', sans-serif;
  font-size: var(--conf-font-size);
  line-height: 1;
  letter-spacing: 1px;
  text-align: center;
}
.league-draft-pick {
  display: flex;
  flex-direction: column;
  justify-content: center;
  height: var(--pick-row-height);
  box-sizing: border-box;
  padding: 6px 5px;
  background: #ffffff;
  border-bottom: 1px solid #e6eaf1;
  border-left: 5px solid var(--team-color);
  text-align: center;
}
.league-draft-pick-top {
  display: grid;
  grid-template-columns: repeat(3, var(--pick-icon-size));
  align-items: center;
  justify-content: center;
  gap: 4px;
  margin-bottom: 4px;
}
.league-draft-pick-number {
  width: var(--pick-slot-size);
  height: var(--pick-slot-size);
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #111827;
  background: #eef2f7;
  font-family: 'Rajdhani', sans-serif;
  font-size: var(--pick-slot-font);
  font-weight: 900;
}
.league-draft-pick img {
  width: var(--pick-icon-size);
  height: var(--pick-icon-size);
  object-fit: contain;
}
.league-draft-pick img.league-draft-player-photo {
  width: var(--pick-photo-size);
  height: var(--pick-photo-size);
  border: 2px solid #e2e8f0;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  background: #f8fafc;
}
.league-draft-player {
  display: -webkit-box;
  min-height: 2.1em;
  min-width: 0;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: var(--pick-player-font);
  font-weight: 900;
  line-height: 1.05;
  color: #111827;
  text-transform: uppercase;
  overflow: hidden;
  overflow-wrap: break-word;
  word-break: normal;
  hyphens: auto;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}
.league-draft-empty {
  padding: 18px 10px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 800;
  color: #9aa5be;
  text-align: center;
  text-transform: uppercase;
}
.history-hero {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: end;
  gap: 24px;
  margin: 10px 0 18px;
  padding: 26px 28px;
  color: #ffffff;
  background: #05070b;
  border-top: 7px solid var(--accent);
  border-radius: 10px;
  box-shadow: 0 7px 24px rgba(15,23,42,0.18);
}
.history-kicker {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 900;
  letter-spacing: 4px;
  text-transform: uppercase;
  color: var(--accent);
}
.history-title {
  margin-top: 3px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 64px;
  line-height: 0.95;
  letter-spacing: 3px;
}
.history-sub {
  max-width: 760px;
  margin-top: 8px;
  font-family: 'Barlow', sans-serif;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
  color: #b8c2d2;
}
.history-hero-logo {
  width: 108px;
  height: 108px;
  object-fit: contain;
}
.history-hero-logo.logo-frame {
  min-width: 108px;
}
.history-hero-logo .logo-fallback {
  font-size: 20px;
}
.history-metrics {
  display: grid;
  grid-template-columns: repeat(var(--metric-count), minmax(0, 1fr));
  gap: 10px;
  margin: 0 0 24px;
}
.history-metric {
  padding: 13px 15px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-top: 4px solid var(--accent);
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
}
.history-metric-value {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 38px;
  line-height: 1;
  letter-spacing: 1px;
  color: #111827;
}
.history-metric-label {
  margin-top: 3px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 900;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  color: #8a96b0;
}
.player-value-main {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 34px;
  line-height: 1;
  letter-spacing: 1px;
  color: #111827;
  white-space: nowrap;
}
.history-section-title {
  display: flex;
  align-items: center;
  gap: 14px;
  margin: 22px 0 10px;
}
.history-section-title span {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 42px;
  line-height: 1;
  letter-spacing: 2px;
  color: #111827;
}
.history-section-title div {
  flex: 1;
  height: 2px;
  background: #dce2ec;
}
.history-table-wrap {
  overflow-x: auto;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-radius: 9px;
  box-shadow: 0 2px 12px rgba(15,23,42,0.08);
}
.history-table {
  width: 100%;
  border-collapse: collapse;
}
.history-table th {
  padding: 9px 11px;
  background: #f8fafc;
  border-bottom: 2px solid #e2e6ef;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 11px;
  font-weight: 900;
  letter-spacing: 1.7px;
  text-align: center;
  text-transform: uppercase;
  color: #8a96b0;
  white-space: nowrap;
}
.history-table th:first-child { text-align: left; }
.history-table td {
  padding: 9px 11px;
  border-bottom: 1px solid #edf0f7;
  font-family: 'Rajdhani', sans-serif;
  font-size: 15px;
  font-weight: 800;
  text-align: center;
  color: #334155;
}
.history-table td:first-child { text-align: left; }
.history-table .record-main {
  font-family: 'Rajdhani', sans-serif;
  font-size: 17px;
  font-weight: 800;
  letter-spacing: 0;
  line-height: 1.05;
}
.history-table .record-sub {
  margin-top: 2px;
  font-size: 11px;
  font-weight: 700;
  color: #9aa5be;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.history-table .rivalry-pill {
  margin-top: 4px;
}
.history-table tr.rivalry-series-row td {
  background: linear-gradient(90deg, rgba(238,242,255,0.96), #ffffff 48%);
  border-top: 1px solid #c7d2fe;
  border-bottom: 1px solid #c7d2fe;
}
.history-table tr.rivalry-series-row td:first-child {
  border-left: 5px solid #4f46e5;
}
.history-rivalry-sub {
  margin-top: 4px;
}
.history-grid-rivalry {
  display: inline-block;
  margin-top: 4px;
  border-radius: 999px;
  padding: 2px 7px 3px;
  background: #eef2ff;
  border: 1px solid #c7d2fe;
  color: #312e81;
  font-family: 'Rajdhani', sans-serif;
  font-size: 10px;
  font-weight: 900;
  letter-spacing: 0.7px;
  text-transform: uppercase;
}
.champion-star {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  flex-shrink: 0;
  border-radius: 50%;
  color: #111827;
  font-size: 14px;
  font-weight: 900;
}
.champion-star.national {
  background: #f2cf68;
  box-shadow: inset 0 0 0 1px #d7ad31;
}
.champion-star.conference {
  background: #e2e8f0;
  box-shadow: inset 0 0 0 1px #94a3b8;
}
.history-team {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 210px;
}
.history-team img {
  width: 34px;
  height: 34px;
  object-fit: contain;
}
.history-team-name {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 17px;
  font-weight: 900;
  line-height: 1;
  text-transform: uppercase;
  color: #111827;
}
.history-team-sub {
  margin-top: 2px;
  font-size: 10px;
  color: #9aa5be;
}
.player-profile-hero {
  display: grid;
  grid-template-columns: 150px minmax(0, 1fr);
  align-items: center;
  gap: 24px;
  margin: 12px 0 20px;
  padding: 24px 28px;
  color: #ffffff;
  background: #05070b;
  border-top: 7px solid #f2cf68;
  border-radius: 10px;
  box-shadow: 0 7px 24px rgba(15,23,42,0.18);
}
.player-profile-hero img {
  width: 150px;
  height: 150px;
  border-radius: 50%;
  object-fit: cover;
  object-position: top center;
  background: #eef2f7;
  border: 5px solid #ffffff;
}
.player-profile-kicker {
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 13px;
  font-weight: 900;
  letter-spacing: 4px;
  text-transform: uppercase;
  color: #f2cf68;
}
.player-profile-name {
  margin-top: 4px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 68px;
  line-height: 0.95;
  letter-spacing: 3px;
}
.player-profile-meta {
  margin-top: 9px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 16px;
  font-weight: 800;
  color: #cbd5e1;
}
.player-ownership-table td,
.player-ownership-table th {
  text-align: center !important;
}
.player-ownership-table td {
  height: 74px;
}
.player-ownership-table .ownership-team-logo {
  width: 52px;
  height: 52px;
  object-fit: contain;
}
.player-draft-stack {
  display: grid;
  gap: 8px;
}
.player-draft-tile {
  display: grid;
  grid-template-columns: 42px 42px minmax(0, 1fr);
  align-items: center;
  gap: 9px;
  min-height: 68px;
  padding: 8px 10px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-left: 6px solid var(--team-color);
  border-radius: 8px;
  box-shadow: 0 2px 8px rgba(15,23,42,0.06);
}
.player-draft-tile img {
  width: 40px;
  height: 40px;
  object-fit: contain;
}
.player-draft-pick {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: #eef2f7;
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 900;
  color: #111827;
}
.player-draft-year {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 25px;
  line-height: 1;
  color: #111827;
}
.player-draft-meta {
  margin-top: 2px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 900;
  color: #64748b;
  text-transform: uppercase;
}
.player-history-matrix {
  min-width: 1280px;
}
.player-history-matrix th,
.player-history-matrix td {
  text-align: center !important;
  white-space: nowrap;
}
.player-history-matrix .season-row th {
  padding: 9px 12px;
  background: #111827;
  color: #ffffff;
  font-size: 17px;
  text-align: left !important;
}
.player-status {
  font-size: 15px;
}
.player-history-matrix .conf-logo-history {
  width: 42px;
  height: 32px;
  object-fit: contain;
}
.player-history-matrix .conf-logo-history.logo-frame {
  min-width: 42px;
}
.player-history-matrix .conf-logo-history .logo-fallback {
  font-size: 9px;
}
.player-chart-shell {
  padding: 4px 10px 10px;
  background: #f8fafc;
  border: 1px solid #e2e6ef;
  border-top: 5px solid var(--accent);
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
}
@media (max-width: 760px) {
  .player-profile-hero {
    grid-template-columns: 90px minmax(0, 1fr);
    gap: 14px;
    padding: 18px;
  }
  .player-profile-hero img {
    width: 90px;
    height: 90px;
  }
  .player-profile-name {
    font-size: 44px;
  }
}
.history-card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 11px;
}
.history-card {
  padding: 14px 15px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-left: 6px solid var(--accent);
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(15,23,42,0.07);
}
.history-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.history-card-eyebrow {
  font-family: 'Rajdhani', sans-serif;
  font-size: 11px;
  font-weight: 900;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  color: #8a96b0;
}
.history-card-score {
  margin-top: 5px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: 31px;
  line-height: 1;
  letter-spacing: 1px;
  color: #111827;
}
.history-card-detail {
  margin-top: 4px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 14px;
  font-weight: 800;
  line-height: 1.2;
  color: #64748b;
}
.history-card img {
  width: 42px;
  height: 42px;
  object-fit: contain;
}
.history-yearbook {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 11px;
}
.history-year {
  padding: 15px;
  background: #ffffff;
  border: 1px solid #e2e6ef;
  border-top: 5px solid var(--accent);
  border-radius: 8px;
}
.history-year-label {
  font-family: 'Bebas Neue', sans-serif;
  font-size: 34px;
  line-height: 1;
  color: #111827;
}
.history-year-record {
  margin-top: 7px;
  font-family: 'Barlow Condensed', sans-serif;
  font-size: 21px;
  font-weight: 900;
  color: #334155;
}
.history-year-meta {
  margin-top: 4px;
  font-family: 'Rajdhani', sans-serif;
  font-size: 12px;
  font-weight: 800;
  color: #8a96b0;
}
.scores-shell { margin: 8px 0 32px; }
.scores-hero {
  position: relative;
  overflow: hidden;
  padding: 29px 32px 24px;
  border-radius: 14px 14px 0 0;
  background: radial-gradient(circle at 92% 8%, rgba(200,16,46,0.35), transparent 31%), linear-gradient(125deg, #101827, #202c45 75%, #101827);
  border-bottom: 5px solid #c8102e;
  color: #fff;
  box-shadow: 0 12px 30px rgba(15,23,42,0.17);
}
.scores-hero::after {
  content: "";
  position: absolute;
  right: -64px;
  top: -90px;
  width: 370px;
  height: 370px;
  border: 1px solid rgba(255,255,255,0.08);
  border-radius: 50%;
  box-shadow: 0 0 0 60px rgba(255,255,255,0.025), 0 0 0 120px rgba(255,255,255,0.02);
  pointer-events: none;
}
.scores-hero-heading, .scores-feature-grid { position: relative; z-index: 1; }
.scores-hero-heading { display: flex; justify-content: space-between; align-items: flex-start; gap: 24px; }
.scores-eyebrow {
  font-family: 'Rajdhani', sans-serif;
  font-size: 13px;
  font-weight: 800;
  letter-spacing: 3.5px;
  text-transform: uppercase;
  color: #fda4af;
}
.scores-hero h2 {
  margin: 6px 0 3px;
  font-family: 'Bebas Neue', sans-serif;
  font-size: clamp(42px, 5vw, 66px);
  font-weight: 400;
  letter-spacing: 2px;
  line-height: 0.98;
  color: #fff;
}
.scores-hero h2 span { color: #fda4af; }
.scores-hero p {
  margin: 9px 0 0;
  color: #bdc8db;
  font-family: 'Rajdhani', sans-serif;
  font-size: 17px;
  font-weight: 700;
}
.scores-hero-count {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  padding: 8px 0 0;
  white-space: nowrap;
}
.scores-hero-count strong { font-family: 'Bebas Neue', sans-serif; font-size: 56px; font-weight: 400; line-height: 0.9; color: #fff; }
.scores-hero-count span { font-family: 'Rajdhani', sans-serif; font-size: 13px; font-weight: 800; letter-spacing: 1px; color: #bdc8db; text-transform: uppercase; }
.scores-feature-grid { display: grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap: 13px; margin-top: 25px; }
.scores-feature {
  min-height: 95px;
  padding: 14px 17px;
  border: 1px solid rgba(255,255,255,0.13);
  border-top: 4px solid var(--team-color, #c8102e);
  border-radius: 9px;
  background: rgba(255,255,255,0.085);
  backdrop-filter: blur(5px);
}
.scores-feature-label { display: block; margin-bottom: 7px; font-family: 'Rajdhani', sans-serif; font-size: 12px; font-weight: 900; letter-spacing: 2px; text-transform: uppercase; color: #cbd5e1; }
.scores-feature-main { display: flex; align-items: center; gap: 12px; }
.scores-feature-logo.logo-frame { width: 44px; height: 44px; min-width: 44px; background: #fff; padding: 3px; }
.scores-feature strong { display: block; font-family: 'Barlow Condensed', sans-serif; font-size: 32px; font-weight: 900; line-height: 1; color: #fff; }
.scores-feature small { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: 'Rajdhani', sans-serif; font-size: 13px; font-weight: 700; color: #dbe4f0; }
.scores-board { overflow: hidden; border: 1px solid #dce3ed; border-top: 0; border-radius: 0 0 14px 14px; background: #fff; box-shadow: 0 12px 30px rgba(15,23,42,0.09); }
.scores-board-label { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 17px 23px 14px; border-bottom: 1px solid #e8ecf2; }
.scores-board-label span { font-family: 'Bebas Neue', sans-serif; font-size: 30px; letter-spacing: 1.5px; line-height: 1; color: #111827; }
.scores-board-label small { font-family: 'Rajdhani', sans-serif; font-size: 13px; font-weight: 800; color: #64748b; text-transform: uppercase; letter-spacing: 0.7px; }
.scores-board-scroll { overflow: visible; }
.scores-table { width: 100%; min-width: 780px; border-collapse: separate; border-spacing: 0; table-layout: fixed; }
.scores-col-rank { width: 76px; }
.scores-col-team { width: auto; }
.scores-col-points { width: 180px; }
.scores-col-scope { width: 105px; }
.scores-table th { position: sticky; top: 0; z-index: 2; padding: 12px 14px; background: #f1f5f9; border-bottom: 2px solid #dbe2ec; font-family: 'Barlow Condensed', sans-serif; font-size: 13px; font-weight: 900; letter-spacing: 1.7px; text-transform: uppercase; color: #334155; text-align: left; }
.scores-table th:nth-child(n+3) { text-align: right; }
.scores-table td { height: 70px; padding: 9px 14px; border-bottom: 1px solid #edf0f5; color: #111827; vertical-align: middle; }
.scores-table td:nth-child(n+3) { text-align: right; }
.scores-table tbody tr { background: #fff; transition: background 150ms ease; }
.scores-table tbody tr:nth-child(even) { background: #fafbfd; }
.scores-table tbody tr:hover { background: color-mix(in srgb, var(--team-color) 9%, #fff); }
.scores-table tbody tr td:first-child { border-left: 5px solid var(--team-color); }
.scores-rank { display: inline-flex; align-items: center; justify-content: center; width: 37px; height: 37px; border-radius: 8px; background: #e9eef5; font-family: 'Barlow Condensed', sans-serif; font-size: 21px; font-weight: 900; color: #334155; }
.scores-rank-1 { background: #fef3c7; color: #854d0e; box-shadow: inset 0 0 0 1px #facc15; }
.scores-rank-2 { background: #e2e8f0; color: #334155; box-shadow: inset 0 0 0 1px #94a3b8; }
.scores-rank-3 { background: #ffedd5; color: #9a3412; box-shadow: inset 0 0 0 1px #fdba74; }
.scores-team-cell { display: flex; align-items: center; min-width: 0; gap: 13px; }
.scores-team-logo.logo-frame { width: 49px; height: 49px; min-width: 49px; padding: 2px; border: 1px solid #e9edf4; box-shadow: 0 2px 5px rgba(15,23,42,0.06); }
.scores-team-copy { min-width: 0; }
.scores-team-copy strong { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: 'Barlow Condensed', sans-serif; font-size: 21px; font-weight: 900; letter-spacing: 0.35px; text-transform: uppercase; color: #111827; }
.scores-team-copy span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: 'Rajdhani', sans-serif; font-size: 13px; font-weight: 700; color: #64748b; }
.scores-team-copy em { margin-left: 5px; padding: 2px 5px; border-radius: 3px; background: #edf2f7; color: #475569; font-size: 10px; font-style: normal; font-weight: 900; letter-spacing: 0.6px; text-transform: uppercase; }
.scores-points strong { display: block; font-family: 'Barlow Condensed', sans-serif; font-size: 25px; font-weight: 900; line-height: 1; color: #111827; }
.scores-points-bar { display: block; width: 100%; height: 4px; margin-top: 8px; border-radius: 5px; background: #e9edf4; overflow: hidden; }
.scores-points-bar i { display: block; height: 100%; border-radius: inherit; background: var(--team-color); }
.scores-scope-rank { display: inline-block; font-family: 'Barlow Condensed', sans-serif; font-size: 24px; font-weight: 900; line-height: 1; color: #111827; }
.scores-average-marker td { height: auto; padding: 9px 18px; background: #fff4f5 !important; border-top: 1px dashed #e9a5af; border-bottom: 1px dashed #e9a5af; border-left: 5px solid #c8102e !important; }
.scores-average-content { display: flex; align-items: center; justify-content: center; gap: 13px; font-family: 'Rajdhani', sans-serif; color: #9f1239; }
.scores-average-content::before, .scores-average-content::after { content: ""; flex: 1; height: 1px; background: #e9a5af; }
.scores-average-content span { font-size: 12px; font-weight: 900; letter-spacing: 1.8px; text-transform: uppercase; white-space: nowrap; }
.scores-average-content strong { font-family: 'Barlow Condensed', sans-serif; font-size: 18px; font-weight: 900; white-space: nowrap; }
.scores-average-content small { font-size: 11px !important; font-weight: 800 !important; color: #b45366 !important; white-space: nowrap; }
.scores-no-results { padding: 34px !important; text-align: center !important; font-family: 'Rajdhani', sans-serif; font-size: 17px; font-weight: 800; color: #64748b !important; }
.scores-chart-heading { padding: 7px 7px 0; border-left: 5px solid #c8102e; margin: 5px 0 12px; }
.scores-chart-heading span { display: block; margin-left: 12px; font-family: 'Rajdhani', sans-serif; font-size: 12px; font-weight: 900; letter-spacing: 2px; text-transform: uppercase; color: #c8102e; }
.scores-chart-heading h3 { margin: 4px 0 2px 12px; font-family: 'Bebas Neue', sans-serif; font-size: 39px; font-weight: 400; line-height: 1; letter-spacing: 1.4px; color: #111827; }
.scores-chart-heading p { margin: 7px 0 8px 12px; font-family: 'Rajdhani', sans-serif; font-size: 15px; font-weight: 700; color: #64748b; }
@media (max-width: 820px) {
  .scores-hero { padding: 23px 20px 19px; }
  .scores-hero-heading { flex-direction: column; gap: 8px; }
  .scores-hero-count { flex-direction: row; align-items: baseline; gap: 8px; padding: 0; }
  .scores-hero-count strong { font-size: 38px; }
  .scores-feature-grid { grid-template-columns: 1fr; gap: 8px; margin-top: 17px; }
  .scores-feature { min-height: 0; padding: 10px 13px; }
  .scores-feature-label { margin-bottom: 3px; }
  .scores-feature strong { font-size: 25px; }
  .scores-board-label { padding: 13px 15px; }
  .scores-board-label small { text-align: right; }
  .scores-board-scroll { overflow-x: auto; }
  .scores-average-content small { display: none; }
}
</style>
"""
    )


def masthead() -> None:
    left, right = st.columns([1, 0.16], vertical_alignment="center")
    with left:
        st.html(
            f"""
<div class="app-masthead">
  <div class="mast-left">
    <img class="league-logo" src="{LEAGUE_LOGO}" alt="{esc(LEAGUE_NAME)}">
    <div>
      <div class="mast-kicker">Dynasty Command Center</div>
      <div class="mast-title">{esc(LEAGUE_NAME)}</div>
    </div>
  </div>
</div>
"""
        )
    with right:
        st.html('<div class="season-select-wrap">')
        selected_season = st.selectbox(
            "Season",
            [2022, 2023, 2024, 2025, 2026],
            index=4,
            key="global_season",
        )
        st.html("</div>")
    return selected_season


def render_data_controls() -> None:
    with st.sidebar:
        st.subheader("Data Controls")
        st.caption(
            "Scores are re-checked every 10 minutes; sheets and rosters every 2 hours."
        )
        if st.button(
            "Refresh All Data",
            key="refresh_all_data",
            width="stretch",
        ):
            st.cache_data.clear()
            st.rerun()


def fantasy_week_for_date(season: int, today: Optional[date] = None) -> Optional[int]:
    """Return the Wednesday-Tuesday NFL fantasy week for a season."""
    today = today or datetime.now(ZoneInfo("America/Denver")).date()
    september_first = date(int(season), 9, 1)
    labor_day = september_first + timedelta(days=(7 - september_first.weekday()) % 7)
    week_one_start = labor_day + timedelta(days=2)
    week = ((today - week_one_start).days // 7) + 1
    return week if 1 <= week <= 18 else None


@st.cache_resource(show_spinner=False)
def shared_live_week_cache() -> dict[tuple[int, int], dict[str, object]]:
    """Share ephemeral live data across desktop and mobile browser sessions."""
    return {}


def apply_live_week_cache(
    starters: pd.DataFrame,
    published_season: Optional[int] = None,
    published_through_week: Optional[float] = None,
) -> pd.DataFrame:
    """Overlay shared, ephemeral Sleeper refreshes without touching the source CSV."""
    cached_weeks = shared_live_week_cache()
    legacy_session_cache = st.session_state.get(LIVE_WEEK_CACHE_KEY, {})
    if isinstance(legacy_session_cache, dict):
        cached_weeks.update(legacy_session_cache)
    if published_season is not None and published_through_week is not None and pd.notna(published_through_week):
        # Once the nightly job publishes a week, its final scores win over any
        # mid-week live snapshot still sitting in the shared cache.
        for cache_key in [
            key for key in cached_weeks
            if int(key[0]) == int(published_season) and int(key[1]) <= int(published_through_week)
        ]:
            cached_weeks.pop(cache_key, None)
        if isinstance(legacy_session_cache, dict):
            for cache_key in [key for key in legacy_session_cache if key not in cached_weeks]:
                legacy_session_cache.pop(cache_key, None)
    if not cached_weeks:
        return starters
    merged = starters.copy()
    for (year, week), entry in cached_weeks.items():
        live_rows = entry.get("frame") if isinstance(entry, dict) else entry
        if not isinstance(live_rows, pd.DataFrame) or live_rows.empty:
            continue
        if {"Year", "Week"}.issubset(merged.columns):
            keep = ~(
                pd.to_numeric(merged["Year"], errors="coerce").eq(int(year))
                & pd.to_numeric(merged["Week"], errors="coerce").eq(int(week))
            )
            merged = merged.loc[keep].copy()
        merged = pd.concat([merged, live_rows], ignore_index=True, sort=False)
    return merged


def render_live_week_refresh(season: int, schools: pd.DataFrame) -> None:
    current_week = fantasy_week_for_date(season)
    label = (
        f"🔴 Load Current Week {current_week} Rosters + Live Scores"
        if current_week is not None
        else "🔴 Live Scores Available During Weeks 1–18"
    )
    if st.button(
        label,
        key="live_week_refresh",
        type="primary",
        width="stretch",
        disabled=current_week is None,
    ):
        load_status = st.status(
            f"Preparing {season} Week {current_week} live refresh...",
            expanded=True,
        )
        with load_status:
            progress_bar = st.progress(0, text="Downloading the NFL player directory...")
            loaded_leagues = st.empty()
        completed: list[str] = []

        def show_progress(
            phase: str,
            league_number: int,
            total_leagues: int,
            conference: str,
            row_count: int,
        ) -> None:
            if phase == "loading":
                load_status.update(
                    label=f"League {league_number} of {total_leagues}: loading {conference}..."
                )
                progress_bar.progress(
                    (league_number - 1) / max(total_leagues, 1),
                    text=f"Loading {conference} ({league_number}/{total_leagues})",
                )
                return
            completed.append(f"✓ {conference} ({row_count:,} rows)")
            progress_bar.progress(
                league_number / max(total_leagues, 1),
                text=f"Loaded {conference} ({league_number}/{total_leagues})",
            )
            loaded_leagues.markdown("  \n".join(completed))

        try:
            live_rows = fetch_weekly_starters(
                years=[season],
                weeks=[current_week],
                schools=schools,
                progress_callback=show_progress,
            )
        except Exception as exc:
            load_status.update(label="Live refresh failed", state="error", expanded=True)
            st.error(f"Sleeper refresh failed: {exc}")
        else:
            if live_rows.empty:
                load_status.update(label="No matchup data returned", state="error", expanded=True)
                st.warning(
                    f"Sleeper returned no roster or matchup data for {season} Week {current_week}."
                )
            else:
                fetched_at = datetime.now().astimezone()
                cache_entry = {
                    "frame": live_rows,
                    "fetched_at": fetched_at.isoformat(),
                }
                cache_key = (int(season), int(current_week))
                shared_live_week_cache()[cache_key] = cache_entry
                st.session_state[LIVE_WEEK_CACHE_KEY] = {cache_key: cache_entry}
                if 1 <= current_week <= 17 and pd.to_numeric(
                    live_rows["TeamPoints"], errors="coerce"
                ).gt(0).any():
                    st.session_state["scores_week"] = current_week
                team_count = live_rows["Team"].dropna().nunique()
                load_status.update(
                    label=(
                        f"Week {current_week} loaded: {team_count} teams, "
                        f"{len(live_rows):,} roster rows"
                    ),
                    state="complete",
                    expanded=False,
                )
                load_weekly_projections.clear()
                build_pearson_poll.clear()
                st.rerun()

    if current_week is not None:
        entry = shared_live_week_cache().get((int(season), int(current_week)))
        if isinstance(entry, dict) and entry.get("fetched_at"):
            fetched_at = datetime.fromisoformat(entry["fetched_at"])
            st.caption(
                f"Week {current_week} shared cache last loaded "
                f"{fetched_at:%I:%M:%S %p %Z} · source CSV unchanged"
            )


def standings_score_mode(key: str) -> str:
    return st.segmented_control(
        "Score view",
        options=["Static", "Live"],
        default="Static",
        key=key,
        help="Static uses published results. Live uses the latest session refresh from Sleeper.",
    ) or "Static"


def under_construction(label: str) -> None:
    st.html(
        f"""
<div class="empty-state">
  <img src="{LEAGUE_LOGO}" alt="{esc(LEAGUE_NAME)}">
  <div class="empty-sub">{esc(label)}</div>
  <div class="empty-title">Coming Soon</div>
</div>
"""
    )


@st.cache_data(show_spinner=False, max_entries=2)
def load_published_starters(refresh_bucket: int) -> tuple[pd.DataFrame, str]:
    del refresh_bucket  # Only part of the cache key: forces a re-read every 10 minutes.
    return fetch_published_starters()


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading team branding...")
def load_branding_data(
    cache_version: str,
    starters_modified_ns: int,
) -> tuple[pd.DataFrame, ...]:
    del cache_version, starters_modified_ns
    return fetch_branding_data()


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading NCAA/NFL Crossover rosters...")
def load_all_rosters(schools: pd.DataFrame) -> pd.DataFrame:
    return fetch_all_rosters(schools)


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading future draft picks...")
def load_future_draft_picks() -> pd.DataFrame:
    return fetch_future_draft_picks()


@st.cache_data(
    ttl=60 * 60,
    persist="disk",
    show_spinner="Loading Sleeper projections...",
    max_entries=16,
)
def load_weekly_projections(season: int, weeks: tuple[int, ...]) -> pd.DataFrame:
    return fetch_weekly_projections(int(season), weeks)


@st.cache_data(ttl=CACHE_TTL_SECONDS, show_spinner="Loading dynasty asset values...")
def load_dynasty_asset_values() -> tuple[pd.DataFrame, pd.DataFrame]:
    players = pd.read_csv(DYNASTY_PLAYER_VALUES_URL)
    picks = pd.read_csv(DYNASTY_PICK_VALUES_URL)
    return players, picks


@st.cache_data(show_spinner="Calculating dynasty coaches poll...", max_entries=8)
def build_dynasty_coaches_poll(
    rosters: pd.DataFrame,
    draft_picks: pd.DataFrame,
    schools: pd.DataFrame,
) -> pd.DataFrame:
    columns = [
        "Team", "Conference", "Format", "PlayerValue", "DraftPickValue",
        "TotalValue", "MatchedPlayers", "UnmatchedPlayers", "Rank", "ConferenceRank",
    ]
    if rosters.empty:
        return pd.DataFrame(columns=columns)

    player_values, pick_values = load_dynasty_asset_values()
    player_values["_player_key"] = player_values["player"].map(dynasty_player_key)
    player_values = player_values.drop_duplicates("_player_key", keep="first")
    player_value_lookup = player_values.set_index("_player_key")

    valued_rosters = rosters.copy()
    valued_rosters["_player_key"] = valued_rosters["player_name"].map(dynasty_player_key)
    valued_rosters = valued_rosters.merge(
        player_value_lookup[["value_1qb", "value_2qb"]],
        left_on="_player_key",
        right_index=True,
        how="left",
    )
    valued_rosters["Format"] = valued_rosters["league_name"].map(
        lambda conference: "Superflex" if conference in SUPERFLEX_CONFERENCES else "1QB"
    )
    valued_rosters["PlayerValue"] = valued_rosters.apply(
        lambda row: row["value_2qb"] if row["Format"] == "Superflex" else row["value_1qb"],
        axis=1,
    )
    valued_rosters["MatchedPlayer"] = valued_rosters["PlayerValue"].notna()
    valued_rosters["PlayerValue"] = pd.to_numeric(
        valued_rosters["PlayerValue"], errors="coerce"
    ).fillna(0)
    team_values = (
        valued_rosters.groupby(
            ["league_name", "roster_id", "team_name", "Format"],
            as_index=False,
            dropna=False,
        )
        .agg(
            PlayerValue=("PlayerValue", "sum"),
            Players=("player_name", "count"),
            MatchedPlayers=("MatchedPlayer", "sum"),
        )
        .rename(columns={"league_name": "Conference", "team_name": "Team"})
    )
    team_values["UnmatchedPlayers"] = team_values["Players"] - team_values["MatchedPlayers"]

    pick_values["season"] = pd.to_numeric(
        pick_values["player"].astype(str).str.extract(r"^(\d{4})")[0],
        errors="coerce",
    )
    pick_values["round"] = pd.to_numeric(
        pick_values["player"].astype(str).str.extract(r"(?:Pick\s+)?(\d+)(?:\.|st|nd|rd|th)")[0],
        errors="coerce",
    )
    for value_column, ecr_column in [("value_1qb", "ecr_1qb"), ("value_2qb", "ecr_2qb")]:
        reference = (
            player_values[[ecr_column, value_column]]
            .apply(pd.to_numeric, errors="coerce")
            .dropna()
            .groupby(ecr_column, as_index=False)[value_column]
            .mean()
            .sort_values(ecr_column)
        )
        pick_ecr = pd.to_numeric(pick_values[ecr_column], errors="coerce")
        pick_values[value_column] = 0.0
        valid_pick_ecr = pick_ecr.notna()
        if not reference.empty and valid_pick_ecr.any():
            pick_values.loc[valid_pick_ecr, value_column] = np.interp(
                pick_ecr.loc[valid_pick_ecr].astype(float),
                reference[ecr_column].astype(float),
                reference[value_column].astype(float),
            )
    season_round_values = (
        pick_values.dropna(subset=["season", "round"])
        .groupby(["season", "round"])[["value_1qb", "value_2qb"]]
        .mean()
    )
    current_round_values = (
        pick_values.loc[pick_values["player"].astype(str).str.contains(r"\bPick\s+\d+\.", regex=True)]
        .dropna(subset=["round"])
        .groupby("round")[["value_1qb", "value_2qb"]]
        .mean()
    )

    pick_totals: dict[tuple[str, int], float] = {}
    if not draft_picks.empty:
        for _, pick in draft_picks.iterrows():
            conference = clean_text(pick.get("league_name"))
            owner_id = pd.to_numeric(pick.get("owner_roster_id"), errors="coerce")
            round_number = pd.to_numeric(pick.get("round"), errors="coerce")
            season = pd.to_numeric(pick.get("season"), errors="coerce")
            if pd.isna(owner_id) or pd.isna(round_number):
                continue
            round_key = float(round_number)
            season_key = float(season) if not pd.isna(season) else pd.NA
            value_column = "value_2qb" if conference in SUPERFLEX_CONFERENCES else "value_1qb"
            if not pd.isna(season_key) and (season_key, round_key) in season_round_values.index:
                pick_value = float(season_round_values.loc[(season_key, round_key), value_column])
            elif round_key in current_round_values.index:
                pick_value = float(current_round_values.loc[round_key, value_column])
            else:
                continue
            key = (conference, int(owner_id))
            pick_totals[key] = pick_totals.get(key, 0.0) + pick_value

    team_values["DraftPickValue"] = team_values.apply(
        lambda row: pick_totals.get((row["Conference"], int(row["roster_id"])), 0.0),
        axis=1,
    )
    team_values["TotalValue"] = team_values["PlayerValue"] + team_values["DraftPickValue"]
    team_values["Rank"] = team_values["TotalValue"].rank(ascending=False, method="min").astype(int)
    team_values["ConferenceRank"] = (
        team_values.groupby("Conference")["TotalValue"].rank(ascending=False, method="min").astype(int)
    )
    return team_values[columns].sort_values(["Rank", "Team"]).reset_index(drop=True)


@st.cache_data(show_spinner="Auditing dynasty player values...", max_entries=8)
def unmatched_dynasty_players(rosters: pd.DataFrame) -> pd.DataFrame:
    columns = ["Team", "Conference", "Player", "Position", "Roster Spot"]
    if rosters.empty:
        return pd.DataFrame(columns=columns)

    player_values, _ = load_dynasty_asset_values()
    valued_keys = set(player_values["player"].map(dynasty_player_key))
    audit = rosters.copy()
    audit["_player_key"] = audit["player_name"].map(dynasty_player_key)
    audit = audit.loc[~audit["_player_key"].isin(valued_keys)].copy()
    if audit.empty:
        return pd.DataFrame(columns=columns)

    return (
        audit.rename(
            columns={
                "team_name": "Team",
                "league_name": "Conference",
                "player_name": "Player",
                "position": "Position",
                "roster_spot": "Roster Spot",
            }
        )[columns]
        .drop_duplicates()
        .sort_values(["Team", "Player"])
        .reset_index(drop=True)
    )


@st.cache_data(show_spinner="Indexing team information...", max_entries=16)
def team_lookup(schools: pd.DataFrame) -> dict[str, dict[str, str]]:
    lookup = {}
    for _, row in schools.iterrows():
        team = clean_text(row.get("School"))
        if not team:
            continue
        lookup[team] = {
            "logo": clean_text(row.get("Logo")),
            "wordmark": clean_text(row.get("Wordmark")),
            "conference": clean_text(row.get("Conference")),
            "nickname": clean_text(row.get("Nickname")),
            "owner": clean_text(row.get("Owner")),
            "color": clean_text(row.get("Color"), "#1a2030"),
            "color2": clean_text(row.get("Color2"), "#c8102e"),
        }
    return lookup


def team_info_from_lookup(teams: dict[str, dict[str, str]], team: object) -> dict[str, str]:
    team_name = clean_text(team)
    if team_name in teams:
        return teams[team_name]

    keyed_lookup = {canonical_team_key(name): info for name, info in teams.items()}
    return keyed_lookup.get(canonical_team_key(team_name), {})


@st.cache_data(show_spinner="Indexing weekly scores...", max_entries=32)
def score_lookup(scores: pd.DataFrame, cache_version: str = STANDINGS_CACHE_VERSION) -> dict[tuple[str, int], float]:
    del cache_version
    lookup = {}
    if scores.empty:
        return lookup
    for _, row in scores.iterrows():
        team = clean_text(row.get("Team"))
        week = row.get("Week")
        points = row.get("Points")
        if not team or pd.isna(week) or pd.isna(points):
            continue
        lookup[(match_key(team), int(week))] = float(points)
    return lookup


def conference_logo(conferences: pd.DataFrame, conference: str) -> str:
    match = conferences.loc[conferences["Conference"].astype(str).eq(str(conference))]
    return first_value(match, "Logo", "")


def conference_code(conferences: pd.DataFrame, conference: str) -> str:
    match = conferences.loc[conferences["Conference"].astype(str).eq(str(conference))]
    code = first_value(match, "Code", conference)
    return conference if str(code).strip().isdigit() else code


def taken_color(count: int, max_count: int = 12) -> str:
    ratio = count / max(max_count, 1)
    if ratio >= 0.83:
        return "#166534"
    if ratio >= 0.58:
        return "#3f8f29"
    if ratio >= 0.42:
        return "#d97706"
    if ratio >= 0.25:
        return "#dc2626"
    return "#7f1d1d"


def latest_result_week(scores: pd.DataFrame) -> Optional[int]:
    if scores.empty or not {"Week", "Points"}.issubset(scores.columns):
        return None
    completed = scores.loc[
        pd.to_numeric(scores["Week"], errors="coerce").gt(0)
        & pd.to_numeric(scores["Points"], errors="coerce").notna()
    ]
    weeks = pd.to_numeric(completed["Week"], errors="coerce").dropna()
    return int(weeks.max()) if not weeks.empty else None


def latest_completed_week_index(
    weeks: list[int],
    scores: pd.DataFrame,
) -> int:
    if not weeks:
        return 0
    result_week = latest_result_week(scores)
    eligible = [week for week in weeks if result_week is not None and week <= result_week]
    default_week = max(eligible) if eligible else max(weeks)
    return weeks.index(default_week)


def next_unplayed_schedule_week_index(
    weeks: list[int],
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
) -> int:
    if not weeks:
        return 0
    if schedule.empty or not {"Week", "TeamA", "TeamB"}.issubset(schedule.columns):
        return 0

    # Live points are not final results. While the season is underway, the
    # Wednesday-Tuesday calendar—not nonzero scores—controls the default week.
    if "Year" in schedule.columns:
        years = pd.to_numeric(schedule["Year"], errors="coerce").dropna().unique()
        if len(years) == 1:
            current_week = fantasy_week_for_date(int(years[0]))
            if current_week in weeks:
                return weeks.index(current_week)

    schedule_copy = schedule.copy()
    schedule_copy["Week"] = pd.to_numeric(schedule_copy["Week"], errors="coerce")
    scores_by_team_week = score_lookup(scores)

    for week in sorted(weeks):
        week_games = schedule_copy.loc[schedule_copy["Week"].eq(week)]
        if week_games.empty:
            continue

        for _, game in week_games.iterrows():
            team_a = clean_text(game.get("TeamA"))
            team_b = clean_text(game.get("TeamB"))
            score_a = scores_by_team_week.get((match_key(team_a), int(week)))
            score_b = scores_by_team_week.get((match_key(team_b), int(week)))
            if not is_completed_score(score_a, score_b):
                return weeks.index(week)

    return len(weeks) - 1


def score_class(points: Optional[float], opponent_points: Optional[float]) -> str:
    if not is_completed_score(points, opponent_points):
        return "pending"
    if points > opponent_points:
        return "win"
    if points < opponent_points:
        return "loss"
    return "tie"


def render_matchup_team(
    team: str,
    week: int,
    points: Optional[float],
    opponent_points: Optional[float],
    teams: dict[str, dict[str, str]],
    ap_ranks: Optional[dict[str, int]] = None,
    record: str = "",
) -> str:
    info = teams.get(team, {})
    logo = clean_text(info.get("logo"))
    nickname = clean_text(info.get("nickname"))
    color = esc(info.get("color"), "#1a2030")
    status = score_class(points, opponent_points)
    score_text = f"{points:.2f}" if points is not None else "-"
    logo_html = f'<img src="{esc(logo)}" alt="{esc(team)}">' if logo else ""
    display_name = f"{rank_prefix(team, ap_ranks)}{team}"

    return f"""
<div class="matchup-row {status if status in ('win', 'loss') else ''}" style="--team-color:{color};">
  <div class="matchup-team">
    {logo_html}
    <div>
      <div class="matchup-name">{esc(display_name)}</div>
      <div class="matchup-conf">{esc(nickname)}{f' {esc(record)}' if record else ''}</div>
    </div>
  </div>
  <div class="score-box {status if status in ('win', 'loss', 'tie') else ''}">{score_text}</div>
</div>
"""


def bowl_for_notes(notes: object, bowls: Optional[pd.DataFrame]) -> dict[str, str]:
    note_text = clean_text(notes)
    if not note_text or "bowl" not in note_text.casefold():
        return {}

    fallback = {"name": note_text, "logo": ""}
    if bowls is None or bowls.empty or "Bowl" not in bowls.columns:
        return fallback

    note_key = match_key(note_text)
    matches = []
    for _, row in bowls.iterrows():
        bowl_name = clean_text(row.get("Bowl"))
        bowl_key = match_key(bowl_name)
        if bowl_name and (bowl_key in note_key or note_key in bowl_key):
            matches.append(
                {
                    "name": bowl_name,
                    "logo": clean_text(row.get("Logo")),
                }
            )
    return max(matches, key=lambda bowl: len(bowl["name"]), default=fallback)


def rivalry_name(game: object) -> str:
    if isinstance(game, pd.Series):
        return clean_text(game.get("Rivalry")) or clean_text(game.get("Rivarly"))
    if isinstance(game, dict):
        return clean_text(game.get("Rivalry")) or clean_text(game.get("Rivarly"))
    return ""


def render_rivalry_pill(rivalry: str) -> str:
    rivalry = clean_text(rivalry)
    if not rivalry:
        return ""
    return f'<span class="rivalry-pill">Rivalry: {esc(rivalry)}</span>'


def render_rivalry_banner(rivalry: str) -> str:
    rivalry = clean_text(rivalry)
    if not rivalry:
        return ""
    return f"""
<div class="rivalry-banner">
  <div>
    <div class="rivalry-kicker">Rivalry Game</div>
    <div class="rivalry-name">{esc(rivalry)}</div>
  </div>
</div>
"""


def render_bowl_banner(bowl: dict[str, str]) -> str:
    if not bowl:
        return ""
    logo = clean_text(bowl.get("logo"))
    logo_html = f'<img src="{esc(logo)}" alt="{esc(bowl.get("name"))}">' if logo else ""
    return f"""
<div class="bowl-banner">
  {logo_html}
  <div>
    <div class="bowl-kicker">Postseason Bowl</div>
    <div class="bowl-name">{esc(bowl.get("name"))}</div>
  </div>
</div>
"""


def render_boxscore_bowl_masthead(
    bowl: dict[str, str],
    year: int,
    week: int,
) -> str:
    if not bowl:
        return ""
    logo = clean_text(bowl.get("logo"))
    logo_html = (
        f'<img class="boxscore-bowl-logo" src="{esc(logo)}" alt="{esc(bowl.get("name"))}">'
        if logo
        else '<div></div>'
    )
    return f"""
<div class="boxscore-bowl-masthead">
  {logo_html}
  <div class="boxscore-bowl-copy">
    <div class="boxscore-bowl-kicker">NCAA/NFL Crossover Postseason</div>
    <div class="boxscore-bowl-title">{esc(bowl.get("name"))}</div>
    <div class="boxscore-bowl-meta">{year} Bowl Season &nbsp; | &nbsp; Week {week} Box Score</div>
  </div>
  <div></div>
</div>
"""


def render_boxscore_rivalry_masthead(rivalry: str, compact: bool = False) -> str:
    rivalry = clean_text(rivalry)
    if not rivalry:
        return ""
    return f"""
<div class="boxscore-rivalry-masthead{' compact' if compact else ''}">
  <div class="boxscore-rivalry-kicker">Rivalry Game</div>
  <div class="boxscore-rivalry-title">{esc(rivalry)}</div>
</div>
"""


STARTER_SLOTS = [
    ("QB", ["QB"], "#ef4444"),
    ("RB", ["RB"], "#f97316"),
    ("RB", ["RB"], "#f97316"),
    ("WR", ["WR"], "#eab308"),
    ("WR", ["WR"], "#eab308"),
    ("TE", ["TE"], "#22c55e"),
    ("FLX", ["QB", "RB", "WR", "TE"], "#7dd3fc"),
    ("FLX", ["QB", "RB", "WR", "TE"], "#7dd3fc"),
]
BOXSCORE_STATS = [
    ("Pass Yds", 80, 390),
    ("Pass TD", 0, 4),
    ("2PC", 0, 2),
    ("Int", 0, 3),
    ("Rush Yds", 0, 145),
    ("Rush TD", 0, 3),
    ("Rec", 0, 11),
    ("Rec Yds", 0, 155),
    ("Rec TD", 0, 3),
    ("ST TD", 0, 1),
    ("FF", 0, 1),
    ("FR", 0, 1),
    ("FL", 0, 1),
    ("F TD", 0, 1),
]


def seeded_float(*parts: object, low: float = 0.0, high: float = 1.0) -> float:
    seed = "|".join(clean_text(part) for part in parts)
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    value = int(digest[:12], 16) / float(0xFFFFFFFFFFFF)
    return low + ((high - low) * value)


def boxscore_points(team: str, week: int, player: str, slot: str) -> float:
    return round(seeded_float(team, week, player, slot, low=1.8, high=28.6), 2)


def boxscore_projection(team: str, week: int, player: str, slot: str) -> float:
    return round(seeded_float(team, week, player, slot, "projection", low=4.0, high=24.0), 1)


def boxscore_total(rows: list[dict[str, object]], team: str, week: int) -> float:
    total = 0.0
    for row in rows:
        player = clean_text(row.get("player"))
        if player and player != "TBD":
            actual_points = pd.to_numeric(row.get("points"), errors="coerce")
            if not pd.isna(actual_points):
                total += float(actual_points)
    return total


def player_stat_pills(team: str, week: int, player: str, slot: str) -> str:
    if not player or player == "TBD":
        return ""

    stat_count = int(seeded_float(team, week, player, slot, "stat-count", low=2, high=5.99))
    stats = sorted(
        BOXSCORE_STATS,
        key=lambda stat: seeded_float(team, week, player, slot, stat[0], "stat-order"),
    )[:stat_count]
    pills = []
    for label, low, high in stats:
        value = int(round(seeded_float(team, week, player, slot, label, low=low, high=high)))
        if value == 0 and label not in {"Int", "FL"}:
            value = 1
        pills.append(f'<span class="boxscore-stat-pill">{esc(label)}: {value}</span>')
    return f'<div class="boxscore-stat-row">{"".join(pills)}</div>'


def team_boxscore_players(rosters: pd.DataFrame, team: str) -> dict[str, list[dict[str, object]]]:
    team_roster = rosters.loc[rosters["team_name"].eq(team)].copy()
    if team_roster.empty:
        return {"Starters": [], "Bench": [], "Injured Reserve": [], "Taxi": []}

    team_roster["status_sort"] = team_roster["roster_spot"].map(ROSTER_STATUS_ORDER).fillna(9)
    team_roster = team_roster.sort_values(["status_sort", "position", "player_name"], na_position="last")
    starters_pool = team_roster.loc[team_roster["roster_spot"].eq("Starter")].copy()
    used_indexes: set[int] = set()
    starters = []

    for slot, eligible_positions, color in STARTER_SLOTS:
        available = starters_pool.loc[
            starters_pool["position"].isin(eligible_positions)
            & ~starters_pool.index.isin(used_indexes)
        ]
        if available.empty:
            starters.append(
                {
                    "player": "TBD",
                    "position": "",
                    "slot": slot,
                    "color": color,
                }
            )
            continue

        player = available.iloc[0]
        used_indexes.add(int(player.name))
        starters.append(
            {
                "player": clean_text(player.get("player_name"), "TBD"),
                "position": clean_text(player.get("position")),
                "slot": slot,
                "color": color,
            }
        )

    groups = {"Starters": starters, "Bench": [], "Injured Reserve": [], "Taxi": []}
    status_labels = {
        "Bench": "Bench",
        "Reserve": "Injured Reserve",
        "Taxi": "Taxi",
    }
    for roster_spot, label in status_labels.items():
        rows = team_roster.loc[team_roster["roster_spot"].eq(roster_spot)].copy()
        for _, row in rows.iterrows():
            groups[label].append(
                {
                    "player": clean_text(row.get("player_name"), "TBD"),
                    "position": clean_text(row.get("position")),
                    "slot": "",
                    "color": "#e5e7eb",
                }
            )

    return groups


def team_boxscore_from_starters(starters: pd.DataFrame, team: str, week: int) -> dict[str, list[dict[str, object]]]:
    groups = {"Starters": [], "Bench": [], "Injured Reserve": [], "Taxi": []}
    if starters.empty:
        return groups

    rows = starters.loc[
        starters["Team"].astype(str).eq(team)
        & pd.to_numeric(starters["Week"], errors="coerce").eq(week)
    ].copy()
    if rows.empty:
        return groups

    position_order = {"QB": 0, "RB": 1, "WR": 2, "TE": 3}
    rows["position_sort"] = rows["Position"].map(position_order).fillna(9)
    rows = rows.sort_values(["position_sort", "Player"], na_position="last")
    if "RosterSpot" in rows.columns and rows["RosterSpot"].notna().any():
        starter_rows = rows.loc[rows["RosterSpot"].astype(str).eq("Starter")].copy()
    else:
        starter_rows = rows.copy()
    available = starter_rows.to_dict("records")
    used_indexes: set[int] = set()

    def take_player(slot: str, eligible_positions: list[str], color: str) -> dict[str, object]:
        for index, player in enumerate(available):
            if index in used_indexes:
                continue
            if clean_text(player.get("Position")) in eligible_positions:
                used_indexes.add(index)
                return {
                    "player": clean_text(player.get("Player"), "TBD"),
                    "position": clean_text(player.get("Position")),
                    "slot": slot,
                    "color": color,
                    "points": player.get("Points"),
                }
        return {"player": "TBD", "position": "", "slot": slot, "color": color, "points": pd.NA}

    for slot, eligible_positions, color in STARTER_SLOTS:
        groups["Starters"].append(take_player(slot, eligible_positions, color))

    status_labels = {
        "Bench": "Bench",
        "Reserve": "Injured Reserve",
        "Taxi": "Taxi",
    }
    if "RosterSpot" in rows.columns:
        for roster_spot, label in status_labels.items():
            group_rows = rows.loc[rows["RosterSpot"].astype(str).eq(roster_spot)]
            for _, player in group_rows.iterrows():
                groups[label].append(
                    {
                        "player": clean_text(player.get("Player"), "TBD"),
                        "position": clean_text(player.get("Position")),
                        "slot": "",
                        "color": "#e5e7eb",
                        "points": player.get("Points"),
                    }
                )

    return groups


def starter_points_for_team_week(starters: pd.DataFrame, team: str, week: int) -> Optional[float]:
    if starters.empty or not {"Team", "Week", "Points"}.issubset(starters.columns):
        return None

    rows = starters.loc[
        starters["Team"].astype(str).eq(team)
        & pd.to_numeric(starters["Week"], errors="coerce").eq(week)
    ].copy()
    if rows.empty:
        return None

    if "TeamPoints" in rows.columns:
        team_points = pd.to_numeric(rows["TeamPoints"], errors="coerce").dropna()
        if not team_points.empty:
            return float(team_points.iloc[0])

    points = pd.to_numeric(rows["Points"], errors="coerce").sum(min_count=1)
    if pd.isna(points):
        return None
    return float(points)


@st.cache_data(show_spinner="Calculating starter scores...", max_entries=16)
def starter_score_lookup(starters: pd.DataFrame) -> dict[tuple[str, int], float]:
    if starters.empty or not {"Team", "Week", "Points"}.issubset(starters.columns):
        return {}

    rows = starters.copy()
    rows["Week"] = pd.to_numeric(rows["Week"], errors="coerce")
    rows["Points"] = pd.to_numeric(rows["Points"], errors="coerce")
    rows = rows.dropna(subset=["Team", "Week"])
    starter_rows = rows
    if "RosterSpot" in rows.columns and rows["RosterSpot"].notna().any():
        starter_rows = rows.loc[rows["RosterSpot"].astype(str).eq("Starter")].copy()

    group_columns = ["Team", "Week"]
    if "TeamPoints" in rows.columns:
        rows["TeamPoints"] = pd.to_numeric(rows["TeamPoints"], errors="coerce")
        official = (
            rows.dropna(subset=["TeamPoints"])
            .groupby(group_columns, dropna=False)["TeamPoints"]
            .first()
        )
    else:
        official = pd.Series(dtype=float)

    player_sums = starter_rows.groupby(group_columns, dropna=False)["Points"].sum(min_count=1)
    lookup = {}
    for team_week, points in player_sums.items():
        official_points = official.get(team_week, pd.NA)
        final_points = official_points if not pd.isna(official_points) else points
        if not pd.isna(final_points):
            lookup[(match_key(team_week[0]), int(team_week[1]))] = float(final_points)
    return lookup


@st.cache_data(show_spinner="Applying season ownership...", max_entries=8)
def apply_season_owners(schools: pd.DataFrame, season: int) -> pd.DataFrame:
    schools = schools.copy()
    expected = f"{season}owner"
    owner_column = next(
        (
            column
            for column in schools.columns
            if "".join(character for character in str(column).casefold() if character.isalnum())
            == expected
        ),
        None,
    )
    schools["Owner"] = schools[owner_column].fillna("").astype(str).str.strip() if owner_column else ""
    return schools


def nickname_owner(nickname: object, owner: object) -> str:
    values = [clean_text(nickname), clean_text(owner)]
    return " · ".join(value for value in values if value)


def boxscore_team_header(
    team: str,
    teams: dict[str, dict[str, str]],
    ranks: dict[str, int],
    record: str,
    side: str = "left",
) -> str:
    info = teams.get(team, {})
    logo = clean_text(info.get("logo"))
    nickname = clean_text(info.get("nickname"))
    color = esc(info.get("color"), "#1a2030")
    rank = rank_for_team(team, ranks)
    return f"""
<div class="boxscore-team-panel {side}" style="--team-color:{color};">
  {f'<img src="{esc(logo)}" alt="{esc(team)}">' if logo and side == 'left' else ''}
  <div>
    {f'<span class="boxscore-rank">No. {rank}</span>' if rank is not None and rank <= 25 else ''}
    <div class="boxscore-team-name">{esc(team)}</div>
    <div class="boxscore-team-sub">{esc(nickname)}</div>
    {f'<div class="boxscore-record">{esc(record)}</div>' if record else ''}
  </div>
  {f'<img src="{esc(logo)}" alt="{esc(team)}">' if logo and side == 'right' else ''}
</div>
"""


def boxscore_rows_html(
    left_rows: list[dict[str, object]],
    right_rows: list[dict[str, object]],
    left_team: str,
    right_team: str,
    week: int,
    include_total: bool = True,
) -> str:
    row_count = max(len(left_rows), len(right_rows))
    rows = []
    left_total = 0.0
    right_total = 0.0

    for index in range(row_count):
        left = left_rows[index] if index < len(left_rows) else {"player": "", "slot": "", "color": "#e5e7eb"}
        right = right_rows[index] if index < len(right_rows) else {"player": "", "slot": "", "color": "#e5e7eb"}
        slot = clean_text(left.get("slot")) or clean_text(right.get("slot"))
        color = clean_text(left.get("color"), clean_text(right.get("color"), "#e5e7eb"))
        left_player = clean_text(left.get("player"))
        right_player = clean_text(right.get("player"))
        left_actual = pd.to_numeric(left.get("points"), errors="coerce")
        right_actual = pd.to_numeric(right.get("points"), errors="coerce")
        left_points = float(left_actual) if not pd.isna(left_actual) else None
        right_points = float(right_actual) if not pd.isna(right_actual) else None
        left_total += left_points or 0.0
        right_total += right_points or 0.0
        left_player_html = (
            f"""
    <div class="boxscore-player-wrap">
      <img class="boxscore-headshot" src="{esc(player_picture(left_player))}" alt="{esc(left_player)}" onerror="{player_picture_fallback()}">
      <div>
        <div class="boxscore-player-name">{esc(left_player)}</div>
      </div>
    </div>
"""
            if left_player
            else ""
        )
        right_player_html = (
            f"""
    <div class="boxscore-player-wrap">
      <div>
        <div class="boxscore-player-name">{esc(right_player)}</div>
      </div>
      <img class="boxscore-headshot" src="{esc(player_picture(right_player))}" alt="{esc(right_player)}" onerror="{player_picture_fallback()}">
    </div>
"""
            if right_player
            else ""
        )
        left_points_html = (
            (f"{left_points:.2f}" if left_points is not None else "-") if left_player else ""
        )
        right_points_html = (
            (f"{right_points:.2f}" if right_points is not None else "-") if right_player else ""
        )
        rows.append(
            f"""
<tr>
  <td class="boxscore-player-left">{left_player_html}</td>
  <td class="boxscore-points">{left_points_html}</td>
  <td class="boxscore-slot"><span class="slot-pill" style="background:{esc(color)};">{esc(slot)}</span></td>
  <td class="boxscore-points">{right_points_html}</td>
  <td class="boxscore-player-right">{right_player_html}</td>
</tr>
"""
        )

    if include_total:
        rows.append(
            f"""
<tr class="boxscore-total">
  <td class="boxscore-player-left">Total</td>
  <td class="boxscore-points">{left_total:.2f}</td>
  <td class="boxscore-slot">Total</td>
  <td class="boxscore-points">{right_total:.2f}</td>
  <td class="boxscore-player-right">Total</td>
</tr>
"""
        )
    return "".join(rows)


def mobile_boxscore_team_html(
    team: str,
    groups: dict[str, list[dict[str, object]]],
    teams: dict[str, dict[str, str]],
    total: float,
    record: str,
) -> str:
    info = teams.get(team, {})
    logo = clean_text(info.get("logo"))
    color = esc(info.get("color"), "#1a2030")
    sections = []
    for section_name in ("Starters", "Bench", "Injured Reserve", "Taxi"):
        section_rows = groups.get(section_name, [])
        if not section_rows:
            continue
        player_rows = []
        for row in section_rows:
            player = clean_text(row.get("player"), "TBD")
            position = clean_text(row.get("slot")) or clean_text(row.get("position")) or "—"
            points = pd.to_numeric(row.get("points"), errors="coerce")
            points_text = "-" if pd.isna(points) else f"{float(points):.2f}"
            player_rows.append(
                f"""
<div class="mobile-lineup-row">
  <span class="mobile-lineup-position">{esc(position)}</span>
  <span class="mobile-lineup-player">{esc(player)}</span>
  <span class="mobile-lineup-points">{points_text}</span>
</div>
"""
            )
        sections.append(
            f"""
<div class="mobile-lineup-section">
  <div class="mobile-lineup-section-title">{esc(section_name)}</div>
  {''.join(player_rows)}
</div>
"""
        )

    return f"""
<div class="mobile-lineup-team" style="--team-color:{color};">
  <div class="mobile-lineup-team-head">
    {f'<img src="{esc(logo)}" alt="{esc(team)}">' if logo else ''}
    <div>
      <div class="mobile-lineup-team-name">{esc(team)}</div>
      {f'<div class="mobile-lineup-record">{esc(record)}</div>' if record else ''}
    </div>
    <div class="mobile-lineup-total">{total:.2f}</div>
  </div>
  {''.join(sections)}
</div>
"""


@st.dialog("Box Score", width="large")
def render_box_score_dialog(
    game: dict[str, object],
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    rankings: Optional[pd.DataFrame],
    rosters: pd.DataFrame,
    starters: pd.DataFrame,
    bowls: Optional[pd.DataFrame] = None,
) -> None:
    week = int(game["Week"]) if not pd.isna(game.get("Week")) else 0
    year = int(game["Year"]) if not pd.isna(game.get("Year")) else 0
    team_a = clean_text(game.get("TeamA"))
    team_b = clean_text(game.get("TeamB"))
    bowl = bowl_for_notes(game.get("Notes"), bowls)
    rivalry = rivalry_name(game)
    teams = team_lookup(schools)
    ranks = schedule_ap_top25(rankings, week)
    team_a_color = clean_text(teams.get(team_a, {}).get("color"), "#1a2030")
    team_b_color = clean_text(teams.get(team_b, {}).get("color"), "#c8102e")
    team_a_rows = team_boxscore_from_starters(starters, team_a, week)
    team_b_rows = team_boxscore_from_starters(starters, team_b, week)
    if not team_a_rows["Starters"]:
        team_a_rows = team_boxscore_players(rosters, team_a)
    if not team_b_rows["Starters"]:
        team_b_rows = team_boxscore_players(rosters, team_b)
    team_a_total = boxscore_total(team_a_rows["Starters"], team_a, week)
    team_b_total = boxscore_total(team_b_rows["Starters"], team_b, week)
    record_week = max(week - 1, 0)
    record_for_game = (
        npl_record_through_week if clean_text(game.get("Tier")) else team_record_through_week
    )
    team_a_record = record_for_game(schedule, scores, schools, team_a, record_week)
    team_b_record = record_for_game(schedule, scores, schools, team_b, record_week)

    sections = []
    for section_name, include_total in [
        ("Starters", True),
        ("Bench", False),
        ("Injured Reserve", False),
        ("Taxi", False),
    ]:
        left_section = team_a_rows.get(section_name, [])
        right_section = team_b_rows.get(section_name, [])
        if section_name != "Starters" and not left_section and not right_section:
            continue

        rows_html = boxscore_rows_html(
            left_section,
            right_section,
            team_a,
            team_b,
            week,
            include_total=include_total,
        )
        sections.append(
            f"""
<div class="boxscore-section-title">{esc(section_name)}</div>
<table class="boxscore-table">
  <thead>
    <tr>
      <th>{esc(team_a)}</th>
      <th>Points</th>
      <th>Position</th>
      <th>Points</th>
      <th>{esc(team_b)}</th>
    </tr>
  </thead>
  <tbody>{rows_html}</tbody>
</table>
"""
        )

    mobile_lineups = (
        mobile_boxscore_team_html(team_a, team_a_rows, teams, team_a_total, team_a_record)
        + mobile_boxscore_team_html(team_b, team_b_rows, teams, team_b_total, team_b_record)
    )

    st.html(
        f"""
{render_boxscore_bowl_masthead(bowl, year, week)}
{render_boxscore_rivalry_masthead(rivalry, compact=bool(bowl))}
<div class="boxscore-matchup-card">
  <div class="boxscore-matchup-top">
    {boxscore_team_header(team_a, teams, ranks, team_a_record, "left")}
    <div class="boxscore-center">
      <div class="boxscore-week-label">Matchup</div>
      <div class="boxscore-week-number">W{week}</div>
      <div class="boxscore-vs">VS</div>
    </div>
    {boxscore_team_header(team_b, teams, ranks, team_b_record, "right")}
  </div>
  <div class="boxscore-score-row">
    <div class="boxscore-score-cell" style="--team-color:{esc(team_a_color)};">
      <div class="boxscore-score-label">Total Score</div>
    <div class="boxscore-score-value">{team_a_total:.2f}</div>
    </div>
    <div class="boxscore-score-mid"></div>
    <div class="boxscore-score-cell right" style="--team-color:{esc(team_b_color)};">
      <div class="boxscore-score-label">Total Score</div>
      <div class="boxscore-score-value">{team_b_total:.2f}</div>
    </div>
  </div>
</div>
<div class="boxscore-desktop-lineups">{''.join(sections)}</div>
<div class="boxscore-mobile-lineups">{mobile_lineups}</div>
"""
    )


@loading_spinner("Loading schedule and matchup details...")
def render_schedule_cards(
    games: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    rankings: Optional[pd.DataFrame] = None,
    rosters: Optional[pd.DataFrame] = None,
    starters: Optional[pd.DataFrame] = None,
    bowls: Optional[pd.DataFrame] = None,
    schedule_context: Optional[pd.DataFrame] = None,
    empty_label: str = "No games found",
    stacked: bool = False,
    sort_by_rank: bool = True,
    align_cards: bool = False,
    key_prefix: str = "schedule",
) -> None:
    if games.empty:
        st.html(
            f"""
<div class="empty-state">
  <img src="{LEAGUE_LOGO}" alt="{esc(LEAGUE_NAME)}">
  <div class="empty-sub">Schedule</div>
  <div class="empty-title">{esc(empty_label)}</div>
</div>
"""
        )
        return

    teams = team_lookup(schools)
    scores_by_team_week = score_lookup(scores)
    full_schedule = schedule_context if schedule_context is not None else games
    safe_starters = starters if starters is not None else pd.DataFrame()
    starter_scores_by_team_week = starter_score_lookup(safe_starters)
    games = games.copy()
    games["_team_b_sort"] = games["TeamB"].map(lambda value: clean_text(value).casefold())
    games["_team_a_sort"] = games["TeamA"].map(lambda value: clean_text(value).casefold())
    games["_week_sort"] = pd.to_numeric(games["Week"], errors="coerce").fillna(0)
    if sort_by_rank:
        games["_rank_sort"] = games.apply(lambda row: schedule_game_rank_sort(row, rankings), axis=1)
        games = games.sort_values(
            ["_rank_sort", "_team_b_sort", "_team_a_sort", "_week_sort"],
            na_position="last",
        )
    else:
        games = games.sort_values(
            ["_week_sort", "_team_b_sort", "_team_a_sort"],
            na_position="last",
        )

    rendered_games = list(games.iterrows())
    if stacked:
        card_slots = [st.container() for _ in rendered_games]
    else:
        card_slots = []
        for start in range(0, len(rendered_games), 3):
            columns = st.columns(3)
            card_slots.extend(columns[: len(rendered_games) - start])

    safe_rosters = rosters if rosters is not None else pd.DataFrame()
    for game_number, (slot_container, (game_index, game)) in enumerate(zip(card_slots, rendered_games)):
        week = int(game["Week"]) if not pd.isna(game.get("Week")) else 0
        team_a = clean_text(game.get("TeamA"))
        team_b = clean_text(game.get("TeamB"))
        notes = clean_text(game.get("Notes"))
        bowl = bowl_for_notes(notes, bowls)
        rivalry = rivalry_name(game)
        npl_badge = "NPL" if clean_text(game.get("Tier")) else ""
        is_conference = bool(game.get("Conference", False))
        score_a = starter_scores_by_team_week.get((match_key(team_a), week))
        score_b = starter_scores_by_team_week.get((match_key(team_b), week))
        if score_a is None:
            score_a = scores_by_team_week.get((match_key(team_a), week))
        if score_b is None:
            score_b = scores_by_team_week.get((match_key(team_b), week))
        badge = "Bowl Game" if bowl else ("Rivalry" if rivalry else (npl_badge or ("Conference" if is_conference else "Non-Conf")))
        game_ranks = schedule_ap_top25(rankings, week)
        record_week = max(week - 1, 0)
        record_for_game = npl_record_through_week if npl_badge else team_record_through_week
        team_a_record = record_for_game(full_schedule, scores, schools, team_a, record_week)
        team_b_record = record_for_game(full_schedule, scores, schools, team_b, record_week)
        if bowl:
            rivalry_note = (
                f'<div class="schedule-rivalry-note">{render_rivalry_pill(rivalry)}</div>'
                if rivalry
                else ""
            )
            event_html = f"{render_bowl_banner(bowl)}{rivalry_note}"
        elif rivalry:
            event_html = render_rivalry_banner(rivalry)
        elif align_cards:
            event_html = '<div class="schedule-event-placeholder"></div>'
        else:
            event_html = ""
        notes_html = (
            f'<div class="schedule-notes">{esc(notes)}</div>'
            if notes and match_key(notes) != match_key(bowl.get("name"))
            else ('<div class="schedule-notes schedule-notes-empty">&nbsp;</div>' if align_cards else "")
        )

        with slot_container:
            st.html(
                f"""
<div class="schedule-card{' bowl-game' if bowl else ''}{' rivalry-game' if rivalry else ''}{' align-card' if align_cards else ''}">
  <div class="schedule-card-top">
    <div class="week-chip">Week {week}</div>
    <div class="game-badge">{badge}</div>
  </div>
  {event_html}
  {render_matchup_team(team_a, week, score_a, score_b, teams, game_ranks, team_a_record)}
  {render_matchup_team(team_b, week, score_b, score_a, teams, game_ranks, team_b_record)}
  {notes_html}
</div>
"""
            )
            _, button_col = st.columns([0.66, 0.34])
            with button_col:
                if st.button(
                    "View Box Score",
                    key=(
                        f"{key_prefix}_box_score_{week}_{game_index}_{game_number}_"
                        f"{match_key(team_a)}_{match_key(team_b)}"
                    ),
                    width="stretch",
                ):
                    render_box_score_dialog(
                        game.to_dict(),
                        full_schedule,
                        scores,
                        schools,
                        rankings,
                        safe_rosters,
                        safe_starters,
                        bowls,
                    )
            st.html('<div class="schedule-card-divider"></div>')


def schedule_weeks(schedule: pd.DataFrame) -> list[int]:
    if schedule.empty or "Week" not in schedule.columns:
        return []
    return sorted(
        int(week)
        for week in schedule["Week"].dropna().unique()
        if int(week) > 0
    )


def ranking_weeks(rankings: pd.DataFrame) -> list[int]:
    if rankings.empty or "Week" not in rankings.columns:
        return []
    return sorted(
        int(week)
        for week in rankings["Week"].dropna().unique()
        if int(week) >= 0
    )


def week_label(week: int) -> str:
    return f"Week {week}"


@st.cache_data(show_spinner="Filtering season data...", max_entries=32)
def filter_by_season(df: pd.DataFrame, season: int) -> pd.DataFrame:
    if df.empty or "Year" not in df.columns:
        return df.copy()
    return df.loc[pd.to_numeric(df["Year"], errors="coerce").eq(season)].copy()


def combine_schedule_frames(*frames: pd.DataFrame) -> pd.DataFrame:
    schedules = [frame.copy() for frame in frames if frame is not None and not frame.empty]
    if not schedules:
        return pd.DataFrame(columns=["Year", "Week", "TeamA", "TeamB", "Conference", "Notes", "Rivalry"])
    return pd.concat(schedules, ignore_index=True, sort=False)


@st.cache_data(show_spinner="Aggregating weekly scores...", max_entries=16)
def aggregate_scores_from_starters(
    starters: pd.DataFrame,
    fallback_scores: pd.DataFrame,
    cache_version: str = STANDINGS_CACHE_VERSION,
) -> pd.DataFrame:
    del cache_version
    if starters.empty or not {"Team", "Week", "Points"}.issubset(starters.columns):
        return fallback_scores.copy()

    starter_scores = starters.copy()
    starter_scores["Points"] = pd.to_numeric(starter_scores["Points"], errors="coerce")
    if "TeamPoints" in starter_scores.columns:
        starter_scores["TeamPoints"] = pd.to_numeric(starter_scores["TeamPoints"], errors="coerce")
    starter_scores["Week"] = pd.to_numeric(starter_scores["Week"], errors="coerce")
    starter_scores = starter_scores.dropna(subset=["Team", "Week"])
    if starter_scores.empty:
        return fallback_scores.copy()

    group_columns = ["Team", "Week"]
    if "Year" in starter_scores.columns:
        group_columns.insert(0, "Year")

    if "TeamPoints" in starter_scores.columns and pd.to_numeric(starter_scores["TeamPoints"], errors="coerce").notna().any():
        starter_scores["TeamPoints"] = pd.to_numeric(starter_scores["TeamPoints"], errors="coerce")
        scores = (
            starter_scores.dropna(subset=["TeamPoints"])
            .groupby(group_columns, dropna=False)["TeamPoints"]
            .first()
            .reset_index()
            .rename(columns={"TeamPoints": "Points"})
        )
    else:
        if "RosterSpot" in starter_scores.columns and starter_scores["RosterSpot"].notna().any():
            starter_scores = starter_scores.loc[
                starter_scores["RosterSpot"].astype(str).eq("Starter")
            ].copy()
        scores = (
            starter_scores.groupby(group_columns, dropna=False)["Points"]
            .sum(min_count=1)
            .reset_index()
        )
    scores = scores.dropna(subset=["Points"]).copy()
    scores = scores.loc[pd.to_numeric(scores["Points"], errors="coerce").fillna(0).ne(0)]
    return scores.reset_index(drop=True)


def build_scores_table(scores: pd.DataFrame, schools: pd.DataFrame, week: int) -> pd.DataFrame:
    """Rank every school by its selected weekly score."""
    teams = (
        schools[["School", "Conference"]]
        .dropna(subset=["School", "Conference"])
        .drop_duplicates("School")
        .rename(columns={"School": "Team"})
        .copy()
    )
    teams["Group"] = np.where(
        teams["Conference"].isin(SUPERFLEX_CONFERENCES), "Power 6", "Group of 6"
    )
    available = scores.copy()
    available["Week"] = pd.to_numeric(available["Week"], errors="coerce")
    available["Points"] = pd.to_numeric(available["Points"], errors="coerce")
    available = available.loc[available["Week"].eq(int(week))]
    points = available.groupby("Team")["Points"].first()
    teams["Pts"] = teams["Team"].map(points)
    teams = teams.sort_values(["Pts", "Team"], ascending=[False, True], na_position="last")
    scored = teams["Pts"].notna()
    teams["Rk"] = pd.Series(pd.NA, index=teams.index, dtype="Int64")
    teams.loc[scored, "Rk"] = range(1, int(scored.sum()) + 1)
    teams["Conf Rk"] = pd.Series(pd.NA, index=teams.index, dtype="Int64")
    teams["Group Rk"] = pd.Series(pd.NA, index=teams.index, dtype="Int64")
    teams.loc[scored, "Conf Rk"] = (
        teams.loc[scored].groupby("Conference").cumcount() + 1
    ).to_numpy()
    teams.loc[scored, "Group Rk"] = (
        teams.loc[scored].groupby("Group").cumcount() + 1
    ).to_numpy()
    return teams[["Team", "Pts", "Rk", "Conf Rk", "Group Rk"]].reset_index(drop=True)


def render_scores_board(
    score_table: pd.DataFrame,
    schools: pd.DataFrame,
    week: int,
    search: str = "",
    order: str = "Highest first",
) -> None:
    """Render a branded, scrollable league-wide scoring leaderboard."""
    teams = team_lookup(schools)
    scored = score_table.loc[score_table["Pts"].notna()]
    week_title = f"Week {week:02d}"

    def team_identity(team: object) -> tuple[str, str, str, str, str]:
        info = team_info_from_lookup(teams, team)
        color = clean_text(info.get("color"), "#1a2030")
        if not re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", color):
            color = "#1a2030"
        conference = clean_text(info.get("conference"), "Independent")
        group = "Power 6" if conference in SUPERFLEX_CONFERENCES else "Group of 6"
        return color, clean_text(info.get("logo")), clean_text(info.get("nickname")), conference, group

    def feature_card(label: str, row: Optional[pd.Series], average: bool = False) -> str:
        if row is None:
            return f'<div class="scores-feature"><span class="scores-feature-label">{esc(label)}</span><strong>—</strong><small>Awaiting final scores</small></div>'
        color, logo, _, conference, _ = team_identity(row["Team"])
        if average:
            color, logo, subtitle = "#c8102e", "", "All scored programs"
        else:
            subtitle = f'{row["Team"]} · {conference}'
        score_text = f'{float(row["Pts"]):,.2f}'
        return f'''
<div class="scores-feature" style="--team-color:{esc(color)};">
  <span class="scores-feature-label">{esc(label)}</span>
  <div class="scores-feature-main">
    {img_tag(logo, row["Team"], "scores-feature-logo") if not average else ''}
    <div><strong>{score_text}</strong><small>{esc(subtitle)}</small></div>
  </div>
</div>'''

    highest = scored.iloc[0] if not scored.empty else None
    lowest = scored.iloc[-1] if not scored.empty else None
    average_row = pd.Series({"Team": "League Average", "Pts": scored["Pts"].mean()}) if not scored.empty else None
    feature_html = "".join(
        [
            feature_card("Highest scorer", highest),
            feature_card("League average", average_row, average=True),
            feature_card("Lowest scorer", lowest),
        ]
    )

    display = score_table.copy()
    query = search.strip().casefold()
    if query:
        display = display.loc[
            display["Team"].map(
                lambda name: query in " ".join(
                    [str(name), *team_identity(name)[2:]]
                ).casefold()
            )
        ]
    if order == "Lowest first":
        display = display.sort_values(["Pts", "Team"], ascending=[True, True], na_position="last")

    max_points = float(scored["Pts"].max()) if not scored.empty else 0.0
    average_points = float(scored["Pts"].mean()) if not scored.empty else None
    average_marker = (
        '<tr class="scores-average-marker"><td colspan="5">'
        '<div class="scores-average-content"><span>League average</span>'
        f'<strong>{average_points:,.2f} pts</strong><small>{len(scored)} scored teams</small>'
        '</div></td></tr>'
        if average_points is not None and not query else ""
    )
    marker_inserted = False
    rows = []
    for _, row in display.iterrows():
        team = clean_text(row["Team"])
        color, logo, nickname, conference, group = team_identity(team)
        rank = int(row["Rk"]) if pd.notna(row["Rk"]) else None
        rank_class = f"scores-rank-{rank}" if rank is not None and rank <= 3 else ""
        points = float(row["Pts"]) if pd.notna(row["Pts"]) else None
        if average_marker and not marker_inserted and (
            points is None
            or (order == "Lowest first" and points > average_points)
            or (order != "Lowest first" and points < average_points)
        ):
            rows.append(average_marker)
            marker_inserted = True
        points_label = f"{points:,.2f}" if points is not None else "—"
        bar_width = max(0.0, min(100.0, points / max_points * 100)) if points is not None and max_points else 0.0
        conf_rank = str(int(row["Conf Rk"])) if pd.notna(row["Conf Rk"]) else "—"
        group_rank = str(int(row["Group Rk"])) if pd.notna(row["Group Rk"]) else "—"
        rows.append(
            f'''
<tr style="--team-color:{esc(color)};">
  <td><span class="scores-rank {rank_class}">{rank if rank is not None else '—'}</span></td>
  <td><div class="scores-team-cell">
    {img_tag(logo, team, "scores-team-logo")}
    <div class="scores-team-copy">
      <strong>{esc(team)}</strong>
      <span>{esc(nickname) + ' · ' if nickname else ''}{esc(conference)} <em>{esc(group)}</em></span>
    </div>
  </div></td>
  <td><div class="scores-points"><strong>{points_label}</strong><span class="scores-points-bar"><i style="width:{bar_width:.1f}%"></i></span></div></td>
  <td><span class="scores-scope-rank">{conf_rank}</span></td>
  <td><span class="scores-scope-rank">{group_rank}</span></td>
</tr>'''
        )
    if average_marker and not marker_inserted:
        rows.append(average_marker)
    body = "".join(rows) if rows else '<tr><td class="scores-no-results" colspan="5">No teams match that search.</td></tr>'
    st.html(
        f'''
<section class="scores-shell">
  <div class="scores-hero">
    <div class="scores-hero-heading">
      <div><span class="scores-eyebrow">NCAA / NFL Crossover · Scoring Central</span>
        <h2>{esc(week_title)} <span>Leaderboard</span></h2>
        <p>Every program. Every point. One league-wide scoreboard.</p></div>
      <div class="scores-hero-count"><strong>{len(scored) if not scored.empty else 0}</strong><span>of {len(score_table)} teams scored</span></div>
    </div>
    <div class="scores-feature-grid">{feature_html}</div>
  </div>
  <div class="scores-board">
    <div class="scores-board-label"><span>Full scoreboard</span><small>Showing {len(display)} of {len(score_table)} teams · {esc(order)}</small></div>
    <div class="scores-board-scroll">
      <table class="scores-table">
        <colgroup><col class="scores-col-rank"><col class="scores-col-team"><col class="scores-col-points"><col class="scores-col-scope"><col class="scores-col-scope"></colgroup>
        <thead><tr><th>Rk</th><th>Team</th><th>Pts</th><th>Conf Rk</th><th>Group Rk</th></tr></thead>
        <tbody>{body}</tbody>
      </table>
    </div>
  </div>
</section>'''
    )


def render_scores_charts(score_table: pd.DataFrame, schools: pd.DataFrame) -> None:
    """Compare the scoring curves within each group and conference."""
    school_conferences = schools[["School", "Conference"]].drop_duplicates("School")
    chart_data = score_table.merge(
        school_conferences,
        left_on="Team",
        right_on="School",
        how="left",
    ).drop(columns="School")
    chart_data = chart_data.dropna(subset=["Pts", "Conf Rk", "Group Rk", "Conference"]).copy()
    if chart_data.empty:
        st.info("Scoring curves will appear once teams have scored this week.")
        return

    chart_data["Pts"] = chart_data["Pts"].astype(float)
    chart_data["Conf Rk"] = chart_data["Conf Rk"].astype(int)
    chart_data["Group Rk"] = chart_data["Group Rk"].astype(int)
    chart_data["Group"] = np.where(
        chart_data["Conference"].isin(SUPERFLEX_CONFERENCES), "Power 6", "Group of 6"
    )
    chart_data["PointLabel"] = chart_data.apply(
        lambda row: f'{row["Team"]} · {row["Pts"]:,.2f} pts', axis=1
    )
    y_max = max(20, int(np.ceil(chart_data["Pts"].max() / 20) * 20) + 20)
    y_axis = alt.Axis(
        title="Points scored",
        labelFont="Rajdhani",
        labelFontSize=13,
        titleFont="Barlow Condensed",
        titleFontSize=16,
        titlePadding=14,
        labelColor="#475569",
        titleColor="#334155",
        gridColor="#e9edf3",
        domain=False,
        tickColor="#cbd5e1",
    )
    x_axis_style = dict(
        labelFont="Rajdhani",
        labelFontSize=13,
        titleFont="Barlow Condensed",
        titleFontSize=16,
        titlePadding=12,
        labelColor="#475569",
        titleColor="#334155",
        grid=False,
        tickColor="#cbd5e1",
        domainColor="#cbd5e1",
    )

    def chart_base(rank_field: str, rank_max: int, rank_ticks: list[int], tooltip_label: str) -> alt.Chart:
        return alt.Chart(chart_data).encode(
            x=alt.X(
                f"{rank_field}:Q",
                title=tooltip_label,
                scale=alt.Scale(domain=[1, rank_max], nice=False),
                axis=alt.Axis(values=rank_ticks, **x_axis_style),
            ),
            y=alt.Y("Pts:Q", scale=alt.Scale(domain=[0, y_max]), axis=y_axis),
            tooltip=[
                alt.Tooltip("Team:N", title="Team"),
                alt.Tooltip("Pts:Q", title="Points", format=",.2f"),
                alt.Tooltip("Conference:N", title="Conference"),
                alt.Tooltip("Group:N", title="Group"),
                alt.Tooltip(f"{rank_field}:Q", title=tooltip_label),
            ],
        )

    average_rule = alt.Chart(
        pd.DataFrame({"LeagueAverage": [float(chart_data["Pts"].mean())]})
    ).mark_rule(color="#c8102e", strokeDash=[5, 5], strokeWidth=1.5, opacity=0.55).encode(
        y="LeagueAverage:Q"
    )

    group_base = chart_base("Group Rk", 72, [1, 12, 24, 36, 48, 60, 72], "Group rank")
    group_color = alt.Color(
        "Group:N",
        scale=alt.Scale(domain=["Power 6", "Group of 6"], range=["#c8102e", "#2563eb"]),
        legend=alt.Legend(
            title=None, orient="bottom", labelFont="Barlow Condensed", labelFontSize=16,
            labelColor="#334155", symbolStrokeWidth=4, symbolSize=150,
        ),
    )
    group_hover = alt.selection_point(
        name="group_score_hover", fields=["Team"], on="pointerover", nearest=True,
        empty=False, clear="pointerout",
    )
    group_line = group_base.mark_line(strokeWidth=4, interpolate="monotone").encode(
        color=group_color, detail="Group:N", order=alt.Order("Group Rk:Q")
    )
    group_points = group_base.mark_circle(size=72, stroke="white", strokeWidth=1.5).encode(
        color=group_color,
        size=alt.condition(group_hover, alt.value(190), alt.value(72)),
    ).add_params(group_hover)
    group_labels = group_base.mark_text(
        dy=-16, font="Barlow Condensed", fontSize=15, fontWeight="bold", color="#111827"
    ).encode(
        text="PointLabel:N",
        opacity=alt.condition(group_hover, alt.value(1), alt.value(0)),
    )
    group_chart = (average_rule + group_line + group_points + group_labels).properties(
        height=430, background="#ffffff"
    ).configure_view(stroke=None)

    conference_colors = [
        "#b7791f", "#334d85", "#6d28d9", "#0f766e", "#c8102e", "#e45d36",
        "#15803d", "#a85516", "#0e7490", "#9333ea", "#db2777", "#475569",
    ]
    conference_color = alt.Color(
        "Conference:N",
        scale=alt.Scale(domain=LEAGUE_ROSTER_ORDER, range=conference_colors),
        legend=alt.Legend(
            title=None, orient="bottom", columns=4,
            labelFont="Barlow Condensed", labelFontSize=14,
            labelColor="#334155", symbolStrokeWidth=3, symbolSize=125,
        ),
    )
    conference_hover = alt.selection_point(
        name="conference_score_hover", fields=["Team"], on="pointerover", nearest=True,
        empty=False, clear="pointerout",
    )
    conference_focus = alt.selection_point(
        name="conference_score_focus", fields=["Conference"], bind="legend"
    )
    conference_base = chart_base("Conf Rk", 12, list(range(1, 13)), "Conference rank")
    conference_line = conference_base.mark_line(strokeWidth=3, interpolate="monotone").encode(
        color=conference_color,
        detail="Conference:N",
        order=alt.Order("Conf Rk:Q"),
        opacity=alt.condition(conference_focus, alt.value(0.95), alt.value(0.15)),
    ).add_params(conference_focus)
    conference_points = conference_base.mark_circle(
        size=78, stroke="white", strokeWidth=1.2
    ).encode(
        color=conference_color,
        size=alt.condition(conference_hover, alt.value(200), alt.value(78)),
        opacity=alt.condition(conference_focus, alt.value(1), alt.value(0.16)),
    ).add_params(conference_hover)
    conference_labels = conference_base.mark_text(
        dy=-16, font="Barlow Condensed", fontSize=15, fontWeight="bold", color="#111827"
    ).encode(
        text="PointLabel:N",
        opacity=alt.condition(conference_hover, alt.value(1), alt.value(0)),
    )
    conference_chart = (
        average_rule + conference_line + conference_points + conference_labels
    ).properties(height=560, background="#ffffff").configure_view(stroke=None)

    with st.container(border=True):
        st.html(
            '<div class="scores-chart-heading"><span>01 / Group scoring curves</span>'
            '<h3>Power 6 vs Group of 6</h3>'
            '<p>Rank 1 through 72 in each group. Hover a dot to see its team and exact score.</p></div>'
        )
        st.altair_chart(group_chart, width="stretch")
    with st.container(border=True):
        st.html(
            '<div class="scores-chart-heading"><span>02 / Conference scoring curves</span>'
            '<h3>Twelve conferences, rank by rank</h3>'
            '<p>Rank 1 through 12 in each conference. Hover a dot for the team and points; '
            'click a conference in the legend to focus its line.</p></div>'
        )
        st.altair_chart(conference_chart, width="stretch")


def filter_conference_schedule(
    schedule: pd.DataFrame,
    schools: pd.DataFrame,
    conference: str,
) -> pd.DataFrame:
    teams = team_lookup(schools)
    conference_teams = {
        team
        for team, info in teams.items()
        if clean_text(info.get("conference")) == conference
    }
    return schedule.loc[
        schedule["TeamA"].isin(conference_teams)
        | schedule["TeamB"].isin(conference_teams)
    ].copy()


@loading_spinner("Building conference schedule matrix...")
def render_conference_schedule_matrix(
    conference_schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    conference: str,
) -> None:
    teams = team_lookup(schools)
    conference_teams = sorted(
        team
        for team, info in teams.items()
        if clean_text(info.get("conference")) == conference
    )
    weeks = schedule_weeks(conference_schedule)

    if not conference_teams or not weeks:
        return

    scores_by_team_week = score_lookup(scores)
    headers = ['<th class="schedule-week-head">Week</th>']

    for team in conference_teams:
        logo = clean_text(teams.get(team, {}).get("logo"))
        if logo:
            header = f'<img src="{esc(logo)}" alt="{esc(team)}" title="{esc(team)}">'
        else:
            header = f'<span class="conf-head-label">{esc(team)}</span>'
        headers.append(f'<th class="schedule-matrix-team-head">{header}</th>')

    body_rows = []
    for week in weeks:
        week_games = conference_schedule.loc[conference_schedule["Week"].eq(week)]
        cells = [f'<td class="schedule-week-cell">Week {week}</td>']

        for team in conference_teams:
            game = week_games.loc[
                week_games["TeamA"].eq(team) | week_games["TeamB"].eq(team)
            ]

            if game.empty:
                cells.append('<td class="schedule-opponent-cell pending"><span class="schedule-bye">BYE</span></td>')
                continue

            game_row = game.iloc[0]
            team_a = clean_text(game_row.get("TeamA"))
            team_b = clean_text(game_row.get("TeamB"))
            opponent = team_b if team_a == team else team_a
            opponent_logo = clean_text(teams.get(opponent, {}).get("logo"))
            team_score = scores_by_team_week.get((match_key(team), int(week)))
            opponent_score = scores_by_team_week.get((match_key(opponent), int(week)))
            result = score_class(team_score, opponent_score)

            if opponent_logo:
                content = f'<img src="{esc(opponent_logo)}" alt="{esc(opponent)}" title="{esc(opponent)}">'
            else:
                content = f'<span class="conf-head-label">{esc(opponent)}</span>'
            rivalry = rivalry_name(game_row)
            if rivalry:
                content = f'{content}<span class="schedule-matrix-rivalry">{esc(rivalry)}</span>'

            cells.append(f'<td class="schedule-opponent-cell {result}">{content}</td>')

        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    st.html(
        f"""
<div class="schedule-matrix-wrap">
  <div class="schedule-matrix-title"><span>Schedule Grid</span><div></div></div>
  <div class="schedule-matrix-scroll">
    <table class="schedule-matrix">
      <thead><tr>{''.join(headers)}</tr></thead>
      <tbody>{''.join(body_rows)}</tbody>
    </table>
  </div>
</div>
"""
    )


@loading_spinner("Building Premier League schedule grids...")
def render_npl_schedule_matrices(
    npl_schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    starters: Optional[pd.DataFrame] = None,
) -> None:
    if npl_schedule.empty:
        npl_empty_state()
        return

    teams = team_lookup(schools)
    scores_by_team_week = score_lookup(scores)
    starter_scores_by_team_week = starter_score_lookup(starters if starters is not None else pd.DataFrame())
    display_schedule = npl_schedule_for_display(npl_schedule)

    for (tier, division), league_games in display_schedule.groupby(["Tier", "Division"], sort=True):
        league_games = league_games.copy()
        weeks = schedule_weeks(league_games)
        if not weeks:
            continue

        seeds: dict[str, int] = {}
        for _, row in league_games.iterrows():
            for team_column, seed_column in (("TeamA", "TeamASeed"), ("TeamB", "TeamBSeed")):
                team = clean_text(row.get(team_column))
                seed = pd.to_numeric(row.get(seed_column), errors="coerce")
                if team and not pd.isna(seed):
                    seeds[team] = min(seeds.get(team, int(seed)), int(seed))

        league_teams = sorted(
            set(league_games["TeamA"].dropna().map(clean_text))
            | set(league_games["TeamB"].dropna().map(clean_text)),
            key=lambda team: (seeds.get(team, 999), team.casefold()),
        )
        if not league_teams:
            continue

        headers = ['<th class="schedule-week-head">Week</th>']
        for team in league_teams:
            logo = clean_text(teams.get(team, {}).get("logo"))
            if logo:
                header = f'<img src="{esc(logo)}" alt="{esc(team)}" title="{esc(team)}">'
            else:
                header = f'<span class="conf-head-label">{esc(team)}</span>'
            headers.append(f'<th class="schedule-matrix-team-head">{header}</th>')

        body_rows = []
        for week in weeks:
            week_games = league_games.loc[league_games["Week"].eq(week)]
            cells = [f'<td class="schedule-week-cell">Week {week}</td>']

            for team in league_teams:
                game = week_games.loc[
                    week_games["TeamA"].eq(team) | week_games["TeamB"].eq(team)
                ]

                if game.empty:
                    cells.append('<td class="schedule-opponent-cell pending"><span class="schedule-bye">BYE</span></td>')
                    continue

                game_row = game.iloc[0]
                team_a = clean_text(game_row.get("TeamA"))
                team_b = clean_text(game_row.get("TeamB"))
                opponent = team_b if team_a == team else team_a
                opponent_logo = clean_text(teams.get(opponent, {}).get("logo"))
                team_key = (match_key(team), int(week))
                opponent_key = (match_key(opponent), int(week))
                team_score = starter_scores_by_team_week.get(team_key)
                opponent_score = starter_scores_by_team_week.get(opponent_key)
                if team_score is None:
                    team_score = scores_by_team_week.get(team_key)
                if opponent_score is None:
                    opponent_score = scores_by_team_week.get(opponent_key)
                result = score_class(team_score, opponent_score)

                if opponent_logo:
                    content = f'<img src="{esc(opponent_logo)}" alt="{esc(opponent)}" title="{esc(opponent)}">'
                else:
                    content = f'<span class="conf-head-label">{esc(opponent)}</span>'
                rivalry = rivalry_name(game_row)
                if rivalry:
                    content = f'{content}<span class="schedule-matrix-rivalry">{esc(rivalry)}</span>'

                cells.append(f'<td class="schedule-opponent-cell {result}">{content}</td>')

            body_rows.append(f"<tr>{''.join(cells)}</tr>")

        st.html(
            f"""
<div class="schedule-matrix-wrap npl-wrap tier-{int(tier)}">
  <div class="schedule-matrix-title"><span>{esc(division)}</span><div></div></div>
  <div class="schedule-matrix-scroll">
    <table class="schedule-matrix">
      <thead><tr>{''.join(headers)}</tr></thead>
      <tbody>{''.join(body_rows)}</tbody>
    </table>
  </div>
</div>
"""
        )


def pct(wins: float, losses: float, ties: float) -> float:
    games = wins + losses + ties
    if games == 0:
        return 0.0
    return (wins + (0.5 * ties)) / games


def format_pct(value: float) -> str:
    return f"{value:.3f}".lstrip("0")


def rank_label(rank: object) -> str:
    if pd.isna(rank):
        return "-"
    return f"#{int(rank)}"


def record_html(wins: int, losses: int, ties: int, win_pct: float) -> str:
    record = f"{wins}-{losses}" if ties == 0 else f"{wins}-{losses}-{ties}"
    return f"""
<div class="record-main">{record}</div>
<div class="record-sub">{format_pct(win_pct)}</div>
"""


def record_text(wins: int, losses: int, ties: int) -> str:
    return f"{wins}-{losses}" if ties == 0 else f"{wins}-{losses}-{ties}"


def metric_html(value: float, rank: object) -> str:
    return f"""
<div class="metric-main">{value:,.2f}</div>
<div class="metric-rank">{rank_label(rank)}</div>
"""


def empty_standing(team: str, info: dict[str, str]) -> dict[str, object]:
    return {
        "team": team,
        "conference": clean_text(info.get("conference")),
        "nickname": clean_text(info.get("nickname")),
        "owner": clean_text(info.get("owner")),
        "logo": clean_text(info.get("logo")),
        "color": clean_text(info.get("color"), "#1a2030"),
        "league_wins": 0,
        "league_losses": 0,
        "league_ties": 0,
        "league_pf": 0.0,
        "league_pa": 0.0,
        "conf_wins": 0,
        "conf_losses": 0,
        "conf_ties": 0,
        "conf_pf": 0.0,
        "conf_pa": 0.0,
    }


def apply_game_result(row: dict[str, object], points: float, opponent_points: float, prefix: str) -> None:
    row[f"{prefix}_pf"] += points
    row[f"{prefix}_pa"] += opponent_points
    if points > opponent_points:
        row[f"{prefix}_wins"] += 1
    elif points < opponent_points:
        row[f"{prefix}_losses"] += 1
    else:
        row[f"{prefix}_ties"] += 1


def is_completed_score(score_a: Optional[float], score_b: Optional[float]) -> bool:
    if score_a is None or score_b is None:
        return False
    if pd.isna(score_a) or pd.isna(score_b):
        return False
    return float(score_a) != 0 or float(score_b) != 0


@st.cache_data(show_spinner="Building league standings...", max_entries=32)
def build_standings(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    cache_version: str = STANDINGS_CACHE_VERSION,
) -> pd.DataFrame:
    del cache_version
    teams = team_lookup(schools)
    standings = {
        team: empty_standing(team, info)
        for team, info in teams.items()
    }
    scores_by_team_week = score_lookup(scores)

    for _, game in schedule.iterrows():
        week = game.get("Week")
        if pd.isna(week) or int(week) <= 0:
            continue

        week = int(week)
        team_a = clean_text(game.get("TeamA"))
        team_b = clean_text(game.get("TeamB"))
        if not team_a or not team_b:
            continue

        score_a = scores_by_team_week.get((match_key(team_a), week))
        score_b = scores_by_team_week.get((match_key(team_b), week))
        if not is_completed_score(score_a, score_b):
            continue

        if team_a not in standings:
            standings[team_a] = empty_standing(team_a, {})
        if team_b not in standings:
            standings[team_b] = empty_standing(team_b, {})

        is_conference = bool(game.get("Conference", False))
        apply_game_result(standings[team_a], score_a, score_b, "league")
        apply_game_result(standings[team_b], score_b, score_a, "league")
        if is_conference:
            apply_game_result(standings[team_a], score_a, score_b, "conf")
            apply_game_result(standings[team_b], score_b, score_a, "conf")

    df = pd.DataFrame(standings.values())
    for prefix in ("league", "conf"):
        df[f"{prefix}_games"] = df[f"{prefix}_wins"] + df[f"{prefix}_losses"] + df[f"{prefix}_ties"]
        df[f"{prefix}_win_pct"] = df.apply(
            lambda row: pct(row[f"{prefix}_wins"], row[f"{prefix}_losses"], row[f"{prefix}_ties"]),
            axis=1,
        )
        df[f"{prefix}_pd"] = df[f"{prefix}_pf"] - df[f"{prefix}_pa"]
    return df


def h2h_score(
    team: str,
    tied_teams: set[str],
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    conference_only: bool = False,
) -> float:
    scores_by_team_week = score_lookup(scores)
    wins = losses = ties = 0

    for _, game in schedule.iterrows():
        if conference_only and not bool(game.get("Conference", False)):
            continue

        week = game.get("Week")
        if pd.isna(week) or int(week) <= 0:
            continue

        team_a = clean_text(game.get("TeamA"))
        team_b = clean_text(game.get("TeamB"))
        if team not in {team_a, team_b} or team_a not in tied_teams or team_b not in tied_teams:
            continue

        week = int(week)
        score_a = scores_by_team_week.get((match_key(team_a), week))
        score_b = scores_by_team_week.get((match_key(team_b), week))
        if not is_completed_score(score_a, score_b):
            continue

        team_score = score_a if team == team_a else score_b
        opponent_score = score_b if team == team_a else score_a
        if team_score > opponent_score:
            wins += 1
        elif team_score < opponent_score:
            losses += 1
        else:
            ties += 1

    return pct(wins, losses, ties)


def sort_standings(
    df: pd.DataFrame,
    prefix: str = "league",
    points_prefix: Optional[str] = None,
    schedule: Optional[pd.DataFrame] = None,
    scores: Optional[pd.DataFrame] = None,
    use_h2h: bool = False,
) -> pd.DataFrame:
    df = df.copy()
    pct_col = f"{prefix}_win_pct"
    points_prefix = points_prefix or prefix
    pf_col = f"{points_prefix}_pf"
    sort_cols = [pct_col, pf_col, "team"]
    ascending = [False, False, True]

    if use_h2h and schedule is not None and scores is not None:
        df["h2h_score"] = 0.0
        for _, tied_group in df.groupby(pct_col):
            if len(tied_group) <= 1:
                continue
            tied_teams = set(tied_group["team"])
            for index, row in tied_group.iterrows():
                df.loc[index, "h2h_score"] = h2h_score(
                    row["team"],
                    tied_teams,
                    schedule,
                    scores,
                    conference_only=prefix == "conf",
                )
        sort_cols = [pct_col, "h2h_score", pf_col, "team"]
        ascending = [False, False, False, True]

    return df.sort_values(
        sort_cols,
        ascending=ascending,
    ).reset_index(drop=True)


def render_standings_section(
    standings: pd.DataFrame,
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    conferences: pd.DataFrame,
    conference: str,
    ap_ranks: Optional[dict[str, int]] = None,
    sort_prefix: str = "league",
    show_championship_cut: bool = False,
    show_conference_title: bool = True,
    draft_info: Optional[dict[str, tuple[Optional[float], Optional[int]]]] = None,
) -> None:
    section = standings.loc[standings["conference"].eq(conference)].copy()
    if section.empty:
        under_construction(f"{conference} Standings")
        return

    section = sort_standings(
        section,
        prefix=sort_prefix,
        points_prefix="league" if sort_prefix == "conf" else sort_prefix,
        schedule=schedule,
        scores=scores,
        use_h2h=sort_prefix == "conf",
    )
    active_conf = section["conf_games"] > 0
    section["conf_pf_rank"] = pd.NA
    section["conf_pa_rank"] = pd.NA
    section.loc[active_conf, "conf_pf_rank"] = section.loc[active_conf, "conf_pf"].rank(
        ascending=False,
        method="min",
    )
    section.loc[active_conf, "conf_pa_rank"] = section.loc[active_conf, "conf_pa"].rank(
        ascending=True,
        method="min",
    )
    conf_logo = conference_logo(conferences, conference)
    conf_logo_html = img_tag(conf_logo, conference)
    max_pf_ranks: dict[str, int] = {}
    if draft_info:
        max_pf_values = pd.Series(
            {team: values[0] for team, values in draft_info.items() if values[0] is not None},
            dtype=float,
        )
        max_pf_ranks = max_pf_values.rank(ascending=False, method="min").astype(int).to_dict()

    def draft_cells(team: str) -> str:
        if not draft_info:
            return ""
        max_pf_value, pick = draft_info.get(team, (None, None))
        max_pf_cell = (
            metric_html(float(max_pf_value), max_pf_ranks.get(team))
            if max_pf_value is not None
            else '<div class="metric-main">—</div>'
        )
        pick_note = {11: "Title Loser", 12: "Champion"}.get(pick, "By Max PF") if pick else "TBD"
        pick_cell = (
            f'<div class="metric-main">#{pick}</div><div class="metric-rank">{pick_note}</div>'
            if pick
            else f'<div class="metric-main">—</div><div class="metric-rank">{pick_note}</div>'
        )
        return f"<td>{max_pf_cell}</td><td>{pick_cell}</td>"

    rows = []
    for index, row in section.iterrows():
        logo = clean_text(row.get("logo"))
        logo_html = f'<img src="{esc(logo)}" alt="{esc(row["team"])}">' if logo else ""
        championship_row = show_championship_cut and section["conf_games"].sum() > 0 and index < 2
        display_name = f"{rank_prefix(row['team'], ap_ranks)}{clean_text(row['team'])}"
        rows.append(
            f"""
<tr class="{'championship-row' if championship_row else ''}">
  <td class="standings-team-cell" style="--team-color:{esc(row.get("color"), "#1a2030")};">
    <div class="standings-team">
      <span class="standings-rank">{index + 1}</span>
      {logo_html}
      <div>
        <div class="standings-team-name">{esc(display_name)}</div>
        <div class="standings-team-sub">{esc(nickname_owner(row.get("nickname"), row.get("owner")))}</div>
      </div>
    </div>
  </td>
  <td>{record_html(int(row["league_wins"]), int(row["league_losses"]), int(row["league_ties"]), float(row["league_win_pct"]))}</td>
  <td>{metric_html(float(row["league_pf"]), row["league_pf_rank"])}</td>
  <td>{metric_html(float(row["league_pa"]), row["league_pa_rank"])}</td>
  <td>{record_html(int(row["conf_wins"]), int(row["conf_losses"]), int(row["conf_ties"]), float(row["conf_win_pct"]))}</td>
  <td>{metric_html(float(row["conf_pf"]), row["conf_pf_rank"])}</td>
  <td>{metric_html(float(row["conf_pa"]), row["conf_pa_rank"])}</td>
  {draft_cells(clean_text(row["team"]))}
</tr>
"""
        )

    draft_headers = "<th>Max PF</th><th>Draft Order</th>" if draft_info else ""
    st.html(
        f"""
<div class="standings-wrap">
  {f'''<div class="standings-title">
    {conf_logo_html}
    <span>{esc(conference)}</span>
    <div></div>
  </div>''' if show_conference_title else ''}
  <div class="standings-scroll">
    <table class="standings-table{' with-draft' if draft_info else ''}">
      <colgroup>
        <col class="standings-team-column">
        <col span="{8 if draft_info else 6}">
      </colgroup>
      <thead>
        <tr>
          <th class="team-col">Team</th>
          <th>League Record</th>
          <th>Points For</th>
          <th>Points Against</th>
          <th>Conf Record</th>
          <th>Conf Points For</th>
          <th>Conf Points Against</th>
          {draft_headers}
        </tr>
      </thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>
</div>
"""
    )


def npl_empty_state(label: str = "No NPL schedule loaded") -> None:
    st.html(
        f"""
<div class="empty-state">
  <img src="{LEAGUE_LOGO}" alt="{esc(LEAGUE_NAME)}">
  <div class="empty-sub">Premier League</div>
  <div class="empty-title">{esc(label)}</div>
  <div class="rules-note">Add or update <strong>npl_schedule_2026.csv</strong> with Year, Week, Tier, Division, TeamA, and TeamB columns.</div>
</div>
"""
    )


def npl_tier_sort(value: object) -> int:
    text = clean_text(value)
    number = pd.to_numeric(text, errors="coerce")
    if not pd.isna(number):
        return int(number)
    match = re.search(r"\d+", text)
    return int(match.group(0)) if match else 99


def npl_division_sort(value: object) -> str:
    return clean_text(value, "Unassigned").casefold()


def npl_division_label(value: object) -> str:
    division = clean_text(value, "NPL")
    return NPL_DIVISION_ROMAN.get(division, division)


def npl_division_abbreviation(value: object) -> str:
    division = clean_text(value, "NPL")
    return NPL_DIVISION_ABBREVIATIONS.get(division, division)


def ordinal_label(value: object) -> str:
    numeric = pd.to_numeric(value, errors="coerce")
    if pd.isna(numeric):
        return "-"
    number = int(numeric)
    if number <= 0:
        return "-"
    if 10 <= number % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


def npl_schedule_for_display(npl_schedule: pd.DataFrame) -> pd.DataFrame:
    if npl_schedule.empty:
        return npl_schedule.copy()
    display = npl_schedule.copy()
    if "Division" in display.columns:
        display["Notes"] = display["Division"].map(npl_division_label)
        display["Division"] = display["Division"].map(npl_division_label)
    return display


def npl_team_info(schools: pd.DataFrame, team: str) -> dict[str, str]:
    return team_info_from_lookup(team_lookup(schools), team)


def empty_npl_standing(team: str, tier: object, division: object, info: dict[str, str]) -> dict[str, object]:
    return {
        "team": team,
        "tier": npl_tier_sort(tier),
        "division": clean_text(division, "Unassigned"),
        "seed": 999,
        "nickname": clean_text(info.get("nickname")),
        "owner": clean_text(info.get("owner")),
        "logo": clean_text(info.get("logo")),
        "color": clean_text(info.get("color"), "#1a2030"),
        "wins": 0,
        "losses": 0,
        "ties": 0,
        "pf": 0.0,
        "pa": 0.0,
    }


@st.cache_data(show_spinner="Building Premier League standings...", max_entries=16)
def build_npl_standings(
    npl_schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    cache_version: str = STANDINGS_CACHE_VERSION,
) -> pd.DataFrame:
    del cache_version
    columns = [
        "team", "tier", "division", "seed", "nickname", "owner", "logo", "color",
        "wins", "losses", "ties", "pf", "pa", "games", "win_pct", "pd",
    ]
    if npl_schedule.empty:
        return pd.DataFrame(columns=columns)

    school_lookup = team_lookup(schools)
    scores_by_team_week = score_lookup(scores)
    standings: dict[str, dict[str, object]] = {}

    for _, game in npl_schedule.iterrows():
        tier = game.get("Tier")
        division = game.get("Division")
        for team_column, seed_column in (("TeamA", "TeamASeed"), ("TeamB", "TeamBSeed")):
            team = clean_text(game.get(team_column))
            if team and team not in standings:
                standings[team] = empty_npl_standing(
                    team,
                    tier,
                    division,
                    team_info_from_lookup(school_lookup, team),
                )
            if team:
                seed = pd.to_numeric(game.get(seed_column), errors="coerce")
                if not pd.isna(seed):
                    standings[team]["seed"] = min(int(standings[team]["seed"]), int(seed))

        week = game.get("Week")
        if pd.isna(week) or int(week) <= 0:
            continue

        team_a = clean_text(game.get("TeamA"))
        team_b = clean_text(game.get("TeamB"))
        if not team_a or not team_b:
            continue

        score_a = scores_by_team_week.get((match_key(team_a), int(week)))
        score_b = scores_by_team_week.get((match_key(team_b), int(week)))
        if not is_completed_score(score_a, score_b):
            continue

        for team, points, opponent_points in (
            (team_a, score_a, score_b),
            (team_b, score_b, score_a),
        ):
            standings[team]["pf"] += points
            standings[team]["pa"] += opponent_points
            if points > opponent_points:
                standings[team]["wins"] += 1
            elif points < opponent_points:
                standings[team]["losses"] += 1
            else:
                standings[team]["ties"] += 1

    if not standings:
        return pd.DataFrame(columns=columns)

    df = pd.DataFrame(standings.values())
    df["games"] = df["wins"] + df["losses"] + df["ties"]
    df["win_pct"] = df.apply(lambda row: pct(row["wins"], row["losses"], row["ties"]), axis=1)
    df["pd"] = df["pf"] - df["pa"]
    return df[columns]


def sort_npl_standings(standings: pd.DataFrame) -> pd.DataFrame:
    if standings.empty:
        return standings.copy()
    return standings.sort_values(
        ["tier", "division", "wins", "pf", "pd", "seed", "team"],
        ascending=[True, True, False, False, False, True, True],
    ).reset_index(drop=True)


def npl_medal_status(row_index: int, tier: int) -> str:
    if tier != 1:
        return ""
    return {
        0: "gold",
        1: "silver",
        2: "bronze",
    }.get(row_index, "")


def npl_status_for_row(row_index: int, rows_in_division: int, tier: int) -> str:
    medal = npl_medal_status(row_index, tier)
    if medal:
        return medal

    promote_slots = NPL_PROMOTION_SLOTS.get(tier, 0)
    relegate_slots = NPL_RELEGATION_SLOTS.get(tier, 0)
    if promote_slots and row_index < promote_slots:
        return "promote"
    if relegate_slots and row_index >= max(rows_in_division - relegate_slots, 0):
        return "relegate"
    return "stay"


def npl_status_label(status: str) -> str:
    return {
        "gold": "Gold",
        "silver": "Silver",
        "bronze": "Bronze",
        "promote": "Promoted",
        "promote-winner": "Division Winner",
        "promote-pf": "PF Promoted",
        "relegate": "Relegated",
        "stay": "Stays",
    }.get(status, "Stays")


def npl_status_sort(status: object) -> int:
    return {
        "gold": 0,
        "silver": 1,
        "bronze": 2,
        "promote-winner": 0,
        "promote": 1,
        "promote-pf": 2,
        "stay": 3,
        "relegate": 4,
    }.get(clean_text(status), 3)


def npl_next_tier(tier: int, status: str) -> int:
    if status in {"promote", "promote-winner", "promote-pf"}:
        return max(tier - 1, 1)
    if status == "relegate":
        return min(tier + 1, 4)
    return tier


def npl_projection_frame(standings: pd.DataFrame) -> pd.DataFrame:
    projected = standings.copy()
    projected["status"] = "stay"
    projected["next_tier"] = projected["tier"]
    projected["current_rank"] = 0

    for (tier, division), section in projected.groupby(["tier", "division"], sort=False):
        section_indices = list(section.index)
        rows_in_division = len(section)
        for row_index, source_index in enumerate(section_indices):
            status = npl_status_for_row(row_index, rows_in_division, int(tier))
            projected.loc[source_index, "status"] = status
            projected.loc[source_index, "next_tier"] = npl_next_tier(int(tier), status)
            projected.loc[source_index, "current_rank"] = row_index + 1

    feeder = projected.loc[projected["tier"].eq(4)].copy()
    if not feeder.empty:
        feeder_winners = feeder.groupby("division", sort=False).head(1).index
        projected.loc[feeder_winners, "status"] = "promote-winner"
        projected.loc[feeder_winners, "next_tier"] = 3
        at_large_pool = feeder.loc[~feeder.index.isin(feeder_winners)].sort_values(
            ["pf", "wins", "pd", "seed", "team"],
            ascending=[False, False, False, True, True],
        )
        at_large_promotions = at_large_pool.head(NPL_FEEDER_AT_LARGE_PROMOTIONS).index
        projected.loc[at_large_promotions, "status"] = "promote-pf"
        projected.loc[at_large_promotions, "next_tier"] = 3

    return projected


def projected_npl_divisions(projected: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for next_tier, tier_rows in projected.groupby("next_tier", sort=True):
        divisions = NPL_TIER_DIVISIONS.get(int(next_tier), [f"Tier {int(next_tier)}"])
        ordered = tier_rows.copy()
        ordered["_status_sort"] = ordered["status"].map(npl_status_sort)
        ordered = ordered.sort_values(
            ["_status_sort", "wins", "pf", "pd", "tier", "division", "current_rank", "seed", "team"],
            ascending=[True, False, False, False, True, True, True, True, True],
        ).reset_index(drop=True)

        for index, (_, row) in enumerate(ordered.iterrows()):
            if len(divisions) == 1:
                projected_division = divisions[0]
            else:
                snake_round = index // len(divisions)
                snake_slot = index % len(divisions)
                division_index = (
                    snake_slot
                    if snake_round % 2 == 0
                    else len(divisions) - 1 - snake_slot
                )
                projected_division = divisions[division_index]
            row_data = row.to_dict()
            row_data["projected_division"] = projected_division
            row_data["projected_pf_seed"] = index + 1
            rows.append(row_data)

    if not rows:
        return pd.DataFrame()

    return (
        pd.DataFrame(rows)
        .drop(columns=["_status_sort"], errors="ignore")
        .sort_values(["next_tier", "projected_division", "projected_pf_seed", "team"])
        .reset_index(drop=True)
    )


def render_npl_table(
    title: str,
    standings: pd.DataFrame,
    projection: bool = False,
    ap_ranks: Optional[dict[str, int]] = None,
) -> None:
    if standings.empty:
        return

    tier_class = f"tier-{int(standings['tier'].iloc[0])}" if "tier" in standings.columns and not standings.empty else ""
    rows = []
    for index, row in standings.iterrows():
        logo = clean_text(row.get("logo"))
        logo_html = f'<img src="{esc(logo)}" alt="{esc(row["team"])}">' if logo else ""
        status = clean_text(row.get("status"))
        display_name = f"{rank_prefix(row['team'], ap_ranks)}{clean_text(row['team'])}"
        rows.append(
            f"""
<tr class="npl-{status}">
  <td><span class="standings-rank">{index + 1}</span></td>
  <td class="standings-team-cell" style="--team-color:{esc(row.get("color"), "#1a2030")};">
    <div class="standings-team">
      {logo_html}
      <div>
        <div class="standings-team-name">{esc(display_name)}</div>
        <div class="standings-team-sub">{esc(nickname_owner(row.get("nickname"), row.get("owner")))}</div>
      </div>
    </div>
  </td>
  <td>{record_html(int(row["wins"]), int(row["losses"]), int(row["ties"]), float(row["win_pct"]))}</td>
  <td>{float(row["pf"]):,.2f}</td>
  <td>{float(row["pa"]):,.2f}</td>
  <td>{float(row["pd"]):+,.2f}</td>
  {f'<td><span class="npl-status-pill {esc(status)}">{esc(npl_status_label(status))}</span></td>' if projection else ''}
</tr>
"""
        )

    extra_headers = "<th>Movement</th>" if projection else ""
    st.html(
        f"""
<div class="standings-wrap npl-wrap {esc(tier_class)}">
  <div class="standings-title">
    <span>{esc(title)}</span>
    <div></div>
  </div>
  <div class="standings-scroll">
    <table class="standings-table npl-table">
      <colgroup>
        <col style="width:6%;">
        <col class="standings-team-column">
        <col span="{5 if projection else 4}">
      </colgroup>
      <thead>
        <tr>
          <th>Rk</th>
          <th class="team-col">Team</th>
          <th>Record</th>
          <th>PF</th>
          <th>PA</th>
          <th>Diff</th>
          {extra_headers}
        </tr>
      </thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </div>
</div>
"""
    )


def render_projected_npl_logo_grid(title: str, projection: pd.DataFrame) -> None:
    if projection.empty:
        return

    tier_class = f"tier-{int(projection['next_tier'].iloc[0])}" if "next_tier" in projection.columns else ""
    logos = []
    for _, row in projection.iterrows():
        logo = clean_text(row.get("logo"))
        team = clean_text(row.get("team"))
        source = npl_division_abbreviation(row.get("division"))
        source_rank = ordinal_label(row.get("current_rank"))
        record = record_text(int(row.get("wins", 0)), int(row.get("losses", 0)), int(row.get("ties", 0)))
        pf_value = pd.to_numeric(row.get("pf"), errors="coerce")
        pf = 0.0 if pd.isna(pf_value) else float(pf_value)
        logos.append(
            f"""<div class="npl-logo-slot" title="{esc(team)}">
  {f'<img src="{esc(logo)}" alt="{esc(team)}">' if logo else f'<span class="npl-logo-fallback">{esc(team)}</span>'}
  <div class="npl-logo-sub"><strong>{esc(source_rank)} in {esc(source)}</strong>{esc(record)}<br>{pf:,.2f}</div>
</div>"""
        )

    st.html(
        f"""
<div class="standings-wrap npl-wrap {esc(tier_class)}">
  <div class="standings-title">
    <span>{esc(title)}</span>
    <div></div>
  </div>
  <div class="npl-logo-grid">{''.join(logos)}</div>
</div>
"""
    )


@loading_spinner("Loading Premier League schedule...")
def render_npl_schedule(
    npl_schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    rankings: pd.DataFrame,
    rosters: pd.DataFrame,
    starters: pd.DataFrame,
    bowls: pd.DataFrame,
) -> None:
    if npl_schedule.empty:
        npl_empty_state()
        return

    filtered = npl_schedule_for_display(npl_schedule)

    weeks = schedule_weeks(filtered)
    if not weeks:
        npl_empty_state("No NPL games match those filters")
        return

    selected_week = st.selectbox(
        "Week",
        weeks,
        index=next_unplayed_schedule_week_index(weeks, filtered, scores),
        key="npl_schedule_week_v2",
        format_func=week_label,
    )
    week_games = filtered.loc[filtered["Week"].eq(selected_week)].copy()
    render_schedule_cards(
        week_games,
        scores,
        schools,
        rankings=rankings,
        rosters=rosters,
        starters=starters,
        bowls=bowls,
        schedule_context=npl_schedule,
        empty_label=f"No Week {selected_week} NPL games",
        key_prefix="npl_schedule",
    )


@loading_spinner("Loading Premier League standings...")
def render_npl_standings(
    npl_schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    rankings: Optional[pd.DataFrame] = None,
) -> None:
    standings = sort_npl_standings(build_npl_standings(npl_schedule, scores, schools))
    if standings.empty:
        npl_empty_state()
        return

    ap_ranks = latest_ap_top25(rankings)
    standings = npl_projection_frame(standings)
    standings["division"] = standings["division"].map(npl_division_label)
    for (tier, division), section in standings.groupby(["tier", "division"], sort=False):
        if int(tier) == 4:
            section = (
                section.assign(_status_sort=section["status"].map(npl_status_sort))
                .sort_values(
                    ["_status_sort", "wins", "pf", "pd", "seed", "team"],
                    ascending=[True, False, False, False, True, True],
                )
                .drop(columns=["_status_sort"])
            )
        render_npl_table(
            f"Tier {int(tier)} · {division}",
            section.reset_index(drop=True),
            projection=True,
            ap_ranks=ap_ranks,
        )


@loading_spinner("Projecting the 2027 Premier League pyramid...")
def render_npl_projection(npl_schedule: pd.DataFrame, scores: pd.DataFrame, schools: pd.DataFrame) -> None:
    standings = sort_npl_standings(build_npl_standings(npl_schedule, scores, schools))
    if standings.empty:
        npl_empty_state()
        return

    projected = npl_projection_frame(standings)
    next_year = projected_npl_divisions(projected)
    next_year["projected_division"] = next_year["projected_division"].map(npl_division_label)

    for (tier, division), section in next_year.groupby(["next_tier", "projected_division"], sort=True):
        render_projected_npl_logo_grid(
            division,
            section.reset_index(drop=True),
        )


@loading_spinner("Loading league standings...")
def render_league_standings(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    conferences: pd.DataFrame,
    rankings: Optional[pd.DataFrame] = None,
) -> None:
    standings = build_standings(schedule, scores, schools)
    ap_ranks = latest_ap_top25(rankings)
    for prefix in ("league", "conf"):
        active = standings[f"{prefix}_games"] > 0
        standings[f"{prefix}_pf_rank"] = pd.NA
        standings[f"{prefix}_pa_rank"] = pd.NA
        standings.loc[active, f"{prefix}_pf_rank"] = standings.loc[active, f"{prefix}_pf"].rank(ascending=False, method="min")
        standings.loc[active, f"{prefix}_pa_rank"] = standings.loc[active, f"{prefix}_pa"].rank(ascending=True, method="min")

    season_has_real_scores = (standings["league_pf"] + standings["league_pa"]).sum() > 0
    for conference in LEAGUE_ROSTER_ORDER:
        conference_rows = standings.loc[standings["conference"].eq(conference)]
        if season_has_real_scores and conference_rows["league_games"].sum() == 0:
            continue
        render_standings_section(
            standings,
            schedule,
            scores,
            conferences,
            conference,
            ap_ranks=ap_ranks,
            sort_prefix="league",
            show_championship_cut=False,
        )


# Starting lineup: QB, RB, RB, WR, WR, TE, FLEX (RB/WR/TE), then SUPER_FLEX
# (QB/RB/WR/TE) in superflex conferences or a second FLEX elsewhere.
MAX_PF_DEDICATED_SLOTS = (("QB", 1), ("RB", 2), ("WR", 2), ("TE", 1))
# Sleeper lists Travis Hunter as a DB, but he is WR-eligible in these leagues.
MAX_PF_POSITION_ALIASES = {"DB": "WR"}


def optimal_lineup_points(points_by_position: dict[str, list[float]], superflex: bool) -> float:
    """Best possible starting lineup. Filling dedicated slots, then FLEX, then
    SUPER_FLEX greedily is optimal because each later slot accepts a superset."""
    total = 0.0
    leftovers: list[tuple[float, str]] = []
    for position, count in MAX_PF_DEDICATED_SLOTS:
        pool = sorted(points_by_position.get(position, []), reverse=True)
        total += sum(pool[:count])
        leftovers.extend((points, position) for points in pool[count:])
    leftovers.sort(reverse=True)
    flex_slots = 1 if superflex else 2
    flex_picks = [entry for entry in leftovers if entry[1] != "QB"][:flex_slots]
    total += sum(points for points, _ in flex_picks)
    if superflex:
        for pick in flex_picks:
            leftovers.remove(pick)
        if leftovers:
            total += leftovers[0][0]
    return total


@st.cache_data(show_spinner="Calculating Max PF...", max_entries=8)
def max_pf_by_team(starters: pd.DataFrame) -> dict[str, float]:
    """Season Max PF per team (match_key): the perfect lineup from every rostered
    player (starters, bench, IR and taxi) in each scored week. Matches Sleeper's
    own potential points for all 144 teams in 2026."""
    required = {"Team", "Conference", "Week", "Position", "Points", "TeamPoints"}
    if starters.empty or not required.issubset(starters.columns):
        return {}
    frame = starters[list(required)].copy()
    frame["Week"] = pd.to_numeric(frame["Week"], errors="coerce")
    frame["TeamPoints"] = pd.to_numeric(frame["TeamPoints"], errors="coerce")
    frame = frame.loc[frame["Week"].between(1, 17) & frame["TeamPoints"].gt(0)]
    frame["Points"] = pd.to_numeric(frame["Points"], errors="coerce").fillna(0.0)
    frame["Position"] = frame["Position"].replace(MAX_PF_POSITION_ALIASES)
    totals: dict[str, float] = {}
    for (team, conference, _), group in frame.groupby(["Team", "Conference", "Week"], sort=False):
        pools: dict[str, list[float]] = {}
        for position, points in zip(group["Position"].tolist(), group["Points"].tolist()):
            pools.setdefault(position, []).append(float(points))
        key = match_key(team)
        totals[key] = totals.get(key, 0.0) + optimal_lineup_points(
            pools, clean_text(conference) in SUPERFLEX_CONFERENCES
        )
    return totals


def conference_draft_order(
    teams: list[str],
    max_pf: dict[str, float],
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
) -> dict[str, int]:
    """Picks 1-10 go to non-finalists by Max PF (lowest picks first); the
    conference championship loser picks 11th and the winner 12th."""
    if not teams or not max_pf or schedule.empty or "Notes" not in schedule.columns:
        return {}
    team_set = set(teams)
    title_games = schedule.loc[
        conference_championship_mask(schedule)
        & schedule["TeamA"].map(clean_text).isin(team_set)
        & schedule["TeamB"].map(clean_text).isin(team_set)
    ]
    if title_games.empty:
        return {}
    game = title_games.iloc[-1]
    team_a, team_b = clean_text(game["TeamA"]), clean_text(game["TeamB"])
    others = sorted(
        (team for team in teams if team not in {team_a, team_b}),
        key=lambda team: (max_pf.get(match_key(team), 0.0), team),
    )
    order = {team: pick for pick, team in enumerate(others, start=1)}
    week = int(game["Week"]) if pd.notna(game.get("Week")) else 0
    scores_by_team_week = score_lookup(scores)
    score_a = scores_by_team_week.get((match_key(team_a), week))
    score_b = scores_by_team_week.get((match_key(team_b), week))
    if is_completed_score(score_a, score_b) and score_a != score_b:
        winner, loser = (team_a, team_b) if score_a > score_b else (team_b, team_a)
        order[loser] = len(others) + 1
        order[winner] = len(others) + 2
    return order


@loading_spinner("Loading conference standings...")
def render_conference_standings(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    conferences: pd.DataFrame,
    rankings: Optional[pd.DataFrame],
    conference: str,
    starters: Optional[pd.DataFrame] = None,
) -> None:
    standings = build_standings(schedule, scores, schools)
    max_pf = max_pf_by_team(starters) if starters is not None else {}
    conference_teams = (
        standings.loc[standings["conference"].eq(conference), "team"].map(clean_text).tolist()
    )
    draft_order = conference_draft_order(conference_teams, max_pf, schedule, scores)
    draft_info = (
        {
            team: (max_pf.get(match_key(team)), draft_order.get(team))
            for team in conference_teams
        }
        if max_pf
        else None
    )
    ap_ranks = latest_ap_top25(rankings)
    for prefix in ("league", "conf"):
        active = standings[f"{prefix}_games"] > 0
        standings[f"{prefix}_pf_rank"] = pd.NA
        standings[f"{prefix}_pa_rank"] = pd.NA
        standings.loc[active, f"{prefix}_pf_rank"] = standings.loc[active, f"{prefix}_pf"].rank(ascending=False, method="min")
        standings.loc[active, f"{prefix}_pa_rank"] = standings.loc[active, f"{prefix}_pa"].rank(ascending=True, method="min")

    render_standings_section(
        standings,
        schedule,
        scores,
        conferences,
        conference,
        ap_ranks=ap_ranks,
        sort_prefix="conf",
        show_championship_cut=True,
        show_conference_title=False,
        draft_info=draft_info,
    )


def team_record_text(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    team_name: str,
    rankings: Optional[pd.DataFrame] = None,
    npl_schedule: Optional[pd.DataFrame] = None,
) -> str:
    standings = build_standings(schedule, scores, schools)
    team = standings.loc[standings["team"].eq(team_name)]
    if team.empty:
        parts = []
    else:
        row = team.iloc[0]
        overall = record_text(
            int(row["league_wins"]),
            int(row["league_losses"]),
            int(row["league_ties"]),
        )
        conference = record_text(
            int(row["conf_wins"]),
            int(row["conf_losses"]),
            int(row["conf_ties"]),
        )
        conference_name = clean_text(row.get("conference"), "Conference")
        parts = [
            f"{rank_prefix(team_name, latest_ap_top25(rankings))}{overall} NCAA",
            f"{conference} {conference_name}",
        ]

    if npl_schedule is not None and not npl_schedule.empty:
        npl_standings = build_npl_standings(npl_schedule, scores, schools)
        npl_team = npl_standings.loc[npl_standings["team"].eq(team_name)]
        if not npl_team.empty:
            npl_row = npl_team.iloc[0]
            npl_record = record_text(
                int(npl_row["wins"]),
                int(npl_row["losses"]),
                int(npl_row["ties"]),
            )
            parts.append(f"{npl_record} {npl_division_label(npl_row.get('division'))}")

    return ", ".join(parts)


@run_memo
def standings_rows_through_week(
    schedule: pd.DataFrame, scores: pd.DataFrame, schools: pd.DataFrame, week: int
) -> dict[str, dict]:
    schedule_part, scores_part = through_week(schedule, scores, week)
    standings = build_standings(schedule_part, scores_part, schools)
    return {
        row["team"]: row
        for row in standings.drop_duplicates("team", keep="first").to_dict("records")
    }


@run_memo
def npl_standings_rows_through_week(
    schedule: pd.DataFrame, scores: pd.DataFrame, schools: pd.DataFrame, week: int
) -> dict[str, dict]:
    schedule_part, scores_part = through_week(schedule, scores, week)
    standings = build_npl_standings(schedule_part, scores_part, schools)
    return {
        row["team"]: row
        for row in standings.drop_duplicates("team", keep="first").to_dict("records")
    }


def team_record_through_week(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    team_name: str,
    week: int,
) -> str:
    row = standings_rows_through_week(schedule, scores, schools, week).get(team_name)
    if row is None:
        return ""

    overall = record_text(
        int(row["league_wins"]),
        int(row["league_losses"]),
        int(row["league_ties"]),
    )
    conference = record_text(
        int(row["conf_wins"]),
        int(row["conf_losses"]),
        int(row["conf_ties"]),
    )
    return f"{overall} ({conference})"


def npl_record_through_week(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    team_name: str,
    week: int,
) -> str:
    """Return only the NPL record entering the selected week."""
    row = npl_standings_rows_through_week(schedule, scores, schools, week).get(team_name)
    if row is None:
        return "0-0"

    return record_text(int(row["wins"]), int(row["losses"]), int(row["ties"]))


@st.cache_data(show_spinner="Building historical results...", max_entries=8)
def build_history_ledger(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    rankings: pd.DataFrame,
) -> pd.DataFrame:
    columns = [
        "Year", "Week", "Team", "Opponent", "Conference", "OpponentConference",
        "Points", "OpponentPoints", "Margin", "Result", "ConferenceGame",
        "OpponentRank", "Notes", "Rivalry",
    ]
    if schedule.empty or scores.empty:
        return pd.DataFrame(columns=columns)

    teams = team_lookup(schools)
    resolver = official_team_resolver(schools)
    score_map = {}
    for _, row in scores.iterrows():
        year = pd.to_numeric(row.get("Year"), errors="coerce")
        week = pd.to_numeric(row.get("Week"), errors="coerce")
        points = pd.to_numeric(row.get("Points"), errors="coerce")
        team = official_team_name(row.get("Team"), resolver)
        if team and not pd.isna(year) and not pd.isna(week) and not pd.isna(points):
            score_map[(int(year), int(week), match_key(team))] = float(points)

    rank_map_by_week = {}
    if not rankings.empty:
        ap = rankings.loc[rankings["Type"].astype(str).eq("AP Poll")].copy()
        for _, row in ap.iterrows():
            year = pd.to_numeric(row.get("Year"), errors="coerce")
            week = pd.to_numeric(row.get("Week"), errors="coerce")
            rank = pd.to_numeric(row.get("Rank"), errors="coerce")
            team = official_team_name(row.get("Team"), resolver)
            if team and not pd.isna(year) and not pd.isna(week) and not pd.isna(rank):
                rank_map_by_week[(int(year), int(week), match_key(team))] = int(rank)

    rows = []
    for _, game in schedule.iterrows():
        year = pd.to_numeric(game.get("Year"), errors="coerce")
        week = pd.to_numeric(game.get("Week"), errors="coerce")
        team_a = official_team_name(game.get("TeamA"), resolver)
        team_b = official_team_name(game.get("TeamB"), resolver)
        if pd.isna(year) or pd.isna(week) or not team_a or not team_b:
            continue
        year, week = int(year), int(week)
        score_a = score_map.get((year, week, match_key(team_a)))
        score_b = score_map.get((year, week, match_key(team_b)))
        if score_a is None or score_b is None:
            continue
        for team, opponent, points, opponent_points in [
            (team_a, team_b, score_a, score_b),
            (team_b, team_a, score_b, score_a),
        ]:
            opponent_rank = rank_map_by_week.get(
                (year, max(week - 1, 0), match_key(opponent))
            )
            if opponent_rank is None:
                opponent_rank = rank_map_by_week.get((year, week, match_key(opponent)))
            rows.append(
                {
                    "Year": year,
                    "Week": week,
                    "Team": team,
                    "Opponent": opponent,
                    "Conference": clean_text(teams.get(team, {}).get("conference")),
                    "OpponentConference": clean_text(teams.get(opponent, {}).get("conference")),
                    "Points": points,
                    "OpponentPoints": opponent_points,
                    "Margin": points - opponent_points,
                    "Result": "W" if points > opponent_points else "L" if points < opponent_points else "T",
                    "ConferenceGame": bool(game.get("Conference", False)),
                    "OpponentRank": opponent_rank,
                    "Notes": clean_text(game.get("Notes")),
                    "Rivalry": rivalry_name(game),
                }
            )
    return pd.DataFrame(rows, columns=columns)


def conference_championship_mask(ledger: pd.DataFrame) -> pd.Series:
    return ledger["Notes"].map(match_key).str.contains(
        r"\bconf(?:erence)?\s+champ(?:ionship)?\s+bowl\b",
        regex=True,
        na=False,
    )


def national_championship_mask(ledger: pd.DataFrame) -> pd.Series:
    return ledger["Notes"].map(match_key).str.contains(
        r"\bnational\s+championship\s+bowl\b",
        regex=True,
        na=False,
    )


def national_postseason_mask(ledger: pd.DataFrame) -> pd.Series:
    return ledger["Notes"].map(match_key).str.contains(
        r"\bnational\s+(?:semifinal|championship)\s+bowl\b",
        regex=True,
        na=False,
    )


def history_aggregate(ledger: pd.DataFrame, schools: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    rows = []
    team_names = set(ledger["Team"]) if not ledger.empty else set()
    if schools is not None and not schools.empty:
        team_names.update(schools["School"].dropna().map(clean_text))
    teams = team_lookup(schools) if schools is not None else {}
    for team in sorted(name for name in team_names if name):
        games = ledger.loc[ledger["Team"].eq(team)].copy()
        wins = int(games["Result"].eq("W").sum())
        losses = int(games["Result"].eq("L").sum())
        ties = int(games["Result"].eq("T").sum())
        ranked = games.loc[games["OpponentRank"].between(1, 25, inclusive="both")]
        conf = games.loc[games["ConferenceGame"]]
        conference_titles = games.loc[
            conference_championship_mask(games) & games["Result"].eq("W")
        ]
        national_titles = games.loc[
            national_championship_mask(games) & games["Result"].eq("W")
        ]
        bowls = games.loc[
            games["Notes"].str.contains("bowl", case=False, na=False)
            & ~conference_championship_mask(games)
        ]
        rows.append(
            {
                "Team": team,
                "Conference": first_value(games, "Conference", clean_text(teams.get(team, {}).get("conference"))),
                "Seasons": games["Year"].nunique(),
                "Wins": wins,
                "Losses": losses,
                "Ties": ties,
                "ConfWins": int(conf["Result"].eq("W").sum()),
                "ConfLosses": int(conf["Result"].eq("L").sum()),
                "ConfTies": int(conf["Result"].eq("T").sum()),
                "WinPct": pct(wins, losses, ties),
                "ConfWinPct": pct(
                    int(conf["Result"].eq("W").sum()),
                    int(conf["Result"].eq("L").sum()),
                    int(conf["Result"].eq("T").sum()),
                ),
                "PF": games["Points"].sum(),
                "PA": games["OpponentPoints"].sum(),
                "RankedWins": int(ranked["Result"].eq("W").sum()),
                "RankedGames": len(ranked),
                "BowlWins": int(bowls["Result"].eq("W").sum()),
                "BowlLosses": int(bowls["Result"].eq("L").sum()),
                "BowlTies": int(bowls["Result"].eq("T").sum()),
                "ConferenceChampionshipYears": ", ".join(
                    str(year)
                    for year in sorted(
                        conference_titles["Year"].dropna().astype(int).unique()
                    )
                ),
                "NationalChampionshipYears": ", ".join(
                    str(year)
                    for year in sorted(
                        national_titles["Year"].dropna().astype(int).unique()
                    )
                ),
            }
        )
    return pd.DataFrame(rows).sort_values(
        ["Wins", "WinPct", "PF", "Team"], ascending=[False, False, False, True]
    ).reset_index(drop=True)


def history_hero(title: str, subtitle: str, logo: str = "", accent: str = "#f2cf68") -> None:
    st.html(
        f"""
<div class="history-hero" style="--accent:{esc(accent)};">
  <div>
    <div class="history-kicker">Historical Archive</div>
    <div class="history-title">{esc(title)}</div>
    <div class="history-sub">{esc(subtitle)}</div>
  </div>
  {img_tag(logo, title, "history-hero-logo")}
</div>
"""
    )


def history_metrics(items: list[tuple[str, str]], accent: str = "#c8102e") -> None:
    cards = "".join(
        f'<div class="history-metric" style="--accent:{esc(accent)};"><div class="history-metric-value">{esc(value)}</div><div class="history-metric-label">{esc(label)}</div></div>'
        for value, label in items
    )
    st.html(f'<div class="history-metrics" style="--metric-count:{len(items)};">{cards}</div>')


def player_value_metrics(
    dynasty: dict[str, object],
    last_finish: str,
    current_rank: str,
) -> None:
    items = [
        (
            f'{float(dynasty["one_qb"]):,.0f} · {dynasty["one_qb_rank"]} · {dynasty["one_qb_overall"]}',
            "Current Flex Value",
        ),
        (
            f'{float(dynasty["superflex"]):,.0f} · {dynasty["superflex_rank"]} · {dynasty["superflex_overall"]}',
            "Current Superflex Value",
        ),
        (last_finish, "Last Season Finish"),
        (current_rank, "This Season Rank"),
    ]
    cards = "".join(
        f"""
<div class="history-metric" style="--accent:#7dd3fc;">
  <div class="player-value-main">{esc(value)}</div>
  <div class="history-metric-label">{esc(label)}</div>
</div>
"""
        for value, label in items
    )
    st.html(f'<div class="history-metrics" style="--metric-count:4;">{cards}</div>')


def history_program_table(aggregate: pd.DataFrame, schools: pd.DataFrame, limit: Optional[int] = None) -> None:
    if aggregate.empty:
        return
    teams = team_lookup(schools)
    rows = []
    for index, row in aggregate.head(limit).iterrows():
        info = teams.get(clean_text(row["Team"]), {})
        logo = clean_text(info.get("logo"))
        nickname = clean_text(info.get("nickname"))
        ranked_record = f'{int(row["RankedWins"])}-{int(row["RankedGames"] - row["RankedWins"])}'
        bowl_record = record_text(int(row["BowlWins"]), int(row["BowlLosses"]), int(row["BowlTies"]))
        rows.append(
            f"""
<tr>
  <td><div class="standings-team"><span class="standings-rank">{index + 1}</span>{f'<img src="{esc(logo)}" alt="{esc(row["Team"])}">' if logo else ''}<div><div class="standings-team-name">{esc(row["Team"])}</div><div class="standings-team-sub">{esc(nickname)}</div></div></div></td>
  <td>{record_html(int(row["Wins"]), int(row["Losses"]), int(row["Ties"]), float(row["WinPct"]))}</td>
  <td>{record_html(int(row["ConfWins"]), int(row["ConfLosses"]), int(row["ConfTies"]), float(row["ConfWinPct"]))}</td>
  <td>{float(row["PF"]):,.2f}</td><td>{float(row["PA"]):,.2f}</td><td>{ranked_record}</td><td>{bowl_record}</td>
  <td>{esc(row["ConferenceChampionshipYears"], "-")}</td><td>{esc(row["NationalChampionshipYears"], "-")}</td>
</tr>
"""
        )
    st.html(
        f"""
<div class="history-section-title"><span>All-Time Programs</span><div></div></div>
<div class="history-table-wrap"><table class="history-table">
<thead><tr><th>Program</th><th>Record</th><th>Conf Record</th><th>Points For</th><th>Points Against</th><th>vs Top 25</th><th>Bowl Record</th><th>Conf Championships</th><th>National Championships</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
"""
    )


def history_signature_wins(ledger: pd.DataFrame, schools: pd.DataFrame, title: str = "Signature Wins") -> None:
    wins = ledger.loc[
        ledger["Result"].eq("W") & ledger["OpponentRank"].between(1, 25, inclusive="both")
    ].sort_values(["OpponentRank", "Margin", "Year"], ascending=[True, False, False]).head(12)
    if wins.empty:
        return
    teams = team_lookup(schools)
    cards = []
    for _, game in wins.iterrows():
        team = clean_text(game["Team"])
        info = teams.get(team, {})
        logo = clean_text(info.get("logo"))
        rivalry = clean_text(game.get("Rivalry"))
        cards.append(
            f"""
<div class="history-card" style="--accent:{esc(info.get("color"), "#1a2030")};">
  <div class="history-card-top"><div class="history-card-eyebrow">{int(game["Year"])} · Week {int(game["Week"])} · Beat No. {int(game["OpponentRank"])}</div>{f'<img src="{esc(logo)}" alt="{esc(team)}">' if logo else ''}</div>
  <div class="history-card-score">{esc(team)}</div>
  <div class="history-card-detail">{float(game["Points"]):.2f}-{float(game["OpponentPoints"]):.2f} over {esc(game["Opponent"])}</div>
  {f'<div class="history-rivalry-sub">{render_rivalry_pill(rivalry)}</div>' if rivalry else ''}
</div>
"""
        )
    st.html(
        f'<div class="history-section-title"><span>{esc(title)}</span><div></div></div><div class="history-card-grid">{"".join(cards)}</div>'
    )


def historical_owner(schools: pd.DataFrame, team: str, year: int) -> str:
    row = schools.loc[schools["School"].astype(str).eq(team)]
    if row.empty:
        return ""
    target = f"{year}owner"
    column = next(
        (column for column in schools.columns if "".join(char for char in str(column).casefold() if char.isalnum()) == target),
        None,
    )
    return clean_text(row.iloc[0].get(column)) if column else ""


def record_book_score_html(game: pd.Series, label: str) -> str:
    points = float(game["Points"])
    opponent_points = float(game["OpponentPoints"])
    if "Combined Points" in label:
        detail = points + opponent_points
    elif "Victory" in label or "Defeat" in label:
        detail = abs(points - opponent_points)
    else:
        detail = None

    subtext = (
        f'<div class="record-sub">{detail:,.2f}</div>'
        if detail is not None
        else ""
    )
    return f'<div class="record-book-score">{points:,.2f}-{opponent_points:,.2f}{subtext}</div>'


def history_record_book(ledger: pd.DataFrame, schools: pd.DataFrame, title: str = "Record Book") -> None:
    if ledger.empty:
        return
    winners = ledger.loc[ledger["Result"].eq("W")]
    losses = ledger.loc[ledger["Result"].eq("L")]
    candidates = [
        ("Highest Score", lambda games: games.sort_values("Points", ascending=False).head(1)),
        ("Lowest Score", lambda games: games.sort_values("Points").head(1)),
        ("Highest Score in Loss", lambda games: games.loc[games["Result"].eq("L")].sort_values("Points", ascending=False).head(1)),
        ("Lowest Score in Win", lambda games: games.loc[games["Result"].eq("W")].sort_values("Points").head(1)),
        ("Largest Victory", lambda games: games.loc[games["Result"].eq("W")].sort_values("Margin", ascending=False).head(1)),
        ("Closest Victory", lambda games: games.loc[games["Result"].eq("W")].sort_values("Margin").head(1)),
        ("Most Combined Points", lambda games: games.assign(Combined=games["Points"] + games["OpponentPoints"]).sort_values("Combined", ascending=False).head(1)),
        ("Least Combined Points", lambda games: games.assign(Combined=games["Points"] + games["OpponentPoints"]).sort_values("Combined").head(1)),
        ("Largest Defeat", lambda games: games.loc[games["Result"].eq("L")].sort_values("Margin").head(1)),
        ("Closest Defeat", lambda games: games.loc[games["Result"].eq("L")].sort_values("Margin", ascending=False).head(1)),
    ]
    rows = []
    teams = team_lookup(schools)
    team_specific = ledger["Team"].nunique() == 1
    if not team_specific:
        candidates = [
            candidate
            for candidate in candidates
            if candidate[0] not in {"Largest Defeat", "Closest Defeat"}
        ]
    sections = [("All-Time", ledger)]
    sections.extend(
        (f"{year} Season", ledger.loc[ledger["Year"].eq(year)])
        for year in sorted(ledger["Year"].dropna().astype(int).unique(), reverse=True)
    )
    for section_label, year_games in sections:
        column_count = 4 if team_specific else 5
        rows.append(f'<tr><th colspan="{column_count}" style="text-align:left;font-size:18px;color:#111827;background:#eef2f7;">{esc(section_label)}</th></tr>')
        for label, selector in candidates:
            frame = selector(year_games)
            if frame.empty:
                continue
            game = frame.iloc[0]
            team = clean_text(game["Team"])
            logo = clean_text(teams.get(team, {}).get("logo"))
            opponent = clean_text(game["Opponent"])
            opponent_logo = clean_text(teams.get(opponent, {}).get("logo"))
            score_html = record_book_score_html(game, label)
            game_period = (
                f'{int(game["Year"])} · Week {int(game["Week"])}'
                if section_label == "All-Time"
                else f'Week {int(game["Week"])}'
            )
            rows.append(
                f"""<tr><td>{esc(label)}</td>{f'<td><div class="history-team" style="justify-content:flex-end;">{f"""<div class="history-team-name">{esc(team)}</div><img src="{esc(logo)}" alt="{esc(team)}">""" if logo else f"""<div class="history-team-name">{esc(team)}</div>"""}</div></td>' if not team_specific else ''}<td>{score_html}</td><td><div class="history-team">{f'<img src="{esc(opponent_logo)}" alt="{esc(opponent)}">' if opponent_logo else ''}<div class="history-team-name">{esc(opponent)}</div></div></td><td>{esc(game_period)}</td></tr>"""
            )
    team_header = "" if team_specific else "<th>Team</th>"
    st.html(f'<div class="history-section-title"><span>{esc(title)}</span><div></div></div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Record</th>{team_header}<th>Score</th><th>Opponent</th><th>Week</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def history_champions(
    ledger: pd.DataFrame,
    schools: pd.DataFrame,
    bowls: pd.DataFrame,
    conference: str = "",
) -> None:
    source = ledger.copy()
    if conference:
        source = source.loc[source["Conference"].eq(conference)]
    source = source.drop_duplicates(["Year", "Week", "Team", "Opponent"])
    if source.empty:
        return
    teams = team_lookup(schools)
    sections = []
    conference_champions = source.loc[
        conference_championship_mask(source) & source["Result"].eq("W")
    ]
    national_games = source.loc[national_postseason_mask(source)]
    if not conference:
        national_games = national_games.loc[national_games["Result"].eq("W")]
    groups = [
        (
            "Conference Championships",
            conference_champions,
            not conference,
        ),
        (
            "National Championship",
            national_games,
            False,
        ),
    ]
    for title, group, show_conference in groups:
        if group.empty:
            continue
        star_class = "conference" if title == "Conference Championships" else "national"
        rows = []
        for year, year_games in group.sort_values(["Year", "Week"], ascending=[False, False]).groupby("Year", sort=False):
            column_count = 5 if show_conference else 4
            rows.append(f'<tr><th colspan="{column_count}" style="text-align:left;font-size:18px;color:#111827;background:#eef2f7;">{int(year)} Season</th></tr>')
            for _, game in year_games.iterrows():
                team = clean_text(game["Team"])
                opponent = clean_text(game["Opponent"])
                team_logo = clean_text(teams.get(team, {}).get("logo"))
                opponent_logo = clean_text(teams.get(opponent, {}).get("logo"))
                event = bowl_for_notes(game["Notes"], bowls)
                event_logo = clean_text(event.get("logo"))
                event_html = (
                    f'<img src="{esc(event_logo)}" alt="{esc(game["Notes"])}" title="{esc(game["Notes"])}" style="width:44px;height:36px;object-fit:contain;">'
                    if event_logo
                    else esc(game["Notes"])
                )
                winner_star = (
                    f'<span class="champion-star {star_class}" title="Winner">&#9733;</span>'
                    if game["Result"] == "W"
                    else '<span style="width:24px;flex-shrink:0;"></span>'
                )
                rows.append(
                    f"""<tr><td>{event_html}</td>{f'<td>{esc(game["Conference"])}</td>' if show_conference else ''}<td><div class="history-team" style="justify-content:flex-end;">{winner_star}{f'<div class="history-team-name">{esc(team)}</div><img src="{esc(team_logo)}" alt="{esc(team)}">' if team_logo else f'<div class="history-team-name">{esc(team)}</div>'}</div></td><td>{float(game["Points"]):,.2f}-{float(game["OpponentPoints"]):,.2f}</td><td><div class="history-team">{f'<img src="{esc(opponent_logo)}" alt="{esc(opponent)}">' if opponent_logo else ''}<div class="history-team-name">{esc(opponent)}</div></div></td></tr>"""
                )
        conference_header = "<th>Conference</th>" if show_conference else ""
        winner_header = "Champion" if title == "Conference Championships" else "Winner"
        sections.append(f'<div class="history-section-title"><span>{esc(title)}</span><div></div></div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Event</th>{conference_header}<th>{winner_header}</th><th>Score</th><th>Opponent</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')
    if sections:
        st.html("".join(sections))


def conference_history_matrix(ledger: pd.DataFrame, schools: pd.DataFrame, conference: str) -> None:
    games = ledger.loc[ledger["Conference"].eq(conference) & ledger["OpponentConference"].eq(conference)]
    lookup = team_lookup(schools)
    teams = sorted(
        team
        for team, info in lookup.items()
        if clean_text(info.get("conference")) == conference
    )
    if not teams:
        return
    headers = "".join(
        f'<th>{f"""<img src="{esc(lookup.get(team, {}).get("logo"))}" alt="{esc(team)}" title="{esc(team)}" style="width:38px;height:38px;object-fit:contain;">""" if clean_text(lookup.get(team, {}).get("logo")) else esc(team)}</th>'
        for team in teams
    )
    rows = []
    for team in teams:
        cells = []
        for opponent in teams:
            if team == opponent:
                cells.append('<td style="background:#111827;color:#fff;text-align:center;">-</td>')
                continue
            series = games.loc[games["Team"].eq(team) & games["Opponent"].eq(opponent)]
            wins = int(series["Result"].eq("W").sum())
            losses = int(series["Result"].eq("L").sum())
            points = series["Points"].sum()
            opponent_points = series["OpponentPoints"].sum()
            rivalry = ""
            if not series.empty and "Rivalry" in series.columns:
                rivalries = series["Rivalry"].map(clean_text)
                rivalry = next((name for name in rivalries if name), "")
            rivalry_html = f'<br><span class="history-grid-rivalry">{esc(rivalry)}</span>' if rivalry else ""
            cells.append(f'<td style="text-align:center;"><strong style="font-size:16px;">{wins}-{losses}</strong><br><span style="font-size:13px;color:#64748b;">{points:,.1f}-{opponent_points:,.1f}</span>{rivalry_html}</td>')
        team_logo = clean_text(lookup.get(team, {}).get("logo"))
        rows.append(f'<tr><th style="text-align:center;">{f"""<img src="{esc(team_logo)}" alt="{esc(team)}" title="{esc(team)}" style="width:38px;height:38px;object-fit:contain;">""" if team_logo else esc(team)}</th>{"".join(cells)}</tr>')
    st.html(f'<div class="history-section-title"><span>All-Time Conference Matchups</span><div></div></div><div style="font-family:Rajdhani,sans-serif;font-size:14px;font-weight:800;color:#64748b;margin:-4px 0 9px;">Each cell is the row team’s record and points scored against the column opponent.</div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Row Team</th>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def team_history_yearbook(full_ledger: pd.DataFrame, schools: pd.DataFrame, team: str) -> None:
    games = full_ledger.loc[full_ledger["Team"].eq(team)]
    rows = []
    history_years = set(pd.to_numeric(games["Year"], errors="coerce").dropna().astype(int))
    history_years.add(current_roster_season())
    for year in sorted(history_years, reverse=True):
        season = games.loc[games["Year"].eq(year)].copy()
        conf = season.loc[season["ConferenceGame"]]
        bowl = season.loc[
            season["Notes"].str.contains("bowl", case=False, na=False)
            & ~conference_championship_mask(season)
        ]
        highlights = []
        if not bowl.empty:
            highlights.extend(
                f'{esc(game["Notes"])}: {game["Result"]} vs {esc(game["Opponent"])}, {game["Points"]:.2f}-{game["OpponentPoints"]:.2f}'
                for _, game in bowl.sort_values("Week").iterrows()
            )
        bowl_text = "<br>".join(highlights)
        year_totals = full_ledger.loc[full_ledger["Year"].eq(year)].groupby("Team", as_index=False).agg(
            PF=("Points", "sum"),
            PA=("OpponentPoints", "sum"),
        )
        pf_rank = pa_rank = None
        if not year_totals.empty and team in set(year_totals["Team"]):
            year_totals["PFRank"] = year_totals["PF"].rank(ascending=False, method="min")
            year_totals["PARank"] = year_totals["PA"].rank(ascending=True, method="min")
            team_ranks = year_totals.loc[year_totals["Team"].eq(team)].iloc[0]
            pf_rank = int(team_ranks["PFRank"])
            pa_rank = int(team_ranks["PARank"])
        overall_w, overall_l, overall_t = int(season["Result"].eq("W").sum()), int(season["Result"].eq("L").sum()), int(season["Result"].eq("T").sum())
        conf_w, conf_l, conf_t = int(conf["Result"].eq("W").sum()), int(conf["Result"].eq("L").sum()), int(conf["Result"].eq("T").sum())
        rows.append(
            f"""<tr><td>{int(year)}</td><td>{esc(historical_owner(schools, team, int(year)), "-")}</td><td>{record_html(overall_w, overall_l, overall_t, pct(overall_w, overall_l, overall_t))}</td><td>{record_html(conf_w, conf_l, conf_t, pct(conf_w, conf_l, conf_t))}</td><td>{season["Points"].sum():,.2f}{f' ({pf_rank})' if pf_rank is not None else ''}</td><td>{season["OpponentPoints"].sum():,.2f}{f' ({pa_rank})' if pa_rank is not None else ''}</td><td>{int((season["OpponentRank"].between(1,25) & season["Result"].eq("W")).sum())}</td><td style="text-align:left;">{bowl_text}</td></tr>"""
        )
    st.html(f'<div class="history-section-title"><span>Program Yearbook</span><div></div></div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Season</th><th>Owner</th><th>Record</th><th>Conf Record</th><th>PF</th><th>PA</th><th>Top-25 Wins</th><th>Bowl Result</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def team_opponent_series(ledger: pd.DataFrame, schools: pd.DataFrame, team: str) -> None:
    games = ledger.loc[ledger["Team"].eq(team)]
    lookup = team_lookup(schools)
    rows = []
    for opponent, series in games.groupby("Opponent"):
        last = series.sort_values(["Year", "Week"]).iloc[-1]
        logo = clean_text(lookup.get(opponent, {}).get("logo"))
        last_matchup = (
            f'{int(last["Year"])}, W{int(last["Week"])} · '
            f'{last["Result"]} {last["Points"]:.2f}-{last["OpponentPoints"]:.2f}'
        )
        rivalry = clean_text(last.get("Rivalry"))
        if rivalry:
            last_matchup = f'{last_matchup}<br>{render_rivalry_pill(rivalry)}'
        rows.append((len(series), f"""<tr><td><div class="history-team">{f'<img src="{esc(logo)}" alt="{esc(opponent)}">' if logo else ''}<div class="history-team-name">{esc(opponent)}</div></div></td><td>{len(series)}</td><td>{record_text(int(series["Result"].eq("W").sum()), int(series["Result"].eq("L").sum()), int(series["Result"].eq("T").sum()))}</td><td>{series["Points"].sum():,.2f}</td><td>{series["OpponentPoints"].sum():,.2f}</td><td>{last_matchup}</td></tr>"""))
    rows = [html for _, html in sorted(rows, key=lambda item: -item[0])]
    st.html(f'<div class="history-section-title"><span>Opponent Series</span><div></div></div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Opponent</th><th>Games</th><th>Record</th><th>PF</th><th>PA</th><th>Last Matchup</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def team_opponent_series_with_next_game(
    ledger: pd.DataFrame,
    full_schedule: pd.DataFrame,
    schools: pd.DataFrame,
    team: str,
) -> None:
    games = ledger.loc[ledger["Team"].eq(team)].copy()
    lookup = team_lookup(schools)
    upcoming = full_schedule.loc[
        full_schedule["TeamA"].eq(team) | full_schedule["TeamB"].eq(team)
    ].copy()
    if not upcoming.empty:
        upcoming["Week"] = pd.to_numeric(upcoming["Week"], errors="coerce")
        if "Year" in upcoming.columns:
            upcoming["Year"] = pd.to_numeric(upcoming["Year"], errors="coerce")
            played_pairs = set(
                games[["Year", "Week", "Opponent"]]
                .drop_duplicates()
                .itertuples(index=False, name=None)
            )
            upcoming = upcoming.loc[
                ~upcoming.apply(
                    lambda row: (
                        row.get("Year"),
                        row.get("Week"),
                        clean_text(row.get("TeamB"))
                        if clean_text(row.get("TeamA")) == team
                        else clean_text(row.get("TeamA")),
                    )
                    in played_pairs,
                    axis=1,
                )
            ]

    opponents = set(games["Opponent"].dropna().map(clean_text))
    if not upcoming.empty:
        opponents.update(
            upcoming.apply(
                lambda row: clean_text(row.get("TeamB"))
                if clean_text(row.get("TeamA")) == team
                else clean_text(row.get("TeamA")),
                axis=1,
            )
        )

    rows = []
    for opponent in sorted(opponents):
        if not opponent:
            continue
        series = games.loc[games["Opponent"].eq(opponent)]
        logo = clean_text(lookup.get(opponent, {}).get("logo"))
        next_games = upcoming.loc[
            (upcoming["TeamA"].eq(team) & upcoming["TeamB"].eq(opponent))
            | (upcoming["TeamB"].eq(team) & upcoming["TeamA"].eq(opponent))
        ].sort_values(["Year", "Week"] if "Year" in upcoming.columns else ["Week"])
        next_game = "-"
        series_rivalry = ""
        if not next_games.empty:
            next_row = next_games.iloc[0]
            year_label = (
                f'{int(next_row["Year"])}, '
                if "Year" in next_games.columns and not pd.isna(next_row.get("Year"))
                else ""
            )
            next_game = f'{year_label}W{int(next_row["Week"])}'
            next_rivalry = rivalry_name(next_row)
            if next_rivalry:
                series_rivalry = next_rivalry

        if series.empty:
            games_played = wins = losses = ties = 0
            points_for = points_against = 0.0
            last_matchup = "-"
        else:
            last = series.sort_values(["Year", "Week"]).iloc[-1]
            games_played = len(series)
            wins = int(series["Result"].eq("W").sum())
            losses = int(series["Result"].eq("L").sum())
            ties = int(series["Result"].eq("T").sum())
            points_for = float(series["Points"].sum())
            points_against = float(series["OpponentPoints"].sum())
            last_matchup = (
                f'{int(last["Year"])}, W{int(last["Week"])} - '
                f'{last["Result"]} {last["Points"]:.2f}-{last["OpponentPoints"]:.2f}'
            )
            last_rivalry = clean_text(last.get("Rivalry"))
            if last_rivalry:
                series_rivalry = series_rivalry or last_rivalry
        opponent_html = f"""<div class="history-team">{f'<img src="{esc(logo)}" alt="{esc(opponent)}">' if logo else ''}<div><div class="history-team-name">{esc(opponent)}</div>{render_rivalry_pill(series_rivalry) if series_rivalry else ''}</div></div>"""
        rows.append(
            (
                games_played,
                next_game == "-",
                f"""<tr class="{'rivalry-series-row' if series_rivalry else ''}"><td>{opponent_html}</td><td>{games_played}</td><td>{record_text(wins, losses, ties)}</td><td>{points_for:,.2f}</td><td>{points_against:,.2f}</td><td>{last_matchup}</td><td>{next_game}</td></tr>""",
            )
        )
    rows = [html for _, _, html in sorted(rows, key=lambda item: (-item[0], item[1], item[2]))]
    st.html(f'<div class="history-section-title"><span>Opponent Series</span><div></div></div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Opponent</th><th>Games</th><th>Record</th><th>PF</th><th>PA</th><th>Last Matchup</th><th>Next Game</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def team_starter_history(starters: pd.DataFrame, ledger: pd.DataFrame, team: str) -> None:
    if starters.empty:
        return
    resolver = official_team_resolver(pd.DataFrame({"School": [team]}))
    # Resolve each distinct team name once instead of once per starter row.
    official_names = {
        value: official_team_name(value, resolver) for value in starters["Team"].unique()
    }
    team_rows = starters.loc[starters["Team"].map(official_names).eq(team)].copy()
    team_rows["Year"] = pd.to_numeric(team_rows["Year"], errors="coerce")
    team_rows["Week"] = pd.to_numeric(team_rows["Week"], errors="coerce")
    team_rows["Points"] = pd.to_numeric(team_rows["Points"], errors="coerce")
    completed_pairs = set(
        ledger.loc[ledger["Team"].eq(team), ["Year", "Week"]]
        .drop_duplicates()
        .itertuples(index=False, name=None)
    )
    occurred = team_rows.loc[
        year_week_mask(team_rows, completed_pairs)
    ].drop_duplicates(["Year", "Week", "Player"], keep="last")
    started = occurred.loc[
        occurred["RosterSpot"].astype(str).eq("Starter")
    ].dropna(subset=["Player", "Points"]).drop_duplicates(["Year", "Week", "Player"], keep="last")
    if started.empty:
        return
    summary = started.groupby("Player").agg(Starts=("Player", "size"), Points=("Points", "sum"), Average=("Points", "mean"), Best=("Points", "max"), Position=("Position", "first")).reset_index()
    appearances = occurred.groupby("Player").size().rename("RosterGames").reset_index()
    summary = summary.merge(appearances, on="Player", how="left")
    summary["StartPct"] = summary["Starts"] / summary["RosterGames"].clip(lower=1)
    summary = summary.sort_values(["Points", "Starts"], ascending=[False, False])
    position_colors = {"QB": "#ef4444", "RB": "#f97316", "WR": "#eab308", "TE": "#22c55e"}
    body = "".join(f'<tr><td><span class="standings-rank">{index + 1}</span></td><td><div class="history-team"><img src="{esc(player_picture(row["Player"]))}" alt="{esc(row["Player"])}" onerror="{player_picture_fallback()}" style="border-radius:50%;object-fit:cover;object-position:center 12%;"><div style="display:flex;align-items:center;gap:7px;"><div class="history-team-name">{esc(row["Player"])}</div><span class="position-chip" style="background:{position_colors.get(clean_text(row["Position"]), "#e5e7eb")};">{esc(row["Position"])}</span></div></div></td><td>{int(row["Starts"])}</td><td>{row["StartPct"]:.1%}</td><td>{row["Points"]:,.2f}</td><td>{row["Average"]:,.2f}</td><td>{row["Best"]:,.2f}</td></tr>' for index, (_, row) in enumerate(summary.head(50).iterrows()))
    st.html(f'<div class="history-section-title"><span>All-Time Starter Production</span><div></div></div><div class="history-table-wrap"><table class="history-table"><thead><tr><th>Rank</th><th>Player</th><th>Starts</th><th>Start %</th><th>Points While Starting</th><th>Avg Start</th><th>Best Start</th></tr></thead><tbody>{body}</tbody></table></div>')


@loading_spinner("Loading league history...")
def render_league_history(ledger: pd.DataFrame, schools: pd.DataFrame, bowls: pd.DataFrame) -> None:
    history_hero(
        "League History",
        "The programs, performances, and ranked wins that have shaped the NCAA/NFL Crossover.",
        LEAGUE_LOGO,
    )
    aggregate = history_aggregate(ledger, schools)
    history_metrics(
        [
            (f'{ledger["Year"].nunique()}', "Seasons"),
            (f'{len(ledger) // 2:,}', "Completed Games"),
            (f'{len(aggregate)}', "Programs"),
            (f'{ledger["Points"].sum() / 2:,.2f}', "Points Scored"),
            (f'{int((ledger["OpponentRank"].between(1, 25) & ledger["Result"].eq("W")).sum())}', "Top-25 Wins"),
        ]
    )
    history_program_table(aggregate, schools)
    history_champions(ledger, schools, bowls)
    history_record_book(ledger, schools)


@loading_spinner("Loading conference history...")
def render_conference_history(
    ledger: pd.DataFrame,
    schools: pd.DataFrame,
    conferences: pd.DataFrame,
    bowls: pd.DataFrame,
    conference: str,
) -> None:
    conf_ledger = ledger.loc[ledger["Conference"].eq(conference)].copy()
    history_hero(
        f"{conference} History",
        "An all-time view of the conference's strongest programs and most meaningful victories.",
        conference_logo(conferences, conference),
        "#7dd3fc",
    )
    aggregate = history_aggregate(conf_ledger, schools)
    aggregate = aggregate.loc[aggregate["Conference"].eq(conference)].reset_index(drop=True)
    history_metrics(
        [
            (f'{conf_ledger["Year"].nunique()}', "Seasons"),
            (
                f'{int((national_championship_mask(conf_ledger) & conf_ledger["Result"].eq("W")).sum())}',
                "League Championships",
            ),
            (f'{int(conf_ledger["Result"].eq("W").sum())}', "Wins"),
            (f'{int((conf_ledger["OpponentRank"].between(1, 25) & conf_ledger["Result"].eq("W")).sum())}', "Top-25 Wins"),
        ],
        "#7dd3fc",
    )
    history_program_table(aggregate, schools)
    history_champions(conf_ledger, schools, bowls, conference)
    history_record_book(conf_ledger, schools, "Conference Record Book")
    conference_history_matrix(ledger, schools, conference)


@loading_spinner("Loading team history...")
def render_team_history(
    ledger: pd.DataFrame,
    schedule: pd.DataFrame,
    schools: pd.DataFrame,
    starters: pd.DataFrame,
    team: str,
) -> None:
    games = ledger.loc[ledger["Team"].eq(team)].copy()
    info = team_lookup(schools).get(team, {})
    wins = int(games["Result"].eq("W").sum())
    losses = int(games["Result"].eq("L").sum())
    ties = int(games["Result"].eq("T").sum())
    ranked_wins = int((games["OpponentRank"].between(1, 25) & games["Result"].eq("W")).sum())
    conference_titles = int(
        (conference_championship_mask(games) & games["Result"].eq("W")).sum()
    )
    national_titles = games.loc[
        national_championship_mask(games) & games["Result"].eq("W"),
        "Year",
    ].nunique()
    history_metrics(
        [
            (record_text(wins, losses, ties), "All-Time Record"),
            (f'{games["Points"].sum():,.2f}', "Points Scored"),
            (f"{ranked_wins}", "Top-25 Wins"),
            (f"{conference_titles}", "Conference Championships"),
            (f"{national_titles}", "National Championships"),
        ],
        clean_text(info.get("color"), "#c8102e"),
    )

    team_history_yearbook(ledger, schools, team)
    team_opponent_series_with_next_game(games, schedule, schools, team)
    history_record_book(games, schools, "Team Record Book")
    team_starter_history(starters, ledger, team)


def all_time_player_options(
    rosters: pd.DataFrame,
    starters: pd.DataFrame,
    drafts: pd.DataFrame,
) -> list[str]:
    names: set[str] = set()
    for frame, column in [
        (rosters, "player_name"),
        (starters, "Player"),
        (drafts, "Player"),
    ]:
        if not frame.empty and column in frame.columns:
            cleaned = (clean_text(value) for value in frame[column].dropna().unique())
            names.update(name for name in cleaned if name)
    return sorted(names, key=str.casefold)


def player_dynasty_snapshot(player: str) -> dict[str, object]:
    values, _ = load_dynasty_asset_values()
    values = values.copy()
    values["_player_key"] = values["player"].map(dynasty_player_key)
    match = values.loc[values["_player_key"].eq(dynasty_player_key(player))]
    if match.empty:
        return {
            "position": "", "team": "", "one_qb": 0, "superflex": 0,
            "one_qb_rank": "-", "superflex_rank": "-",
            "one_qb_overall": "-", "superflex_overall": "-",
        }
    row = match.iloc[0]
    position = clean_text(row.get("pos"))
    positional = values.loc[values["pos"].astype(str).eq(position)].copy()
    positional["one_qb_rank"] = pd.to_numeric(positional["value_1qb"], errors="coerce").rank(ascending=False, method="min")
    positional["superflex_rank"] = pd.to_numeric(positional["value_2qb"], errors="coerce").rank(ascending=False, method="min")
    values["one_qb_overall"] = pd.to_numeric(values["value_1qb"], errors="coerce").rank(ascending=False, method="min")
    values["superflex_overall"] = pd.to_numeric(values["value_2qb"], errors="coerce").rank(ascending=False, method="min")
    ranked = positional.loc[positional["_player_key"].eq(dynasty_player_key(player))].iloc[0]
    overall = values.loc[values["_player_key"].eq(dynasty_player_key(player))].iloc[0]
    return {
        "position": position,
        "team": clean_text(row.get("team")),
        "one_qb": float(pd.to_numeric(row.get("value_1qb"), errors="coerce") or 0),
        "superflex": float(pd.to_numeric(row.get("value_2qb"), errors="coerce") or 0),
        "one_qb_rank": f'{position}{int(ranked["one_qb_rank"])}',
        "superflex_rank": f'{position}{int(ranked["superflex_rank"])}',
        "one_qb_overall": f'OVR{int(overall["one_qb_overall"])}',
        "superflex_overall": f'OVR{int(overall["superflex_overall"])}',
    }


def last_season_player_finish(starters: pd.DataFrame, player: str) -> str:
    if starters.empty:
        return "-"
    history = starters.copy()
    history["Year"] = pd.to_numeric(history["Year"], errors="coerce")
    history["Week"] = pd.to_numeric(history["Week"], errors="coerce")
    history["Points"] = pd.to_numeric(history["Points"], errors="coerce")
    history = history.loc[
        history["Year"].lt(current_roster_season())
        & history["Points"].notna()
    ].sort_values(["Year", "Week", "Player"]).drop_duplicates(
        ["Year", "Week", "Player"], keep="last"
    )
    player_years = history.loc[history["Player"].astype(str).eq(player), "Year"].dropna()
    if player_years.empty:
        return "-"
    year = int(player_years.max())
    season = history.loc[history["Year"].eq(year)].copy()
    totals = season.groupby(["Player", "Position"], as_index=False)["Points"].sum()
    player_row = totals.loc[totals["Player"].eq(player)]
    if player_row.empty:
        return "-"
    position = clean_text(player_row.iloc[0]["Position"])
    position_totals = totals.loc[totals["Position"].astype(str).eq(position)].copy()
    position_totals["Rank"] = position_totals["Points"].rank(ascending=False, method="min")
    rank = int(position_totals.loc[position_totals["Player"].eq(player), "Rank"].iloc[0])
    totals["OverallRank"] = totals["Points"].rank(ascending=False, method="min")
    overall_rank = int(totals.loc[totals["Player"].eq(player), "OverallRank"].iloc[0])
    points = float(player_row.iloc[0]["Points"])
    points_label = f"{points:,.2f}".rstrip("0").rstrip(".")
    return f"{points_label} · {position}{rank} · OVR{overall_rank}"


def current_season_player_rank(starters: pd.DataFrame, player: str) -> str:
    if starters.empty:
        return "0 · - · OVR1"
    player_history = starters.loc[starters["Player"].astype(str).eq(player)]
    fallback_position = (
        clean_text(player_history.iloc[-1].get("Position"))
        if not player_history.empty
        else "-"
    )
    season = starters.copy()
    season["Year"] = pd.to_numeric(season["Year"], errors="coerce")
    season["Week"] = pd.to_numeric(season["Week"], errors="coerce")
    season["Points"] = pd.to_numeric(season["Points"], errors="coerce").fillna(0)
    season = season.loc[season["Year"].eq(current_roster_season())]
    season = season.sort_values(["Year", "Week", "Player"]).drop_duplicates(
        ["Year", "Week", "Player"], keep="last"
    )
    totals = season.groupby(["Player", "Position"], as_index=False)["Points"].sum()
    player_row = totals.loc[totals["Player"].astype(str).eq(player)]
    if player_row.empty:
        return f"0 · {fallback_position}1 · OVR1"
    position = clean_text(player_row.iloc[0]["Position"])
    position_totals = totals.loc[totals["Position"].astype(str).eq(position)].copy()
    position_totals["Rank"] = position_totals["Points"].rank(ascending=False, method="min")
    rank = int(position_totals.loc[position_totals["Player"].astype(str).eq(player), "Rank"].iloc[0])
    totals["OverallRank"] = totals["Points"].rank(ascending=False, method="min")
    overall_rank = int(
        totals.loc[totals["Player"].astype(str).eq(player), "OverallRank"].iloc[0]
    )
    points = float(player_row.iloc[0]["Points"])
    points_label = f"{points:,.2f}".rstrip("0").rstrip(".")
    return f"{points_label} · {position}{rank} · OVR{overall_rank}"


def render_player_current_ownership(
    player: str,
    rosters: pd.DataFrame,
    conferences: pd.DataFrame,
) -> None:
    owned = rosters.loc[rosters["player_name"].astype(str).eq(player)].copy()
    headers = []
    cells = []
    for conference in LEAGUE_ROSTER_ORDER:
        conf_logo = conference_logo(conferences, conference)
        headers.append(
            f'<th class="conf-head">{img_tag(conf_logo, conference, title=conference) if conf_logo else esc(conference)}</th>'
        )
        match = owned.loc[owned["league_name"].astype(str).eq(conference)]
        if match.empty:
            cells.append("<td></td>")
            continue
        row = match.iloc[0]
        team_logo = clean_text(row.get("team_logo"))
        team = clean_text(row.get("team_name"))
        cells.append(
            f'<td class="team-logo-cell">{f"""<img src="{esc(team_logo)}" alt="{esc(team)}" title="{esc(team)}">""" if team_logo else esc(team)}</td>'
        )
    taken_count = owned["league_name"].nunique()
    headers.append('<th class="taken-col">#</th>')
    cells.append(
        f'<td class="taken-col"><span class="taken-pill" style="background:{taken_color(taken_count, 12)};">{taken_count}</span></td>'
    )
    st.html(
        f'<div class="history-section-title"><span>Current League Ownership</span><div></div></div>'
        f'<div class="roster-scroll"><table class="roster-table league-matrix player-ownership-table">'
        f'<thead><tr>{"".join(headers)}</tr></thead><tbody><tr>{"".join(cells)}</tr></tbody></table></div>'
    )


@loading_spinner("Loading player history and charts...")
def render_player_dashboard(
    player: str,
    rosters: pd.DataFrame,
    starters: pd.DataFrame,
    drafts: pd.DataFrame,
    conferences: pd.DataFrame,
    schools: pd.DataFrame,
) -> None:
    current = rosters.loc[rosters["player_name"].astype(str).eq(player)].copy()
    history = starters.loc[starters["Player"].astype(str).eq(player)].copy()
    draft_history = drafts.loc[drafts["Player"].astype(str).eq(player)].copy()
    dynasty = player_dynasty_snapshot(player)
    position = first_value(current, "position", clean_text(dynasty.get("position")))

    st.html(
        f"""
<div class="player-profile-hero">
  <img src="{esc(player_picture(player))}" alt="{esc(player)}" onerror="{player_picture_fallback()}">
  <div>
    <div class="player-profile-kicker">League Player Archive</div>
    <div class="player-profile-name">{esc(player)}</div>
    <div class="player-profile-meta">{esc(position, "Position Unknown")}</div>
  </div>
</div>
"""
    )

    history["Points"] = pd.to_numeric(history.get("Points"), errors="coerce")
    history["Year"] = pd.to_numeric(history.get("Year"), errors="coerce")
    history["Week"] = pd.to_numeric(history.get("Week"), errors="coerce")
    all_weekly = starters.copy()
    all_weekly["Points"] = pd.to_numeric(all_weekly.get("Points"), errors="coerce")
    all_weekly["Year"] = pd.to_numeric(all_weekly.get("Year"), errors="coerce")
    all_weekly["Week"] = pd.to_numeric(all_weekly.get("Week"), errors="coerce")
    completed_pairs = set(
        all_weekly.loc[all_weekly["Points"].fillna(0).ne(0), ["Year", "Week"]]
        .drop_duplicates()
        .itertuples(index=False, name=None)
    )
    history = history.loc[
        year_week_mask(history, completed_pairs)
    ].copy()
    weekly_points = (
        history.dropna(subset=["Year", "Week", "Points"])
        .sort_values(["Year", "Week", "Conference", "Team"])
        .drop_duplicates(["Year", "Week", "Player"], keep="last")
        .copy()
    )
    actual_points = weekly_points["Points"]
    history_metrics(
        [
            (f"{current['league_name'].nunique()}", "Current Conferences"),
            (f"{len(draft_history):,}", "Times Drafted"),
            (f"{actual_points.sum():,.2f}", "League Points"),
            (f"{actual_points.max():,.2f}" if not actual_points.empty else "-", "Career High"),
        ],
        "#f2cf68",
    )
    player_value_metrics(
        dynasty,
        last_season_player_finish(starters, player),
        current_season_player_rank(starters, player),
    )

    render_player_current_ownership(player, rosters, conferences)

    draft_column, chart_column = st.columns([0.17, 0.83], gap="large")
    with draft_column:
        st.html('<div class="history-section-title"><span>Draft History</span><div></div></div>')
        if draft_history.empty:
            st.caption("This player has not appeared in a recorded league draft.")
        else:
            teams = team_lookup(schools)
            tiles = []
            draft_history = draft_history.copy()
            draft_history["Year"] = pd.to_numeric(draft_history["Year"], errors="coerce")
            draft_history["Round"] = pd.to_numeric(draft_history["Round"], errors="coerce")
            draft_history["Pick"] = pd.to_numeric(draft_history["Pick"], errors="coerce")
            draft_history = draft_history.sort_values(
                ["Year", "Type", "Round", "Pick"], ascending=[False, True, True, True]
            )
            for _, pick in draft_history.iterrows():
                team = clean_text(pick.get("Team"))
                info = teams.get(team, {})
                team_logo = clean_text(info.get("logo"))
                color = clean_text(info.get("color"), "#1a2030")
                pick_label = (
                    f'{int(pick["Round"])}.{int(pick["Pick"])}'
                    if not pd.isna(pick["Round"]) and not pd.isna(pick["Pick"])
                    else "-"
                )
                draft_type = clean_text(pick.get("Type"))
                draft_type = (
                    "Start-Up"
                    if match_key(draft_type) in {"startup", "start-up", "start up"}
                    else "Rookie"
                    if match_key(draft_type) == "rookie"
                    else draft_type
                )
                tiles.append(
                    f"""
<div class="player-draft-tile" style="--team-color:{esc(color)};">
  <span class="player-draft-pick">{esc(pick_label)}</span>
  {f'<img src="{esc(team_logo)}" alt="{esc(team)}" title="{esc(team)}">' if team_logo else '<span></span>'}
  <div>
    <div class="player-draft-year">{int(pick["Year"]) if not pd.isna(pick["Year"]) else "-"}</div>
    <div class="player-draft-meta">{esc(draft_type)} · {esc(pick.get("Conference"))}</div>
  </div>
</div>
"""
                )
            st.html(f'<div class="player-draft-stack">{"".join(tiles)}</div>')

    with chart_column:
        positive_weekly_points = weekly_points.loc[weekly_points["Points"].gt(0)].copy()
        chart_years = sorted(
            weekly_points["Year"].dropna().astype(int).unique(), reverse=True
        )
        selected_chart_year = st.selectbox(
            "Chart Year",
            ["All"] + chart_years,
            key=f"player_chart_year_{match_key(player)}",
        )
        displayed_chart_years = (
            chart_years if selected_chart_year == "All" else [selected_chart_year]
        )
        chart_axis = pd.DataFrame(
            [
                {
                    "Year": year,
                    "Week": week,
                    "Game": f"{year} W{week:02d}",
                }
                for year in sorted(displayed_chart_years)
                for week in range(1, 19)
            ]
        )
        chart_game_order = chart_axis["Game"].tolist()
        st.html('<div class="history-section-title"><span>Weekly Scoring Trend</span><div></div></div>')
        if not chart_years:
            st.caption("No completed weekly scoring history is available.")
        else:
            chart_data = positive_weekly_points.copy()
            if selected_chart_year != "All":
                chart_data = chart_data.loc[chart_data["Year"].eq(selected_chart_year)].copy()
            chart_data["Year"] = chart_data["Year"].astype(int)
            chart_data["Week"] = chart_data["Week"].astype(int)
            chart_data = chart_axis.merge(
                chart_data.drop(columns=["Game"], errors="ignore"),
                on=["Year", "Week"],
                how="left",
            )
            chart_data = chart_data.sort_values(["Year", "Week"]).reset_index(drop=True)
            plotted_chart_data = chart_data.dropna(subset=["Points"]).copy()
            plotted_points = pd.to_numeric(chart_data["Points"], errors="coerce").dropna()
            max_points = max(float(plotted_points.max()) * 1.2, 1) if not plotted_points.empty else 1
            base = alt.Chart(plotted_chart_data).encode(
                x=alt.X(
                    "Game:N",
                    sort=chart_game_order,
                    title=None,
                    scale=alt.Scale(domain=chart_game_order),
                    axis=alt.Axis(
                        labelAngle=-55,
                        labelColor="#64748b",
                        labelFont="Rajdhani",
                        labelFontSize=10,
                        labelLimit=80,
                        labelOverlap="greedy",
                        tickColor="#cbd5e1",
                        domainColor="#94a3b8",
                        grid=False,
                    ),
                ),
            )
            line = (
                base.mark_line(
                    color="#c8102e",
                    strokeWidth=3.5,
                    interpolate="monotone",
                    strokeCap="round",
                    strokeJoin="round",
                )
                .encode(
                    y=alt.Y(
                        "Points:Q",
                        title="Fantasy Points",
                        scale=alt.Scale(domain=[0, max_points]),
                        axis=alt.Axis(gridColor="#edf0f7", domain=False, tickColor="#cbd5e1"),
                    ),
                )
            )
            points = (
                base.transform_filter(alt.datum.Points > 0)
                .mark_circle(size=82, color="#c8102e", stroke="#ffffff", strokeWidth=2)
                .encode(
                    y=alt.Y("Points:Q", scale=alt.Scale(domain=[0, max_points])),
                    tooltip=[
                        alt.Tooltip("Year:O"),
                        alt.Tooltip("Week:O"),
                        alt.Tooltip("Points:Q", format=".2f"),
                    ],
                )
            )
            point_labels = (
                base.transform_filter(alt.datum.Points > 0)
                .mark_text(
                    dy=-13,
                    color="#111827",
                    font="Barlow Condensed",
                    fontSize=11,
                    fontWeight="bold",
                )
                .encode(
                    y=alt.Y("Points:Q", scale=alt.Scale(domain=[0, max_points])),
                    text=alt.Text("Points:Q", format=".2f"),
                )
            )
            points_chart = (
                (line + points + point_labels)
                .properties(height=336, background="#f8fafc")
                .configure_view(stroke=None)
                .configure_axis(
                    labelFont="Rajdhani",
                    titleFont="Barlow Condensed",
                    labelColor="#64748b",
                    titleColor="#334155",
                )
            )
            st.html('<div class="player-chart-shell" style="--accent:#c8102e;">')
            st.altair_chart(points_chart, width="stretch")
            st.html("</div>")

            rank_source = all_weekly.loc[
                year_week_mask(all_weekly, completed_pairs)
                & all_weekly["Position"].astype(str).eq(position)
                & all_weekly["Points"].notna()
            ].sort_values(["Year", "Week", "Player"]).drop_duplicates(
                ["Year", "Week", "Player"], keep="last"
            )
            rank_source["WeeklyRank"] = rank_source.groupby(["Year", "Week"])["Points"].rank(
                ascending=False, method="min"
            )
            player_ranks = rank_source.loc[rank_source["Player"].astype(str).eq(player)].copy()
            player_ranks = player_ranks.loc[player_ranks["Points"].ne(0)].copy()
            player_ranks["Year"] = player_ranks["Year"].astype(int)
            player_ranks["Week"] = player_ranks["Week"].astype(int)
            if selected_chart_year != "All":
                player_ranks = player_ranks.loc[
                    player_ranks["Year"].eq(selected_chart_year)
                ].copy()
            player_ranks = player_ranks.sort_values(["Year", "Week"]).reset_index(drop=True)
            player_ranks["GameOrder"] = range(len(player_ranks))
            player_ranks["Game"] = player_ranks.apply(
                lambda row: f'{int(row["Year"])} W{int(row["Week"]):02d}', axis=1
            )
            player_ranks["RankLabel"] = position + player_ranks["WeeklyRank"].astype(int).astype(str)
            rank_data = chart_axis.merge(
                player_ranks.drop(columns=["Game"], errors="ignore"),
                on=["Year", "Week"],
                how="left",
            )
            if not rank_data.empty:
                plotted_ranks = pd.to_numeric(rank_data["WeeklyRank"], errors="coerce").dropna()
                plotted_rank_data = rank_data.dropna(subset=["WeeklyRank"]).copy()
                max_rank = max(int(plotted_ranks.max()), 1) if not plotted_ranks.empty else 1
                rank_ceiling = max(10, ((max_rank + 9) // 10) * 10)
                rank_domain = [rank_ceiling, 1]
                rank_ticks = [1] + list(range(10, rank_ceiling + 1, 10))
                rank_base = alt.Chart(plotted_rank_data).encode(
                    x=alt.X(
                        "Game:N",
                        sort=chart_game_order,
                        title=None,
                        scale=alt.Scale(domain=chart_game_order),
                        axis=alt.Axis(
                            labelAngle=-55,
                            labelColor="#64748b",
                            labelFont="Rajdhani",
                            labelFontSize=10,
                            labelLimit=80,
                            labelOverlap="greedy",
                            tickColor="#cbd5e1",
                            domainColor="#94a3b8",
                            grid=False,
                        ),
                    ),
                    y=alt.Y(
                        "WeeklyRank:Q",
                        title=f"{position} Weekly Rank",
                        scale=alt.Scale(domain=rank_domain),
                        axis=alt.Axis(
                            grid=True,
                            gridColor="#cbd5e1",
                            gridOpacity=1,
                            gridWidth=1,
                            domain=True,
                            domainColor="#64748b",
                            domainWidth=1.5,
                            tickColor="#64748b",
                            tickWidth=1.5,
                            labels=True,
                            labelColor="#334155",
                            labelFontSize=12,
                            labelFontWeight="bold",
                            orient="left",
                            values=rank_ticks,
                            format="d",
                            labelPadding=7,
                            titlePadding=12,
                        ),
                    ),
                )
                rank_line = rank_base.mark_line(
                    color="#2563eb",
                    strokeWidth=3,
                    interpolate="monotone",
                    strokeCap="round",
                    strokeJoin="round",
                )
                rank_points = rank_base.mark_circle(
                    size=105, color="#ffffff", stroke="#2563eb", strokeWidth=3
                ).encode(
                    tooltip=[
                        alt.Tooltip("Year:O"),
                        alt.Tooltip("Week:O"),
                        alt.Tooltip("RankLabel:N", title="Weekly Rank"),
                        alt.Tooltip("Points:Q", format=".2f"),
                    ],
                )
                rank_labels = rank_base.mark_text(
                    dy=-13,
                    color="#111827",
                    font="Barlow Condensed",
                    fontSize=11,
                    fontWeight="bold",
                ).encode(
                    text="RankLabel:N",
                )
                rank_chart = (
                    (rank_line + rank_points + rank_labels)
                    .properties(height=389, background="#f8fafc")
                    .configure_view(stroke=None)
                    .configure_axis(
                        labelFont="Rajdhani",
                        titleFont="Barlow Condensed",
                        labelColor="#64748b",
                        titleColor="#334155",
                    )
                )
                st.html('<div class="history-section-title"><span>Weekly Position Rank</span><div></div></div>')
                st.html('<div class="player-chart-shell" style="--accent:#f2cf68;">')
                st.altair_chart(rank_chart, width="stretch")
                st.html("</div>")

    st.html('<div class="history-section-title"><span>League History</span><div></div></div>')
    if history.empty:
        st.caption("No historical league roster records are available.")
        return
    status_symbols = {
        "Starter": ("✅", "Starter"),
        "Bench": ("❌", "Bench"),
        "Reserve": ("🏥", "Injured Reserve"),
        "Taxi": ("🚕", "Taxi"),
    }
    headers = ["<th>Week</th>"] + [
        f'<th>{img_tag(conference_logo(conferences, conference), conference, "conf-logo-history", conference) or esc(conference)}</th>'
        for conference in LEAGUE_ROSTER_ORDER
    ] + ["<th>Start %</th>", "<th>Position Rank</th>", "<th>Overall Rank</th>", "<th>Points</th>"]
    rows = []
    weekly_rank_source = all_weekly.loc[
        year_week_mask(all_weekly, completed_pairs)
        & all_weekly["Points"].notna()
    ].sort_values(["Year", "Week", "Player"]).drop_duplicates(
        ["Year", "Week", "Player"], keep="last"
    )
    weekly_rank_source["OverallRank"] = weekly_rank_source.groupby(
        ["Year", "Week"]
    )["Points"].rank(ascending=False, method="min")
    weekly_rank_source["PositionRank"] = weekly_rank_source.groupby(
        ["Year", "Week", "Position"]
    )["Points"].rank(ascending=False, method="min")
    player_weekly_ranks = weekly_rank_source.loc[
        weekly_rank_source["Player"].astype(str).eq(player)
    ].set_index(["Year", "Week"])
    positive_points = weekly_points.loc[weekly_points["Points"].gt(0), "Points"]
    min_points = float(positive_points.min()) if not positive_points.empty else 0
    max_points = float(positive_points.max()) if not positive_points.empty else 1
    def points_heat(value: float) -> str:
        if value == 0:
            return "#eef2f7"
        ratio = (value - min_points) / max(max_points - min_points, 1)
        if ratio < 0.5:
            red, green, blue = 254, int(226 + (ratio * 2 * 23)), int(226 - (ratio * 2 * 31))
        else:
            shifted = (ratio - 0.5) * 2
            red, green, blue = int(254 - shifted * 34), int(249 + shifted * 3), int(195 - shifted * 12)
        return f"rgb({red},{green},{blue})"
    player_years = sorted(history["Year"].dropna().astype(int).unique(), reverse=True)
    for year in player_years:
        rows.append(
            f'<tr class="season-row"><th colspan="17">{year} Season</th></tr>'
        )
        year_history = history.loc[history["Year"].eq(year)].copy()
        denominator = ACTIVE_CONFERENCE_COUNT_BY_YEAR.get(year, year_history["Conference"].nunique())
        completed_year_weeks = sorted(
            {
                int(week)
                for completed_year, week in completed_pairs
                if int(completed_year) == year
            },
            reverse=True,
        )
        for week in completed_year_weeks:
            week_history = year_history.loc[year_history["Week"].eq(week)]
            cells = [f"<td>Week {week}</td>"]
            for conference in LEAGUE_ROSTER_ORDER:
                conf_rows = week_history.loc[
                    week_history["Conference"].astype(str).eq(conference)
                ]
                if conf_rows.empty:
                    cells.append('<td><span class="player-status" title="Not on roster">—</span></td>')
                    continue
                statuses = conf_rows["RosterSpot"].dropna().astype(str).tolist()
                status = next(
                    (candidate for candidate in ["Starter", "Bench", "Reserve", "Taxi"] if candidate in statuses),
                    "",
                )
                symbol, label = status_symbols.get(status, ("—", "Not on roster"))
                cells.append(
                    f'<td><span class="player-status" title="{esc(label)}">{symbol}</span></td>'
                )
            starts = week_history.loc[
                week_history["RosterSpot"].astype(str).eq("Starter"), "Conference"
            ].nunique()
            cells.append(f"<td>{starts / max(denominator, 1):.0%}</td>")
            rank_key = (float(year), float(week))
            if rank_key in player_weekly_ranks.index:
                rank_row = player_weekly_ranks.loc[rank_key]
                if isinstance(rank_row, pd.DataFrame):
                    rank_row = rank_row.iloc[0]
                rank_position = clean_text(rank_row.get("Position"), position)
                cells.append(f'<td>{esc(rank_position)}{int(rank_row["PositionRank"])}</td>')
                cells.append(f'<td>OVR{int(rank_row["OverallRank"])}</td>')
            else:
                cells.append("<td></td>")
                cells.append("<td></td>")
            points = weekly_points.loc[
                weekly_points["Year"].eq(year) & weekly_points["Week"].eq(week),
                "Points",
            ]
            if points.empty:
                cells.append("<td></td>")
            else:
                point_value = float(points.iloc[0])
                cells.append(
                    f'<td style="background:{points_heat(point_value)};font-weight:900;">{point_value:,.2f}</td>'
                )
            rows.append(f"<tr>{''.join(cells)}</tr>")
    st.html(
        f'<div class="history-table-wrap"><table class="history-table player-history-matrix">'
        f'<thead><tr>{"".join(headers)}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
    )


@loading_spinner("Loading league rules...")
def render_rules() -> None:
    st.html(
        """
<div class="rules-hero">
  <div class="rules-kicker">Official League Guide</div>
  <div class="rules-title">NCAA/NFL College Football Crossover</div>
  <div class="rules-sub">
    A 12-conference, 144-team dynasty ecosystem built around college football structure:
    conference play, non-conference games, conference championships, bowl season,
    weekly rankings, and the College Football Playoff.
  </div>
</div>

<div class="rules-grid">
  <div class="rules-card" style="--accent:#c8102e;">
    <div class="rules-card-title">Overview</div>
    <p>
      The NCAA/NFL Football Crossover consists of 12, 12-team conferences, each
      representing a conference in the college football landscape.
    </p>
    <p>
      The league includes in-conference and out-of-conference games, conference
      championships, bowl season, weekly rankings, and a playoff.
    </p>
  </div>
  <div class="rules-card" style="--accent:#1d4ed8;">
    <div class="rules-card-title">Setup</div>
    <p>There are two groups of conferences in the league.</p>
    <div class="rules-table-wrap">
      <table class="rules-table">
        <thead><tr><th>Power 6</th><th>Group of 6</th></tr></thead>
        <tbody>
          <tr><td>Big XII</td><td>Sun Belt</td></tr>
          <tr><td>Big Ten</td><td>MAC</td></tr>
          <tr><td>PAC</td><td>MW</td></tr>
          <tr><td>ACC</td><td>American</td></tr>
          <tr><td>SEC</td><td>C-USA</td></tr>
          <tr><td>The 6ix</td><td>The 12</td></tr>
        </tbody>
      </table>
    </div>
    <ul>
      <li>Owners may own one Power 6 team and one Group of 6 team at the same time.</li>
      <li>Power 6 orphans are offered to Group of 6 owners before the public.</li>
    </ul>
  </div>
</div>

<div class="rules-grid">
  <div class="rules-card" style="--accent:#16a34a;">
    <div class="rules-card-title">Roster</div>
    <p>All teams use the same general roster size.</p>
    <div class="rules-pill-row">
      <span class="rules-pill">8 Starters</span>
      <span class="rules-pill">12 Bench</span>
      <span class="rules-pill">5 Taxi</span>
    </div>
    <div class="rules-note">Taxi size changed for 2026.</div>
    <div class="rules-table-wrap">
      <table class="rules-table">
        <thead><tr><th>Slot</th><th>Power 6</th><th>Group of 6</th></tr></thead>
        <tbody>
          <tr><td>Starter 1</td><td>QB</td><td>QB</td></tr>
          <tr><td>Starter 2</td><td>RB</td><td>RB</td></tr>
          <tr><td>Starter 3</td><td>RB</td><td>RB</td></tr>
          <tr><td>Starter 4</td><td>WR</td><td>WR</td></tr>
          <tr><td>Starter 5</td><td>WR</td><td>WR</td></tr>
          <tr><td>Starter 6</td><td>TE</td><td>TE</td></tr>
          <tr><td>Starter 7</td><td>SUPERFLEX</td><td>FLEX</td></tr>
          <tr><td>Starter 8</td><td>FLEX</td><td>FLEX</td></tr>
        </tbody>
      </table>
    </div>
    <p>The Power 6 receives a slight lineup advantage without removing the Group of 6's ability to compete.</p>
  </div>
  <div class="rules-card" style="--accent:#7c3aed;">
    <div class="rules-card-title">Taxi Squad</div>
    <p>All teams have 5 taxi slots at their disposal.</p>
    <p>Taxi slots lock at the beginning of the NFL season.</p>
    <div class="rules-note">A Week 4 lock was discussed but did not receive enough support, so the existing lock timing remains.</div>
  </div>
</div>

<div class="rules-grid">
  <div class="rules-card" style="--accent:#0f766e;">
    <div class="rules-card-title">Schedule</div>
    <div class="rules-note">Schedule format changed for 2026.</div>
    <div class="rules-table-wrap">
      <table class="rules-table">
        <thead><tr><th>Weeks</th><th>Stage</th></tr></thead>
        <tbody>
          <tr><td>Week 1</td><td>Out-of-conference game</td></tr>
          <tr><td>Weeks 2-12</td><td>Conference play</td></tr>
          <tr><td>Week 13</td><td>Conference championship; non-title teams play an OOC game</td></tr>
          <tr><td>Weeks 14-17</td><td>College Football Playoff / Bowl SZN</td></tr>
        </tbody>
      </table>
    </div>
    <p>There are playoff games in Weeks 13 and 14. Teams have 12 weeks to prepare for these byes.</p>
  </div>
  <div class="rules-card" style="--accent:#d97706;">
    <div class="rules-card-title">College Football Playoff</div>
    <div class="rules-note">Playoff qualification changed for 2026.</div>
    <p>12 teams qualify through a mix of auto-bids and at-large selections.</p>
    <div class="rules-table-wrap">
      <table class="rules-table">
        <thead><tr><th>Bid</th><th>Qualifier</th></tr></thead>
        <tbody>
          <tr><td>P6 Auto-Bid 1</td><td>Big XII conference champion</td></tr>
          <tr><td>P6 Auto-Bid 2</td><td>Big Ten conference champion</td></tr>
          <tr><td>P6 Auto-Bid 3</td><td>ACC conference champion</td></tr>
          <tr><td>P6 Auto-Bid 4</td><td>SEC conference champion</td></tr>
          <tr><td>P6 Auto-Bid 5</td><td>PAC conference champion</td></tr>
          <tr><td>P6 Auto-Bid 6</td><td>6IX conference champion</td></tr>
          <tr><td>Go6 Auto-Bid 1</td><td>Highest ranked Group of 6 conference champion</td></tr>
          <tr><td>Go6 Auto-Bid 2</td><td>Second highest ranked Group of 6 conference champion</td></tr>
          <tr><td>At-large 1-4</td><td>Four highest ranked non-auto-bid teams</td></tr>
        </tbody>
      </table>
    </div>
    <p>The CFP is not necessarily the top 12 teams in the nation. Group of 6 teams need some loving too.</p>
  </div>
</div>

<div class="rules-grid">
  <div class="rules-card rules-card-wide" style="--accent:#2563eb;">
    <div class="rules-card-title">Ranking System</div>
    <p>The Pearson Poll uses a proprietary blend of on-field results and team performance data to rank all 144 programs.</p>
  </div>
</div>

<div class="rules-grid rules-grid-thirds">
  <div class="rules-card" style="--accent:#991b1b;">
    <div class="rules-card-title">Tiebreakers</div>
    <p>Standings are determined by:</p>
    <div class="rules-pill-row">
      <span class="rules-pill">1. Conference Record</span>
      <span class="rules-pill">2. Head-to-Head</span>
      <span class="rules-pill">3. Total PF</span>
      <span class="rules-pill">4. Total Record</span>
    </div>
  </div>
  <div class="rules-card" style="--accent:#4a5a78;">
    <div class="rules-card-title">Draft Order</div>
    <p>Draft order is determined by Max PF at the conclusion of the full season, after Week 18.</p>
    <ul>
      <li>Conference champion picks 12th.</li>
      <li>Conference runner-up picks 11th.</li>
      <li>National champion, if different from conference champion, automatically picks 12th in his conference.</li>
    </ul>
  </div>
</div>
"""
    )


@st.cache_data(show_spinner="Calculating rankings through selected week...", max_entries=32)
def through_week(schedule: pd.DataFrame, scores: pd.DataFrame, week: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    schedule_part = schedule.loc[schedule["Week"].le(week)].copy()
    scores_part = scores.loc[scores["Week"].le(week)].copy()
    return schedule_part, scores_part


def percentile_rating(values: pd.Series) -> pd.Series:
    """Map a league-wide metric to a tie-aware 0-100 empirical percentile."""
    numeric = pd.to_numeric(values, errors="coerce").fillna(0.0)
    if len(numeric) <= 1:
        return pd.Series(50.0, index=numeric.index)
    ranks = numeric.rank(method="average", ascending=True)
    return (ranks - 1.0) / (len(numeric) - 1.0) * 100.0


def best_ball_projection(roster: pd.DataFrame, superflex: bool) -> float:
    """Return the optimal legal projected lineup total for one team-week."""
    if roster.empty:
        return 0.0
    available = roster.copy()
    available["ProjectedPoints"] = pd.to_numeric(
        available["ProjectedPoints"], errors="coerce"
    ).fillna(0.0).clip(lower=0.0)
    available["position"] = available["position"].astype(str).str.upper()
    available = available.loc[available["position"].isin(POSITIONS)].copy()
    available = available.sort_values("ProjectedPoints", ascending=False)

    used: set[object] = set()
    total = 0.0
    for position, count in (("QB", 1), ("RB", 2), ("WR", 2), ("TE", 1)):
        choices = available.loc[
            available["position"].eq(position) & ~available.index.isin(used)
        ].head(count)
        used.update(choices.index)
        total += float(choices["ProjectedPoints"].sum())

    remaining = available.loc[~available.index.isin(used)].copy()
    if superflex:
        best_extra = 0.0
        flex_candidates = remaining.loc[remaining["position"].isin(["RB", "WR", "TE"])]
        for flex_index, flex_player in flex_candidates.iterrows():
            superflex_pool = remaining.drop(index=flex_index)
            superflex_points = (
                float(superflex_pool.iloc[0]["ProjectedPoints"])
                if not superflex_pool.empty
                else 0.0
            )
            best_extra = max(
                best_extra,
                float(flex_player["ProjectedPoints"]) + superflex_points,
            )
        total += best_extra
    else:
        total += float(
            remaining.loc[remaining["position"].isin(["RB", "WR", "TE"])]
            .head(2)["ProjectedPoints"]
            .sum()
        )
    return total


def pearson_poll_signature(*frames: pd.DataFrame) -> str:
    """Fingerprint the Pearson Poll inputs for its disk cache key."""
    parts = []
    for frame in frames:
        if frame is None or frame.empty:
            parts.append("0")
            continue
        hashed = pd.util.hash_pandas_object(frame.astype(str), index=False)
        parts.append(f"{len(frame)}:{int(hashed.sum()) & 0xFFFFFFFFFFFFFFFF:x}")
    return "|".join(parts)


@st.cache_data(
    persist="disk",
    show_spinner="Calculating the Pearson Poll...",
    max_entries=32,
)
def build_pearson_poll(
    season: int,
    selected_week: int,
    _schedule: pd.DataFrame,
    _npl_schedule: pd.DataFrame,
    _scores: pd.DataFrame,
    _schools: pd.DataFrame,
    _rosters: pd.DataFrame,
    _projections: pd.DataFrame,
    data_signature: str = "",
) -> pd.DataFrame:
    # The source tables are excluded from Streamlit's cache key; data_signature
    # stands in for them so new scores or schedules never hit a stale entry.
    del data_signature
    schedule = _schedule
    npl_schedule = _npl_schedule
    scores = _scores
    schools = _schools
    rosters = _rosters
    projections = _projections
    columns = [
        "Rank", "ConferenceRank", "Team", "Conference", "PearsonRating",
        "WinRating", "ScoringRating", "WeightedWins", "Wins", "Losses",
        "Ties", "Games", "WinPct", "NCAAWins", "NCAALosses", "NCAATies",
        "NCAAGames", "NCAACredit", "NPLTier", "NPLWinValue", "NPLWins",
        "NPLLosses", "NPLTies", "NPLGames", "NPLCredit", "ActualPoints",
        "ProjectedPoints", "SeasonForecast",
    ]
    teams = (
        schools[["School", "Conference"]]
        .dropna(subset=["School", "Conference"])
        .drop_duplicates("School")
        .rename(columns={"School": "Team"})
        .reset_index(drop=True)
    )
    if teams.empty:
        return pd.DataFrame(columns=columns)

    completed_ncaa_schedule = schedule.loc[
        pd.to_numeric(schedule["Week"], errors="coerce").le(selected_week)
    ].copy()
    completed_npl_schedule = npl_schedule.loc[
        pd.to_numeric(npl_schedule["Week"], errors="coerce").le(selected_week)
    ].copy()
    completed_schedule = combine_schedule_frames(
        completed_ncaa_schedule,
        completed_npl_schedule,
    )
    completed_scores = scores.loc[
        pd.to_numeric(scores["Week"], errors="coerce").le(selected_week)
    ].copy()
    combined_standings = build_standings(completed_schedule, completed_scores, schools)
    ncaa_standings = build_standings(completed_ncaa_schedule, completed_scores, schools)
    npl_standings = build_npl_standings(completed_npl_schedule, completed_scores, schools)
    standing_columns = [
        "team", "league_wins", "league_losses", "league_ties",
        "league_games", "league_win_pct",
    ]
    if combined_standings.empty:
        records = pd.DataFrame(columns=standing_columns)
    else:
        records = combined_standings[standing_columns].copy()
    teams = teams.merge(records, left_on="Team", right_on="team", how="left")
    teams = teams.drop(columns=["team"], errors="ignore")
    teams = teams.rename(
        columns={
            "league_wins": "Wins",
            "league_losses": "Losses",
            "league_ties": "Ties",
            "league_games": "Games",
            "league_win_pct": "WinPct",
        }
    )
    for column in ("Wins", "Losses", "Ties", "Games", "WinPct"):
        teams[column] = pd.to_numeric(teams[column], errors="coerce").fillna(0.0)

    ncaa_details = ncaa_standings[
        ["team", "league_wins", "league_losses", "league_ties", "league_games"]
    ].rename(
        columns={
            "league_wins": "NCAAWins",
            "league_losses": "NCAALosses",
            "league_ties": "NCAATies",
            "league_games": "NCAAGames",
        }
    ) if not ncaa_standings.empty else pd.DataFrame(
        columns=["team", "NCAAWins", "NCAALosses", "NCAATies", "NCAAGames"]
    )
    teams = teams.merge(ncaa_details, left_on="Team", right_on="team", how="left")
    teams = teams.drop(columns=["team"], errors="ignore")

    npl_details = npl_standings[
        ["team", "tier", "wins", "losses", "ties", "games"]
    ].rename(
        columns={
            "tier": "NPLTier",
            "wins": "NPLWins",
            "losses": "NPLLosses",
            "ties": "NPLTies",
            "games": "NPLGames",
        }
    ) if not npl_standings.empty else pd.DataFrame(
        columns=["team", "NPLTier", "NPLWins", "NPLLosses", "NPLTies", "NPLGames"]
    )
    teams = teams.merge(npl_details, left_on="Team", right_on="team", how="left")
    teams = teams.drop(columns=["team"], errors="ignore")
    for column in (
        "NCAAWins", "NCAALosses", "NCAATies", "NCAAGames",
        "NPLWins", "NPLLosses", "NPLTies", "NPLGames",
    ):
        teams[column] = pd.to_numeric(teams[column], errors="coerce").fillna(0.0)

    ncaa_credit = {}
    if not ncaa_standings.empty:
        ncaa_credit = {
            clean_text(row["team"]): float(row["league_wins"]) + 0.5 * float(row["league_ties"])
            for _, row in ncaa_standings.iterrows()
        }
    npl_credit: dict[str, float] = {}
    scores_by_team_week = score_lookup(completed_scores)
    tier_win_values = {1: 1.5, 2: 1.25, 3: 1.0, 4: 0.75}
    for _, game in completed_npl_schedule.iterrows():
        week = pd.to_numeric(game.get("Week"), errors="coerce")
        tier = pd.to_numeric(game.get("Tier"), errors="coerce")
        team_a = clean_text(game.get("TeamA"))
        team_b = clean_text(game.get("TeamB"))
        if pd.isna(week) or not team_a or not team_b:
            continue
        score_a = scores_by_team_week.get((match_key(team_a), int(week)))
        score_b = scores_by_team_week.get((match_key(team_b), int(week)))
        if not is_completed_score(score_a, score_b):
            continue
        win_value = tier_win_values.get(int(tier), 1.0) if not pd.isna(tier) else 1.0
        npl_credit.setdefault(team_a, 0.0)
        npl_credit.setdefault(team_b, 0.0)
        if score_a > score_b:
            npl_credit[team_a] += win_value
        elif score_b > score_a:
            npl_credit[team_b] += win_value
        else:
            npl_credit[team_a] += win_value / 2.0
            npl_credit[team_b] += win_value / 2.0
    teams["WeightedWins"] = teams["Team"].map(
        lambda team: ncaa_credit.get(clean_text(team), 0.0) + npl_credit.get(clean_text(team), 0.0)
    )
    teams["NCAACredit"] = teams["Team"].map(
        lambda team: ncaa_credit.get(clean_text(team), 0.0)
    )
    teams["NPLCredit"] = teams["Team"].map(
        lambda team: npl_credit.get(clean_text(team), 0.0)
    )
    teams["NPLTier"] = pd.to_numeric(teams["NPLTier"], errors="coerce").astype("Int64")
    teams["NPLWinValue"] = teams["NPLTier"].map(tier_win_values).fillna(1.0)
    teams["WinPct"] = np.where(
        teams["Games"].gt(0),
        teams["WeightedWins"] / teams["Games"],
        0.0,
    )

    score_rows = completed_scores.copy()
    score_rows["Points"] = pd.to_numeric(score_rows["Points"], errors="coerce")
    actual_points = score_rows.groupby("Team")["Points"].sum(min_count=1)
    teams["ActualPoints"] = teams["Team"].map(actual_points).fillna(0.0)

    projected_totals: dict[str, float] = {}
    if not rosters.empty and not projections.empty:
        roster_rows = rosters.copy()
        roster_rows = roster_rows.loc[
            ~roster_rows["roster_spot"].astype(str).str.casefold().eq("taxi")
        ].copy()
        roster_rows["player_id"] = roster_rows["player_id"].astype(str)
        projection_rows = projections.copy()
        projection_rows["PlayerID"] = projection_rows["PlayerID"].astype(str)
        projected_rosters = roster_rows.merge(
            projection_rows,
            left_on="player_id",
            right_on="PlayerID",
            how="inner",
        )
        for (team, _week), team_week in projected_rosters.groupby(
            ["team_name", "Week"], dropna=False
        ):
            conference = clean_text(team_week["league_name"].iloc[0])
            projected_totals[clean_text(team)] = projected_totals.get(clean_text(team), 0.0) + best_ball_projection(
                team_week,
                superflex=conference in SUPERFLEX_CONFERENCES,
            )
    teams["ProjectedPoints"] = teams["Team"].map(projected_totals).fillna(0.0)
    teams["SeasonForecast"] = teams["ActualPoints"] + teams["ProjectedPoints"]
    teams["WinRating"] = percentile_rating(teams["WinPct"])
    teams["ScoringRating"] = percentile_rating(teams["SeasonForecast"])
    teams["PearsonRating"] = 0.5 * teams["WinRating"] + 0.5 * teams["ScoringRating"]
    teams = teams.sort_values(
        ["PearsonRating", "WinPct", "SeasonForecast", "Team"],
        ascending=[False, False, False, True],
    ).reset_index(drop=True)
    teams["Rank"] = range(1, len(teams) + 1)
    teams["ConferenceRank"] = teams.groupby("Conference").cumcount() + 1
    return teams[columns]


def rank_map(rankings: pd.DataFrame, poll_type: str, week: int) -> dict[str, int]:
    poll = rankings.loc[
        rankings["Type"].astype(str).eq(poll_type)
        & rankings["Week"].eq(week)
        & rankings["Rank"].notna()
    ]
    return {
        clean_text(row["Team"]): int(row["Rank"])
        for _, row in poll.iterrows()
    }


@run_memo
def ap_top25_for_week(rankings: Optional[pd.DataFrame], week: int) -> dict[str, int]:
    if rankings is None or rankings.empty:
        return {}
    if not {"Type", "Week", "Rank", "Team"}.issubset(rankings.columns):
        return {}

    poll = rankings.loc[rankings["Type"].astype(str).eq("AP Poll")].copy()
    if poll.empty:
        return {}

    poll["Week"] = pd.to_numeric(poll["Week"], errors="coerce")
    poll["Rank"] = pd.to_numeric(poll["Rank"], errors="coerce")
    poll = poll.loc[poll["Week"].eq(week) & poll["Rank"].notna()]
    poll = poll.loc[poll["Rank"].between(1, 25, inclusive="both")]
    return {
        clean_text(row["Team"]): int(row["Rank"])
        for _, row in poll.sort_values("Rank").iterrows()
    }


@run_memo
def latest_ap_top25(rankings: Optional[pd.DataFrame]) -> dict[str, int]:
    if rankings is None or rankings.empty:
        return {}
    if not {"Type", "Week"}.issubset(rankings.columns):
        return {}

    ap_poll = rankings.loc[rankings["Type"].astype(str).eq("AP Poll")].copy()
    if ap_poll.empty:
        return {}

    ap_poll["Week"] = pd.to_numeric(ap_poll["Week"], errors="coerce")
    weeks = ap_poll["Week"].dropna()
    if weeks.empty:
        return {}
    return ap_top25_for_week(rankings, int(weeks.max()))


@run_memo
def schedule_ap_top25(rankings: Optional[pd.DataFrame], game_week: int) -> dict[str, int]:
    previous_week = max(int(game_week) - 1, 0)
    previous_ranks = ap_top25_for_week(rankings, previous_week)
    return previous_ranks or latest_ap_top25(rankings)


def schedule_game_rank_sort(game: pd.Series, rankings: Optional[pd.DataFrame]) -> int:
    week = int(game["Week"]) if not pd.isna(game.get("Week")) else 0
    game_ranks = schedule_ap_top25(rankings, week)
    team_a_rank = rank_for_team(game.get("TeamA"), game_ranks) or 999
    team_b_rank = rank_for_team(game.get("TeamB"), game_ranks) or 999
    return min(team_a_rank, team_b_rank)


def rank_for_team(team: object, ap_ranks: Optional[dict[str, int]]) -> Optional[int]:
    if not ap_ranks:
        return None

    team_name = clean_text(team)
    rank = ap_ranks.get(team_name)
    if rank is None:
        folded = match_key(team_name)
        rank = next(
            (value for ranked_team, value in ap_ranks.items() if match_key(ranked_team) == folded),
            None,
        )
    return rank


def rank_prefix(team: object, ap_ranks: Optional[dict[str, int]]) -> str:
    rank = rank_for_team(team, ap_ranks)
    if rank is None or rank > 25:
        return ""
    return f"No. {rank} "


def trend_html(current_rank: int, previous_rank: Optional[int]) -> str:
    if previous_rank is None:
        return '<span class="trend-badge trend-new">NEW</span>'
    diff = previous_rank - current_rank
    if diff > 0:
        return f'<span class="trend-badge trend-up">▲ {diff}</span>'
    if diff < 0:
        return f'<span class="trend-badge trend-down">▼ {abs(diff)}</span>'
    return '<span class="trend-badge trend-flat">–</span>'


def team_stats_for_week(
    standings: pd.DataFrame,
    team: str,
) -> dict[str, object]:
    row = standings.loc[standings["team"].eq(team)]
    if row.empty:
        return {
            "record": "0-0",
            "conf_record": "0-0",
            "pf": 0.0,
        }
    row = row.iloc[0]
    return {
        "record": record_text(int(row["league_wins"]), int(row["league_losses"]), int(row["league_ties"])),
        "conf_record": record_text(int(row["conf_wins"]), int(row["conf_losses"]), int(row["conf_ties"])),
        "pf": float(row["league_pf"]),
    }


def last_game_html(
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    team: str,
    week: int,
) -> str:
    games = schedule.loc[
        schedule["Week"].eq(week)
        & (schedule["TeamA"].eq(team) | schedule["TeamB"].eq(team))
    ]
    if games.empty:
        return '<span class="last-game">Idle<span>Week off</span></span>'

    game = games.iloc[0]
    team_a = clean_text(game.get("TeamA"))
    team_b = clean_text(game.get("TeamB"))
    opponent = team_b if team_a == team else team_a
    rivalry = rivalry_name(game)
    scores_by_team_week = score_lookup(scores)
    team_score = scores_by_team_week.get((match_key(team), week))
    opponent_score = scores_by_team_week.get((match_key(opponent), week))
    if team_score is None or opponent_score is None:
        return f'<span class="last-game">vs {esc(opponent)}<span>{esc(rivalry) if rivalry else "Pending"}</span></span>'

    result = "Win" if team_score > opponent_score else "Loss" if team_score < opponent_score else "Tie"
    return f"""
<span class="last-game">
  {result} vs {esc(opponent)}
  <span>{team_score:,.2f}-{opponent_score:,.2f}{f' | {esc(rivalry)}' if rivalry else ''}</span>
</span>
"""


def poll_rows_html(
    poll: pd.DataFrame,
    standings: pd.DataFrame,
    previous_ranks: dict[str, int],
    teams: dict[str, dict[str, str]],
    conferences: pd.DataFrame,
    schedule: pd.DataFrame,
    scores: pd.DataFrame,
    week: int,
    include_last_game: bool,
    dynasty_values: Optional[dict[str, float]] = None,
    show_final_metric: bool = True,
) -> str:
    rows = []
    poll = poll.sort_values(["Rank", "Team"])
    for _, item in poll.iterrows():
        rank = int(item["Rank"])
        team = clean_text(item["Team"])
        info = teams.get(team, {})
        conf = clean_text(info.get("conference"))
        conf_logo = conference_logo(conferences, conf)
        team_logo = clean_text(info.get("logo"))
        nickname = clean_text(info.get("nickname"))
        owner = clean_text(info.get("owner"))
        stats = team_stats_for_week(standings, team)
        previous_rank = previous_ranks.get(team)
        last_rank = previous_rank if previous_rank is not None else "-"
        last_game = last_game_html(schedule, scores, team, week) if include_last_game else ""
        final_metric = (
            f"{dynasty_values.get(team, 0):,.0f}"
            if dynasty_values is not None
            else f'{stats["pf"]:,.2f}'
        )

        extra_cells = ""
        if include_last_game:
            extra_cells = f"""
  <td class="poll-metric">{last_rank}</td>
  <td>{trend_html(rank, previous_rank)}</td>
  <td>{last_game}</td>
"""

        rows.append(
            f"""
<tr>
  <td class="poll-rank-cell"><span class="poll-rank">{rank}</span></td>
  <td class="poll-logo-cell">{img_tag(conf_logo, conf, "poll-logo") if conf_logo else ''}</td>
  <td>
    <div class="poll-team">
      {f'<img class="poll-team-logo" src="{esc(team_logo)}" alt="{esc(team)}">' if team_logo else ''}
      <div>
        <div class="poll-team-name">{esc(team)}</div>
        <div class="poll-team-sub">{esc(nickname_owner(nickname, owner))}</div>
      </div>
    </div>
  </td>
  <td class="poll-metric">{stats["record"]}</td>
  <td class="poll-metric">{stats["conf_record"]}</td>
  {f'<td class="poll-metric">{final_metric}</td>' if show_final_metric else ''}
  {extra_cells}
</tr>
"""
        )
    return "".join(rows)


def pearson_poll_rows_html(
    poll: pd.DataFrame,
    teams: dict[str, dict[str, str]],
    conferences: pd.DataFrame,
    ncaa_standings: pd.DataFrame,
    npl_standings: pd.DataFrame,
) -> str:
    rows = []
    for _, item in poll.sort_values(["Rank", "Team"]).iterrows():
        team = clean_text(item["Team"])
        info = teams.get(team, {})
        conference = clean_text(item.get("Conference"), clean_text(info.get("conference")))
        conference_badge = conference_logo(conferences, conference)
        team_logo = clean_text(info.get("logo"))
        total_record = record_text(
            int(item["Wins"]),
            int(item["Losses"]),
            int(item["Ties"]),
        )
        conference_record = team_stats_for_week(ncaa_standings, team)["conf_record"]
        npl_row = npl_standings.loc[npl_standings["team"].eq(team)]
        npl_record = (
            record_text(
                int(npl_row.iloc[0]["wins"]),
                int(npl_row.iloc[0]["losses"]),
                int(npl_row.iloc[0]["ties"]),
            )
            if not npl_row.empty
            else "0-0"
        )
        rows.append(
            f"""
<tr>
  <td class="poll-rank-cell"><span class="poll-rank">{int(item["Rank"])}</span></td>
  <td class="poll-logo-cell">{img_tag(conference_badge, conference, "poll-logo") if conference_badge else ''}</td>
  <td>
    <div class="poll-team">
      {f'<img class="poll-team-logo" src="{esc(team_logo)}" alt="{esc(team)}">' if team_logo else ''}
      <div>
        <div class="poll-team-name">{esc(team)}</div>
        <div class="poll-team-sub">{esc(nickname_owner(info.get("nickname"), info.get("owner")))}</div>
      </div>
    </div>
  </td>
  <td><div class="poll-record-stack">
    <span class="poll-record-pill total"><b>TOTAL</b>{esc(total_record)}</span>
    <span class="poll-record-pill conf"><b>CONF</b>{esc(conference_record)}</span>
    <span class="poll-record-pill npl"><b>NPL</b>{esc(npl_record)}</span>
  </div></td>
  <td class="poll-metric">{float(item["ActualPoints"]):,.2f}</td>
</tr>
"""
        )
    return "".join(rows)


def rankings_detail_table_html(frame: pd.DataFrame) -> str:
    numeric_columns = {
        "Rank", "Conf Rank", "Teams", "Total Value", "Player Value",
        "Draft Pick Value", "Matched Players", "Unmatched Players", "Games",
        "Wins", "Weighted Wins", "Losses", "Ties", "Pearson Rating", "Win Rating",
        "Scoring Rating", "Win %", "Actual Points", "Projected Points",
        "Season Forecast",
    }
    headers = "".join(
        f'<th class="{"numeric" if column in numeric_columns else ""}">{esc(column)}</th>'
        for column in frame.columns
    )
    rows = []
    for _, row in frame.iterrows():
        cells = []
        for column in frame.columns:
            value = row[column]
            if column in {
                "Total Value", "Player Value", "Draft Pick Value",
            } and not pd.isna(value):
                label = f"{float(value):,.0f}"
            elif column in {
                "Pearson Rating", "Win Rating", "Scoring Rating", "Win %", "Weighted Wins",
                "Actual Points", "Projected Points", "Season Forecast",
            } and not pd.isna(value):
                label = f"{float(value):,.2f}"
            elif column in numeric_columns and not pd.isna(value):
                label = f"{int(value):,}"
            else:
                label = clean_text(value, "-")
            cells.append(
                f'<td class="{"numeric" if column in numeric_columns else ""}">{esc(label)}</td>'
            )
        rows.append(f"<tr>{''.join(cells)}</tr>")
    return (
        '<table class="rankings-detail-table">'
        f"<thead><tr>{headers}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )


@loading_spinner("Calculating and loading rankings...")
def render_rankings(
    rankings: pd.DataFrame,
    schedule: pd.DataFrame,
    npl_schedule: pd.DataFrame,
    scores: pd.DataFrame,
    schools: pd.DataFrame,
    conferences: pd.DataFrame,
    rosters: pd.DataFrame,
    season: int,
) -> None:
    scored_week_rows = scores.copy()
    scored_week_rows["Week"] = pd.to_numeric(scored_week_rows.get("Week"), errors="coerce")
    scored_week_rows["Points"] = pd.to_numeric(scored_week_rows.get("Points"), errors="coerce")
    score_weeks = {
        int(week)
        for week in scored_week_rows.loc[
            scored_week_rows["Week"].between(1, 17, inclusive="both")
            & scored_week_rows["Points"].notna()
            & scored_week_rows["Points"].ne(0),
            "Week",
        ].dropna()
    }
    weeks = sorted(set(ranking_weeks(rankings)) | score_weeks)
    if not weeks:
        weeks = [0]

    selected_week = st.selectbox(
        "Week",
        weeks,
        index=latest_completed_week_index(weeks, scores),
        key="rankings_week_v2",
        format_func=lambda week: "Preseason" if week == 0 else week_label(week),
    )
    selected_week = int(selected_week)
    schedule_part, scores_part = through_week(schedule, scores, selected_week)
    standings = build_standings(schedule_part, scores_part, schools)
    npl_schedule_part = npl_schedule.loc[
        pd.to_numeric(npl_schedule["Week"], errors="coerce").le(selected_week)
    ].copy()
    npl_standings = build_npl_standings(npl_schedule_part, scores_part, schools)
    teams = team_lookup(schools)

    ap_poll = rankings.loc[
        rankings["Type"].astype(str).eq("AP Poll")
        & rankings["Week"].eq(selected_week)
        & rankings["Rank"].notna()
    ].copy()
    future_weeks = tuple(range(max(1, selected_week + 1), 18))
    projections = load_weekly_projections(season, future_weeks) if future_weeks else pd.DataFrame()
    pearson_poll = build_pearson_poll(
        season,
        selected_week,
        schedule,
        npl_schedule,
        scores,
        schools,
        rosters,
        projections,
        pearson_poll_signature(schedule, npl_schedule, scores, rosters, projections),
    )
    coaches_poll = pearson_poll.copy()
    previous_ap = rank_map(rankings, "AP Poll", selected_week - 1)

    ap_top = ap_poll.loc[ap_poll["Rank"].le(25)].copy()
    ap_orv = (
        ap_poll.loc[ap_poll["Rank"].eq(26), "Team"]
        .dropna()
        .map(clean_text)
    )
    ap_orv = sorted(set(team for team in ap_orv if team))
    coaches_top = coaches_poll.loc[coaches_poll["Rank"].le(25)].copy()
    coaches_orv = sorted(
        coaches_poll.loc[coaches_poll["Rank"].between(26, 35, inclusive="both"), "Team"]
        .dropna()
        .map(clean_text)
        .unique()
    )
    title_week = "Preseason" if selected_week == 0 else f"Week {selected_week}"

    ap_rows = poll_rows_html(
        ap_top,
        standings,
        previous_ap,
        teams,
        conferences,
        schedule,
        scores,
        selected_week,
        include_last_game=True,
    )
    coaches_rows = pearson_poll_rows_html(
        coaches_top,
        teams,
        conferences,
        standings,
        npl_standings,
    )
    orv_text = ", ".join(ap_orv) if ap_orv else "None"
    coaches_panel = ""
    if not coaches_top.empty:
        coaches_panel = f"""
  <div class="poll-panel">
    <div class="poll-header">
      <div>
        <div class="poll-title">Pearson Poll</div>
        <div class="poll-subtitle">{esc(title_week)} Rankings</div>
      </div>
    </div>
    <div class="poll-table-wrap">
      <table class="poll-table coaches">
        <thead>
          <tr>
            <th>Rk</th>
            <th>Conf</th>
            <th>Team</th>
            <th>Records</th>
            <th>PF</th>
          </tr>
        </thead>
        <tbody>{coaches_rows}</tbody>
      </table>
    </div>
    <div class="orv-box">
      <div class="orv-title">Other Receiving Votes</div>
      <div class="orv-text">{esc(", ".join(coaches_orv) if coaches_orv else "None")}</div>
    </div>
  </div>
"""

    st.html(
        f"""
<div class="rankings-layout {'ap-only' if coaches_top.empty else ''}">
  <div class="poll-panel">
    <div class="poll-header">
      <div>
        <div class="poll-title">AP Poll</div>
        <div class="poll-subtitle">{esc(title_week)} Rankings</div>
      </div>
    </div>
    <div class="poll-table-wrap">
      <table class="poll-table ap">
        <thead>
          <tr>
            <th>Rk</th>
            <th>Conf</th>
            <th>Team</th>
            <th>Record</th>
            <th>Conf</th>
            <th>PF</th>
            <th>Last Week</th>
            <th>Trend</th>
            <th>Last Game</th>
          </tr>
        </thead>
        <tbody>{ap_rows}</tbody>
      </table>
    </div>
    <div class="orv-box">
      <div class="orv-title">Other Receiving Votes</div>
      <div class="orv-text">{esc(orv_text)}</div>
    </div>
  </div>
  {coaches_panel}
</div>
"""
    )
    full_poll = pearson_poll[
        [
            "Rank", "ConferenceRank", "Team", "Conference", "PearsonRating",
        ]
    ].rename(
        columns={
            "ConferenceRank": "Conf Rank",
            "PearsonRating": "Pearson Rating",
        }
    )
    conference_poll = (
        pearson_poll.groupby("Conference", as_index=False)
        .agg(
            Teams=("Team", "count"),
            PearsonRating=("PearsonRating", "mean"),
        )
        .sort_values("PearsonRating", ascending=False)
        .reset_index(drop=True)
    )
    conference_poll["Rank"] = range(1, len(conference_poll) + 1)
    conference_poll = conference_poll[
        [
            "Rank", "Conference", "Teams", "PearsonRating",
        ]
    ].rename(
        columns={
            "PearsonRating": "Pearson Rating",
        }
    )

    with st.expander("Conference Totals", expanded=False):
        st.html(rankings_detail_table_html(conference_poll))
    with st.expander("Full 144-Team Pearson Poll", expanded=False):
        st.html(rankings_detail_table_html(full_poll))

    audit_code = st.text_input(
        "Commissioner ranking audit",
        type="password",
        key="pearson_poll_audit_code",
        placeholder="Enter audit code",
    )
    if audit_code == "McCadeP8":
        audit = pearson_poll.copy().rename(
            columns={
                "ConferenceRank": "Conference Rank",
                "PearsonRating": "Pearson Rating",
                "WinRating": "Win Rating",
                "ScoringRating": "Scoring Rating",
                "WeightedWins": "Weighted Win Credits",
                "WinPct": "Weighted Win Rate",
                "NCAAWins": "NCAA Wins",
                "NCAALosses": "NCAA Losses",
                "NCAATies": "NCAA Ties",
                "NCAAGames": "NCAA Games",
                "NCAACredit": "NCAA Win Credits",
                "NPLTier": "NPL Tier",
                "NPLWinValue": "NPL Win Value",
                "NPLWins": "NPL Wins",
                "NPLLosses": "NPL Losses",
                "NPLTies": "NPL Ties",
                "NPLGames": "NPL Games",
                "NPLCredit": "NPL Win Credits",
                "ActualPoints": "Actual Points",
                "ProjectedPoints": "Remaining Projected Points",
                "SeasonForecast": "Season Points Forecast",
            }
        )
        st.dataframe(
            audit,
            hide_index=True,
            width="stretch",
            height=760,
        )


@loading_spinner("Loading conference draft board...")
def render_draft_board(
    drafts: pd.DataFrame,
    schools: pd.DataFrame,
    conferences: pd.DataFrame,
    season: int,
    conference: Optional[str] = None,
) -> None:
    if drafts.empty:
        under_construction("Draft Board")
        return

    board = drafts.loc[pd.to_numeric(drafts["Year"], errors="coerce").eq(season)].copy()
    if conference is not None:
        board = board.loc[board["Conference"].astype(str).eq(conference)].copy()
    if board.empty:
        label = f"{season} {conference} Draft Board" if conference else f"{season} Draft Board"
        under_construction(label)
        return

    board["Round"] = pd.to_numeric(board["Round"], errors="coerce")
    board["Pick"] = pd.to_numeric(board["Pick"], errors="coerce")
    board["Conference"] = board["Conference"].astype(str)
    board["Type"] = board["Type"].map(clean_text).replace("", "Draft")
    board["_type_order"] = board["Type"].map(
        {"Rookie": 0, "Start-Up": 1, "Startup": 1}
    ).fillna(2)
    board["_conference_order"] = board["Conference"].map(
        {name: index for index, name in enumerate(LEAGUE_ROSTER_ORDER)}
    ).fillna(999)
    board = board.sort_values(
        ["_conference_order", "Conference", "_type_order", "Type", "Round", "Pick", "Team", "Player"],
        na_position="last",
    )

    teams = team_lookup(schools)
    conf_logo = conference_logo(conferences, conference) if conference else LEAGUE_LOGO
    rounds = int(board["Round"].nunique())
    picks = int(len(board))
    drafted = int(board["Player"].map(clean_text).ne("").sum())
    draft_types = board["Type"].drop_duplicates().tolist()
    board_title = f"{conference} Draft Board" if conference else "League Draft Board"
    board_kicker = f"{season} Conference Draft" if conference else f"{season} League Draft"

    st.html(
        f"""
<div class="draft-hero" style="--accent:#c8102e;">
  <div class="draft-hero-main">
    {img_tag(conf_logo, board_title)}
    <div>
      <div class="draft-kicker">{esc(board_kicker)}</div>
      <div class="draft-title">{esc(board_title)}</div>
    </div>
  </div>
  <div class="draft-meta">
    <span class="draft-chip">{rounds} Rounds</span>
    <span class="draft-chip">{picks} Picks</span>
    <span class="draft-chip">{drafted} Drafted</span>
    {''.join(f'<span class="draft-chip">{esc(draft_type)}</span>' for draft_type in draft_types)}
  </div>
</div>
"""
    )

    groups = [(conference, board)] if conference else [
        (conf, conf_board)
        for conf, conf_board in board.groupby("Conference", sort=False)
    ]

    sections = []
    for group_conference, group_board in groups:
        if conference is None:
            group_logo = conference_logo(conferences, clean_text(group_conference))
            sections.append(
                f"""
<div class="draft-round-title">{img_tag(group_logo, group_conference, "conf-logo")}<span>{esc(group_conference)}</span><span></span></div>
"""
            )
        for draft_type, type_board in group_board.groupby("Type", sort=False):
            sections.append(
                f'<div class="draft-type-heading"><span>{esc(draft_type)} Draft</span><span></span></div>'
            )
            for round_number, round_rows in type_board.groupby("Round", dropna=False):
                round_label = "Round -" if pd.isna(round_number) else f"Round {int(round_number)}"
                cards = []
                for _, row in round_rows.iterrows():
                    team = clean_text(row.get("Team"))
                    player = clean_text(row.get("Player"))
                    pick = row.get("Pick")
                    pick_label = "-" if pd.isna(pick) else str(int(pick))
                    info = teams.get(team, {})
                    logo = clean_text(info.get("logo"))
                    color = esc(info.get("color"), "#1a2030")
                    cards.append(
                        f"""
<div class="draft-card" style="--team-color:{color};">
  <div class="draft-card-top">
    <span class="draft-pick">{esc(pick_label)}</span>
    {f'<img class="draft-team-logo" src="{esc(logo)}" alt="{esc(team)}">' if logo else '<span></span>'}
  </div>
  <img class="draft-player-photo" src="{esc(player_picture(player))}" alt="{esc(player, 'Player')}" onerror="{player_picture_fallback()}">
  <div class="draft-player {'draft-empty-player' if not player else ''}">{esc(player, 'TBD')}</div>
</div>
"""
                    )

                sections.append(
                    f"""
<section class="draft-round">
  <div class="draft-round-title"><span>{esc(round_label)}</span><span></span></div>
  <div class="draft-grid">{''.join(cards)}</div>
</section>
"""
                )

    st.html("".join(sections))


@loading_spinner("Loading league draft board...")
def render_league_draft_board(
    drafts: pd.DataFrame,
    schools: pd.DataFrame,
    conferences: pd.DataFrame,
    season: int,
) -> None:
    if drafts.empty:
        under_construction(f"{season} League Draft Board")
        return

    board = drafts.loc[pd.to_numeric(drafts["Year"], errors="coerce").eq(season)].copy()
    if board.empty:
        under_construction(f"{season} League Draft Board")
        return

    board["Round"] = pd.to_numeric(board["Round"], errors="coerce")
    board["Pick"] = pd.to_numeric(board["Pick"], errors="coerce")
    board["Conference"] = board["Conference"].map(clean_text)
    board["Type"] = board["Type"].map(clean_text).replace("", "Draft")
    board["_type_order"] = board["Type"].map(
        {"Rookie": 0, "Start-Up": 1, "Startup": 1}
    ).fillna(2)
    board = board.sort_values(
        ["_type_order", "Type", "Round", "Pick", "Team", "Player"],
        na_position="last",
    )

    teams = team_lookup(schools)

    st.html(
        f"""
<div class="draft-hero" style="--accent:#c8102e;">
  <div class="draft-hero-main">
    <img src="{LEAGUE_LOGO}" alt="{esc(LEAGUE_NAME)}">
    <div>
      <div class="draft-kicker">{season} League Draft</div>
      <div class="draft-title">League Draft Board</div>
    </div>
  </div>
</div>
"""
    )

    phase_groups = []
    for draft_type, draft_type_board in board.groupby("Type", sort=False):
        phase_color = "#7dd3fc" if match_key(draft_type) in {"start-up", "startup"} else "#f2cf68"
        phase_active_conferences = set(draft_type_board["Conference"])
        phase_conference_order = [
            conference
            for conference in LEAGUE_ROSTER_ORDER
            if conference in phase_active_conferences
        ]
        phase_conference_order.extend(
            sorted(phase_active_conferences.difference(phase_conference_order))
        )
        phase_groups.append(
            {
                "type": draft_type,
                "color": phase_color,
                "conferences": phase_conference_order,
                "board": draft_type_board,
            }
        )

    conference_count = max(
        sum(len(group["conferences"]) for group in phase_groups),
        1,
    )
    board_size_class = (
        "roomy"
        if conference_count <= 3
        else "medium"
        if conference_count <= 6
        else "compact"
    )
    phase_headers = []
    columns = []
    for phase_index, group in enumerate(phase_groups):
        phase_class = "phase-start" if phase_index > 0 else ""
        phase_headers.append(
            f"""
<div class="league-draft-phase-title {phase_class}" style="--phase-color:{group['color']}; grid-column: span {len(group['conferences'])};">
  <span>{esc(group['type'])} Draft</span><span></span>
</div>
"""
        )
        for conference_index, conference in enumerate(group["conferences"]):
            conference_board = group["board"].loc[group["board"]["Conference"].eq(conference)]
            logo = conference_logo(conferences, conference)
            pick_rows = []
            for _, row in conference_board.iterrows():
                team = clean_text(row.get("Team"))
                player = clean_text(row.get("Player"), "TBD")
                info = teams.get(team, {})
                team_logo = clean_text(info.get("logo"))
                color = esc(info.get("color"), "#1a2030")
                round_number = row.get("Round")
                pick_number = row.get("Pick")
                round_label = "-" if pd.isna(round_number) else str(int(round_number))
                pick_label = "-" if pd.isna(pick_number) else str(int(pick_number))
                draft_slot = f"{round_label}.{pick_label}"
                pick_rows.append(
                    f"""
<div class="league-draft-pick" style="--team-color:{color};">
  <div class="league-draft-pick-top">
    <span class="league-draft-pick-number">{esc(draft_slot)}</span>
    {f'<img src="{esc(team_logo)}" alt="{esc(team)}" title="{esc(team)}">' if team_logo else '<span></span>'}
    <img class="league-draft-player-photo" src="{esc(player_picture(player))}" alt="{esc(player)}" onerror="{player_picture_fallback()}">
  </div>
  <div class="league-draft-player">{esc(player)}</div>
</div>
"""
                )

            column_class = "phase-start" if phase_index > 0 and conference_index == 0 else ""
            columns.append(
                f"""
<section class="league-draft-column {column_class}">
  <div class="league-draft-header">
    {img_tag(logo, conference)}
    <span>{esc(conference)}</span>
  </div>
  {''.join(pick_rows)}
</section>
"""
            )

    st.html(
        f"""
<div class="league-draft-wrap">
  <div class="league-draft-phase-headings" style="--conference-count:{conference_count};">{''.join(phase_headers)}</div>
  <div class="league-draft-board {board_size_class}" style="--conference-count:{conference_count};">{''.join(columns)}</div>
</div>
"""
    )


@loading_spinner("Loading conference rosters...")
def render_roster_matrix(rosters: pd.DataFrame) -> None:
    teams = (
        rosters[
            ["team_name", "team_logo", "team_wordmark", "team_color"]
        ]
        .drop_duplicates("team_name")
        .sort_values("team_name")
        .to_dict("records")
    )

    for position in POSITIONS:
        pos_rosters = rosters.loc[rosters["position"].eq(position)].copy()
        if pos_rosters.empty:
            continue
        per_team = len(pos_rosters) / len(teams) if teams else 0

        team_players: dict[str, list[str]] = {}
        max_players = 0
        for team in teams:
            team_name = clean_text(team.get("team_name"))
            players = (
                pos_rosters.loc[pos_rosters["team_name"].eq(team_name), "player_name"]
                .fillna(pos_rosters.loc[pos_rosters["team_name"].eq(team_name), "player_id"])
                .dropna()
                .astype(str)
                .sort_values()
                .tolist()
            )
            team_players[team_name] = players
            max_players = max(max_players, len(players))

        headers = []
        for team in teams:
            team_name = clean_text(team.get("team_name"))
            logo = clean_text(team.get("team_logo"))
            color = esc(team.get("team_color"), "#1a2030")
            logo_html = f'<img src="{esc(logo)}" alt="{esc(team_name)}">' if logo else ""
            headers.append(
                f"""
<th class="team-head" style="--team-color:{color};">
  {logo_html}
</th>
"""
            )

        body_rows = []
        for idx in range(max_players):
            cells = []
            for team in teams:
                team_name = clean_text(team.get("team_name"))
                player = team_players.get(team_name, [])
                player_name = player[idx] if idx < len(player) else ""
                if player_name:
                    cells.append(
                        f"""
<td>
  <div class="roster-player-cell">
    <img src="{esc(player_picture(player_name))}" alt="{esc(player_name)}" onerror="{player_picture_fallback()}">
    <span>{esc(player_name)}</span>
  </div>
</td>
"""
                    )
                else:
                    cells.append("<td></td>")
            body_rows.append(f"<tr>{''.join(cells)}</tr>")

        st.html(
            f"""
<div class="roster-section">
  <div class="position-label"><span>{POSITION_LABELS.get(position, position)} · {per_team:.1f} Per Team</span><div></div></div>
  <div class="roster-scroll">
    <table class="roster-table">
      <thead><tr>{''.join(headers)}</tr></thead>
      <tbody>{''.join(body_rows)}</tbody>
    </table>
  </div>
</div>
"""
        )


def render_conference_draft_pick_matrix(
    rosters: pd.DataFrame,
    draft_picks: pd.DataFrame,
) -> None:
    if rosters.empty or draft_picks.empty:
        return

    league_name = first_value(rosters, "league_name")
    league_picks = draft_picks.loc[draft_picks["league_name"].eq(league_name)].copy()
    if league_picks.empty:
        return

    teams = (
        rosters[
            ["roster_id", "team_name", "team_logo", "team_color"]
        ]
        .drop_duplicates("roster_id")
        .copy()
    )
    teams["roster_id"] = pd.to_numeric(teams["roster_id"], errors="coerce")
    teams = teams.dropna(subset=["roster_id"]).sort_values("team_name")
    teams["roster_id"] = teams["roster_id"].astype(int)
    team_map = teams.set_index("roster_id").to_dict("index")

    team_picks: dict[int, list[dict[str, object]]] = {}
    max_picks = 0
    for _, team in teams.iterrows():
        roster_id = int(team["roster_id"])
        owned = league_picks.loc[
            league_picks["owner_roster_id"].eq(roster_id)
        ].sort_values(["season", "round", "original_roster_id"])
        team_picks[roster_id] = owned.to_dict("records")
        max_picks = max(max_picks, len(owned))

    headers = []
    for _, team in teams.iterrows():
        team_name = clean_text(team.get("team_name"))
        logo = clean_text(team.get("team_logo"))
        color = esc(team.get("team_color"), "#1a2030")
        headers.append(
            f"""
<th class="team-head" style="--team-color:{color};">
  {f'<img src="{esc(logo)}" alt="{esc(team_name)}">' if logo else ''}
</th>
"""
        )

    body_rows = []
    round_labels = {
        1: "1st Round",
        2: "2nd Round",
        3: "3rd Round",
    }
    for index in range(max_picks):
        cells = []
        for _, team in teams.iterrows():
            picks = team_picks.get(int(team["roster_id"]), [])
            if index >= len(picks):
                cells.append("<td></td>")
                continue
            pick = picks[index]
            original = team_map.get(int(pick["original_roster_id"]), {})
            origin_name = clean_text(
                original.get("team_name"),
                f"Roster {int(pick['original_roster_id'])}",
            )
            origin_logo = clean_text(original.get("team_logo"))
            round_number = int(pick["round"])
            round_label = round_labels.get(round_number, f"{round_number}th Round")
            cells.append(
                f"""
<td>
  <div class="roster-player-cell">
    {f'<img src="{esc(origin_logo)}" alt="{esc(origin_name)}">' if origin_logo else ''}
    <span>{int(pick["season"])} {esc(round_label)}</span>
  </div>
</td>
"""
            )
        body_rows.append(f"<tr>{''.join(cells)}</tr>")

    st.html(
        f"""
<div class="roster-section">
  <div class="position-label"><span>Draft Picks</span><div></div></div>
  <div class="roster-scroll">
    <table class="roster-table">
      <thead><tr>{''.join(headers)}</tr></thead>
      <tbody>{''.join(body_rows)}</tbody>
    </table>
  </div>
</div>
"""
    )


@loading_spinner("Loading league rosters...")
def render_league_roster_matrix(
    rosters: pd.DataFrame,
    conferences: pd.DataFrame,
    preview_missing_conferences: bool = False,
) -> None:
    player_values, _ = load_dynasty_asset_values()
    player_values = player_values.copy()
    player_values["_player_key"] = player_values["player"].map(dynasty_player_key)
    player_values = player_values.drop_duplicates("_player_key", keep="first")
    value_lookup = player_values.set_index("_player_key")

    def player_value(player_name: str, column: str) -> str:
        key = dynasty_player_key(player_name)
        if not key or key not in value_lookup.index:
            return "-"
        value = pd.to_numeric(value_lookup.at[key, column], errors="coerce")
        if pd.isna(value):
            return "-"
        return f"{float(value):,.0f}"

    active_conferences = set(rosters["league_name"])
    if preview_missing_conferences:
        conference_order = [
            conference if conference in active_conferences else f"SEC Preview {index + 1}"
            for index, conference in enumerate(LEAGUE_ROSTER_ORDER)
        ]
    else:
        conference_order = [
            conference for conference in LEAGUE_ROSTER_ORDER if conference in active_conferences
        ]
    conference_sources = {
        display_conference: display_conference if display_conference in active_conferences else "SEC"
        for display_conference in conference_order
    }
    conference_logos = {
        display_conference: conference_logo(conferences, source_conference)
        for display_conference, source_conference in conference_sources.items()
    }

    for position in POSITIONS:
        pos_rosters = rosters.loc[rosters["position"].eq(position)].copy()
        if pos_rosters.empty:
            continue
        unique_players = pos_rosters["player_id"].nunique()
        team_count = rosters["team_name"].nunique()
        per_team = len(pos_rosters) / team_count if team_count else 0

        rows = []
        player_records: dict[object, list[dict]] = {}
        for record in pos_rosters[
            ["player_id", "player_name", "league_name", "team_logo", "team_name"]
        ].to_dict("records"):
            if pd.isna(record["player_id"]):
                continue
            player_records.setdefault(record["player_id"], []).append(record)
        for player_id in sorted(player_records):
            records = player_records[player_id]
            player_name = first_text((r["player_name"] for r in records), str(player_id))
            leagues = [r["league_name"] for r in records]
            row = {
                "player_id": player_id,
                "player_name": player_name,
                "taken_count": len({league for league in leagues if not pd.isna(league)}),
                "FLX": player_value(player_name, "value_1qb"),
                "SFLX": player_value(player_name, "value_2qb"),
            }
            for display_conference, source_conference in conference_sources.items():
                match = [r for r in records if r["league_name"] == source_conference]
                row[display_conference] = first_text((r["team_logo"] for r in match), "")
                row[f"{display_conference}_team"] = first_text((r["team_name"] for r in match), "")
            rows.append(row)

        matrix = pd.DataFrame(rows)
        matrix["_sflx_sort"] = pd.to_numeric(
            matrix["SFLX"].astype(str).str.replace(",", "", regex=False),
            errors="coerce",
        ).fillna(-1)
        matrix = matrix.sort_values(
            ["taken_count", "_sflx_sort", "player_name"],
            ascending=[False, False, True],
        )

        headers = ['<th class="player-col">Player</th>']
        for conference in conference_order:
            logo = conference_logos.get(conference, "")
            header_content = (
                img_tag(logo, conference, title=conference)
                if logo
                else f'<span class="conf-head-label">{esc(conference)}</span>'
            )
            headers.append(
                f"""
<th class="conf-head">
  {header_content}
</th>
"""
            )
        headers.extend(
            [
                '<th class="value-col">FLX</th>',
                '<th class="value-col">SFLX</th>',
                '<th class="taken-col">Count</th>',
            ]
        )

        body_rows = []
        for _, row in matrix.iterrows():
            cells = [
                f"""
<td class="player-col">
  <div class="league-player">
    <img src="{esc(player_picture(row["player_name"]))}" alt="{esc(row["player_name"])}" onerror="{player_picture_fallback()}">
    <span>{esc(row["player_name"])}</span>
  </div>
</td>
"""
            ]
            for conference in conference_order:
                logo = clean_text(row.get(conference))
                team = clean_text(row.get(f"{conference}_team"))
                if logo:
                    cells.append(
                        f'<td class="team-logo-cell"><img src="{esc(logo)}" alt="{esc(team)}" title="{esc(team)}"></td>'
                    )
                else:
                    cells.append('<td class="team-logo-cell"></td>')
            taken_count = int(row["taken_count"])
            cells.append(f'<td class="value-col">{esc(row["FLX"])}</td>')
            cells.append(f'<td class="value-col">{esc(row["SFLX"])}</td>')
            cells.append(
                f'<td class="taken-col"><span class="taken-pill" style="background:{taken_color(taken_count, len(conference_order))};">{taken_count}</span></td>'
            )
            body_rows.append(f"<tr>{''.join(cells)}</tr>")

        st.html(
            f"""
<div class="roster-section">
  <div class="position-label"><span>{POSITION_LABELS.get(position, position)} · {unique_players} Unique · {per_team:.1f} Per Team</span><div></div></div>
  <div class="roster-scroll">
    <table class="roster-table league-matrix">
      <thead><tr>{''.join(headers)}</tr></thead>
      <tbody>{''.join(body_rows)}</tbody>
    </table>
  </div>
</div>
"""
        )


def unique_player_download(rosters: pd.DataFrame) -> pd.DataFrame:
    player_rows = rosters.loc[rosters["position"].isin(POSITIONS)].copy()
    if player_rows.empty:
        return pd.DataFrame(
            columns=[
                "PlayerID",
                "Player",
                "Position",
                "NFLTeam",
                "InjuryStatus",
                "TakenCount",
                "Leagues",
                "Teams",
                "HeadshotURL",
            ]
        )

    rows = []
    for player_id, group in player_rows.groupby("player_id", dropna=False):
        leagues = sorted(group["league_name"].dropna().astype(str).unique())
        teams = sorted(group["team_name"].dropna().astype(str).unique())
        rows.append(
            {
                "PlayerID": player_id,
                "Player": first_value(group, "player_name", str(player_id)),
                "Position": first_value(group, "position"),
                "NFLTeam": first_value(group, "nfl_team"),
                "InjuryStatus": first_value(group, "injury_status"),
                "TakenCount": len(leagues),
                "Leagues": ", ".join(leagues),
                "Teams": ", ".join(teams),
                "HeadshotURL": "",
            }
        )

    return pd.DataFrame(rows).sort_values(["Position", "Player"]).reset_index(drop=True)


def current_roster_season() -> int:
    today = datetime.now()
    return today.year if today.month >= 3 else today.year - 1


@st.cache_data(show_spinner="Building historical roster snapshot...", max_entries=8)
def historical_roster_snapshot(
    starters: pd.DataFrame,
    schools: pd.DataFrame,
    season: int,
) -> pd.DataFrame:
    empty_columns = [
        "team_name",
        "league_name",
        "player_name",
        "player_id",
        "position",
        "roster_spot",
        "nfl_team",
        "injury_status",
        "team_logo",
        "team_wordmark",
        "team_color",
        "team_color2",
        "roster_id",
        "Owner",
    ]
    if starters.empty:
        return pd.DataFrame(columns=empty_columns)

    snapshot = starters.loc[
        pd.to_numeric(starters["Year"], errors="coerce").eq(season)
        & pd.to_numeric(starters["Week"], errors="coerce").eq(18)
    ].copy()
    if snapshot.empty:
        return pd.DataFrame(columns=empty_columns)

    snapshot["Conference"] = snapshot["Conference"].replace({"6IX": "G6", "The 12": "F12"})
    snapshot = snapshot.drop_duplicates(["Team", "Player"], keep="last")
    school_branding = schools.copy()
    school_branding["Conference"] = school_branding["Conference"].replace({"6IX": "G6", "The 12": "F12"})
    school_branding = school_branding.rename(
        columns={
            "School": "Team",
            "Logo": "team_logo",
            "Wordmark": "team_wordmark",
            "Color": "team_color",
            "Color2": "team_color2",
            "TeamID": "roster_id",
        }
    )
    branding_columns = [
        column
        for column in ["Team", "team_logo", "team_wordmark", "team_color", "team_color2", "roster_id", "Owner"]
        if column in school_branding.columns
    ]
    snapshot = snapshot.merge(
        school_branding[branding_columns].drop_duplicates("Team"),
        on="Team",
        how="left",
    )
    snapshot["team_name"] = snapshot["Team"]
    snapshot["league_name"] = snapshot["Conference"]
    snapshot["player_name"] = snapshot["Player"]
    snapshot["player_id"] = snapshot.get("PlayerID", snapshot["Player"]).fillna(snapshot["Player"])
    snapshot["position"] = snapshot["Position"]
    snapshot["roster_spot"] = snapshot.get(
        "RosterSpot",
        pd.Series("Starter", index=snapshot.index),
    ).fillna("Bench")
    snapshot["nfl_team"] = ""
    snapshot["injury_status"] = ""
    snapshot["team_logo"] = snapshot.get("team_logo", pd.Series(index=snapshot.index, dtype=object)).fillna("")
    snapshot["team_wordmark"] = snapshot.get("team_wordmark", pd.Series(index=snapshot.index, dtype=object)).fillna("")
    snapshot["team_color"] = snapshot.get("team_color", pd.Series(index=snapshot.index, dtype=object)).fillna("#1a2030")
    snapshot["team_color2"] = snapshot.get("team_color2", pd.Series(index=snapshot.index, dtype=object)).fillna("#c8102e")
    snapshot["Owner"] = snapshot.get("Owner", pd.Series(index=snapshot.index, dtype=object)).fillna("")
    return snapshot.reset_index(drop=True)


def render_roster_snapshot_banner(season: int, is_current: bool) -> None:
    title = f"{season} Current Roster" if is_current else f"{season} Final Roster Snapshot"
    pill = "Current · Mar-Feb" if is_current else "Week 18"
    accent = "#166534" if is_current else "#4a5a78"
    st.html(
        f"""
<div class="roster-snapshot-banner" style="--accent:{accent};">
  <div class="roster-snapshot-title">{esc(title)}</div>
  <div class="roster-snapshot-pill">{esc(pill)}</div>
</div>
"""
    )


def render_team_hero(rosters: pd.DataFrame, team_name: str, record: str = "") -> None:
    team = rosters.loc[rosters["team_name"].eq(team_name)].copy()
    if team.empty:
        st.warning("No roster rows found for this team.")
        return

    color = first_value(team, "team_color", "#1a2030")
    color2 = first_value(team, "team_color2", "#c8102e")
    logo = first_value(team, "team_logo", LEAGUE_LOGO)
    wordmark = first_value(team, "team_wordmark", "")
    conference = first_value(team, "league_name", "")
    owner = first_value(team, "Owner", "")
    hero_image = wordmark or logo

    st.html(
        f"""
<div class="team-hero" style="--team-color:{esc(color)};--team-color2:{esc(color2)};">
  <div>
    <div class="team-hero-sub">{esc(conference)} Roster</div>
    <div class="team-hero-title">{esc(team_name)}</div>
    {f'<div class="team-hero-record">{esc(record)}</div>' if record else ''}
    {f'<div class="team-hero-owner">Owner · {esc(owner)}</div>' if owner else ''}
  </div>
  <img class="team-hero-wordmark" src="{esc(hero_image)}" alt="{esc(team_name)}">
  <img class="team-hero-logo" src="{esc(logo)}" alt="{esc(team_name)}">
</div>
"""
    )


@loading_spinner("Loading team roster...")
def render_team_roster(
    rosters: pd.DataFrame,
    team_name: str,
    draft_picks: Optional[pd.DataFrame] = None,
) -> None:
    team = rosters.loc[rosters["team_name"].eq(team_name)].copy()
    if team.empty:
        st.warning("No roster rows found for this team.")
        return

    color = first_value(team, "team_color", "#1a2030")
    team["status_sort"] = team["roster_spot"].map(ROSTER_STATUS_ORDER).fillna(9)
    team["position_sort"] = team["position"].map({position: index for index, position in enumerate(POSITIONS)}).fillna(9)
    status_groups = [
        ("Starter", "Starters"),
        ("Bench", "Bench"),
        ("Taxi", "Taxi Squad"),
        ("Reserve", "Injured Reserve"),
    ]
    cards = []

    for roster_spot, label in status_groups:
        group = (
            team.loc[team["roster_spot"].eq(roster_spot)]
            .dropna(subset=["player_name"])
            .sort_values(["position_sort", "player_name"])
        )
        if group.empty:
            continue
        rows = []
        for _, player in group.iterrows():
            injury = clean_text(player.get("injury_status"))
            position = clean_text(player.get("position"))
            display_position = position if roster_spot == "Starter" else {
                "Bench": "Bench",
                "Reserve": "IR",
                "Taxi": "Taxi",
            }.get(roster_spot, position)
            position_color = {
                "QB": "#ef4444",
                "RB": "#f97316",
                "WR": "#eab308",
                "TE": "#22c55e",
                "Bench": "#e5e7eb",
                "IR": "#fee2e2",
                "Taxi": "#dbeafe",
            }.get(display_position, "#e5e7eb")
            rows.append(
                f"""
<div class="team-roster-player">
  <img src="{esc(player_picture(player.get("player_name")))}" alt="{esc(player.get("player_name"))}" onerror="{player_picture_fallback()}">
  <div>
    <div class="team-roster-player-name">{esc(player.get("player_name"))}</div>
    <div class="team-roster-player-meta">
      <span class="position-chip" style="background:{position_color};">{esc(display_position)}</span>
      {f'<span class="nfl-chip">{esc(player.get("nfl_team"))}</span>' if clean_text(player.get("nfl_team")) else ''}
      {f'<span class="injury-chip">{esc(injury[:1].upper())}</span>' if injury else ''}
    </div>
  </div>
  <span class="nfl-chip">{len(rows) + 1}</span>
</div>
"""
            )

        cards.append(
            f"""
<section class="team-roster-status" style="--team-color:{esc(color)};">
  <div class="team-roster-status-title">
    <span>{esc(label)}</span>
    <span>{len(group)}</span>
  </div>
  {''.join(rows) if rows else '<div class="team-roster-empty">No players</div>'}
</section>
"""
        )

    if draft_picks is not None and not draft_picks.empty:
        league_name = first_value(team, "league_name")
        roster_ids = pd.to_numeric(team["roster_id"], errors="coerce").dropna()
        if not roster_ids.empty:
            roster_id = int(roster_ids.iloc[0])
            owned_picks = draft_picks.loc[
                draft_picks["league_name"].eq(league_name)
                & draft_picks["owner_roster_id"].eq(roster_id)
            ].sort_values(["season", "round", "original_roster_id"])

            league_rosters = rosters.loc[rosters["league_name"].eq(league_name)].copy()
            league_rosters["roster_id"] = pd.to_numeric(league_rosters["roster_id"], errors="coerce")
            league_rosters = league_rosters.dropna(subset=["roster_id"])
            league_rosters["roster_id"] = league_rosters["roster_id"].astype(int)
            team_map = (
                league_rosters.drop_duplicates("roster_id")
                .set_index("roster_id")
                .to_dict("index")
            )

            pick_rows = []
            for _, pick in owned_picks.iterrows():
                original = team_map.get(int(pick["original_roster_id"]), {})
                origin_name = clean_text(
                    original.get("team_name"),
                    f"Roster {int(pick['original_roster_id'])}",
                )
                origin_logo = clean_text(original.get("team_logo"))
                pick_rows.append(
                    f"""
<div class="team-roster-player">
  {f'<img class="draft-pick-roster-logo" src="{esc(origin_logo)}" alt="{esc(origin_name)}">' if origin_logo else '<span></span>'}
  <div>
    <div class="team-roster-player-name">{int(pick["season"])} Round {int(pick["round"])}</div>
    <div class="team-roster-player-meta">
      <span class="nfl-chip">{esc(origin_name)} Pick</span>
    </div>
  </div>
  <span class="nfl-chip">R{int(pick["round"])}</span>
</div>
"""
                )

            cards.append(
                f"""
<section class="team-roster-status" style="--team-color:{esc(color)};">
  <div class="team-roster-status-title">
    <span>Draft Picks</span>
    <span>{len(owned_picks)}</span>
  </div>
  {''.join(pick_rows) if pick_rows else '<div class="team-roster-empty">No future picks</div>'}
</section>
"""
            )

    card_count = max(len(cards), 1)
    st.html(
        f'<div class="team-roster-board" style="--roster-card-count:{card_count};">'
        f'{"".join(cards)}</div>'
    )


def render_team_draft_capital(
    draft_picks: pd.DataFrame,
    rosters: pd.DataFrame,
    team_name: str,
) -> None:
    if draft_picks.empty or rosters.empty:
        return

    team = rosters.loc[rosters["team_name"].eq(team_name)].copy()
    if team.empty:
        return

    league_name = first_value(team, "league_name")
    roster_id = pd.to_numeric(team["roster_id"], errors="coerce").dropna()
    if roster_id.empty:
        return
    roster_id = int(roster_id.iloc[0])

    picks = draft_picks.loc[
        draft_picks["league_name"].eq(league_name)
        & draft_picks["owner_roster_id"].eq(roster_id)
    ].sort_values(["season", "round", "original_roster_id"])
    if picks.empty:
        return

    league_rosters = rosters.loc[rosters["league_name"].eq(league_name)].copy()
    league_rosters["roster_id"] = pd.to_numeric(league_rosters["roster_id"], errors="coerce")
    league_rosters = league_rosters.dropna(subset=["roster_id"])
    league_rosters["roster_id"] = league_rosters["roster_id"].astype(int)
    team_map = (
        league_rosters.drop_duplicates("roster_id")
        .set_index("roster_id")
        .to_dict("index")
    )
    cards = []
    for _, pick in picks.iterrows():
        original = team_map.get(int(pick["original_roster_id"]), {})
        origin_name = clean_text(original.get("team_name"), f"Roster {int(pick['original_roster_id'])}")
        origin_logo = clean_text(original.get("team_logo"))
        origin_color = clean_text(original.get("team_color"), "#1a2030")
        cards.append(
            f"""
<div class="draft-pick-card" style="--team-color:{esc(origin_color)};">
  <div class="draft-pick-top">
    <div class="draft-pick-year">{int(pick["season"])}</div>
    <div class="draft-pick-round">Round {int(pick["round"])}</div>
  </div>
  <div class="draft-pick-origin">
    {f'<img src="{esc(origin_logo)}" alt="{esc(origin_name)}">' if origin_logo else ''}
    <div class="draft-pick-origin-name">{esc(origin_name)} Pick</div>
  </div>
</div>
"""
        )

    st.html(
        f"""
<section class="draft-capital">
  <div class="position-label"><span>Future Draft Capital · {len(picks)} Picks</span><div></div></div>
  <div class="draft-capital-grid">{''.join(cards)}</div>
</section>
"""
    )


st.set_page_config(
    page_title=LEAGUE_NAME,
    page_icon=LEAGUE_LOGO,
    layout="wide",
    initial_sidebar_state="collapsed",
)

inject_css()
selected_season = masthead()

with st.spinner("Loading league datasets...", show_time=True):
    starters_modified_ns = Path(__file__).with_name("weekly_starters.csv").stat().st_mtime_ns
    branding_data = load_branding_data(DATA_CACHE_VERSION, starters_modified_ns)
if len(branding_data) == 9:
    schools, conferences, schedule, scores, rankings, drafts, starters, bowls, player_pictures = branding_data
    npl_schedule = pd.DataFrame(columns=["Year", "Week", "Tier", "Division", "TeamA", "TeamB", "TeamASeed", "TeamBSeed", "Notes", "Rivalry"])
elif len(branding_data) == 10:
    schools, conferences, schedule, scores, rankings, drafts, starters, bowls, player_pictures, npl_schedule = branding_data
elif len(branding_data) == 8:
    schools, conferences, schedule, scores, rankings, drafts, starters, bowls = branding_data
    player_pictures = pd.DataFrame(columns=["Player", "Picture"])
    npl_schedule = pd.DataFrame(columns=["Year", "Week", "Tier", "Division", "TeamA", "TeamB", "TeamASeed", "TeamBSeed", "Notes", "Rivalry"])
elif len(branding_data) == 7:
    schools, conferences, schedule, scores, rankings, drafts, starters = branding_data
    bowls = pd.DataFrame(columns=["Bowl", "Logo"])
    player_pictures = pd.DataFrame(columns=["Player", "Picture"])
    npl_schedule = pd.DataFrame(columns=["Year", "Week", "Tier", "Division", "TeamA", "TeamB", "TeamASeed", "TeamBSeed", "Notes", "Rivalry"])
else:
    raise ValueError(
        f"Expected 7, 8, 9, or 10 branding datasets, received {len(branding_data)}. "
        "Confirm the published app.py and data.py are from the same version."
    )
with st.spinner("Loading published scores...", show_time=True):
    starters, PUBLISHED_SCORES_SOURCE = load_published_starters(
        int(datetime.now().timestamp() // PUBLISHED_SCORES_REFRESH_SECONDS)
    )
static_starters_all = starters.copy()
current_season_rows = pd.to_numeric(static_starters_all["Year"], errors="coerce").eq(current_roster_season())
scored_current_rows = current_season_rows & pd.to_numeric(
    static_starters_all["TeamPoints"], errors="coerce"
).gt(0)
latest_published_week = pd.to_numeric(
    static_starters_all.loc[scored_current_rows, "Week"], errors="coerce"
).max()
if pd.notna(latest_published_week):
    static_starters_all = static_starters_all.loc[
        ~current_season_rows
        | pd.to_numeric(static_starters_all["Week"], errors="coerce").le(latest_published_week)
    ].copy()
live_starters_all = apply_live_week_cache(
    static_starters_all,
    published_season=current_roster_season(),
    published_through_week=latest_published_week,
)
PLAYER_PICTURE_LOOKUP = {
    player_picture_key(row["Player"]): clean_text(row["Picture"])
    for _, row in player_pictures.iterrows()
    if player_picture_key(row.get("Player")) and clean_text(row.get("Picture"))
}
with st.spinner(f"Preparing the {selected_season} season...", show_time=True):
    published_scores_all = scores.copy()
    full_schedule = schedule.copy()
    full_npl_schedule = npl_schedule.copy()
    full_history_schedule = combine_schedule_frames(full_schedule, full_npl_schedule)
    full_rankings = rankings.copy()
    full_starters = static_starters_all.copy()
    full_drafts = drafts.copy()
    full_scores = aggregate_scores_from_starters(static_starters_all, published_scores_all)
    schools = apply_season_owners(schools, selected_season)
    schedule = filter_by_season(schedule, selected_season)
    npl_schedule = filter_by_season(npl_schedule, selected_season)
    team_context_schedule = combine_schedule_frames(schedule, npl_schedule)
    published_scores = filter_by_season(published_scores_all, selected_season)
    rankings = filter_by_season(rankings, selected_season)
    drafts = filter_by_season(drafts, selected_season)
    static_starters = filter_by_season(static_starters_all, selected_season)
    live_starters = filter_by_season(live_starters_all, selected_season)
    static_scores = aggregate_scores_from_starters(static_starters, published_scores)
    live_scores = aggregate_scores_from_starters(live_starters, static_scores)
    starters = live_starters
    scores = live_scores
    all_rosters = load_all_rosters(schools)
    future_draft_picks = load_future_draft_picks()
    is_current_roster_season = selected_season == current_roster_season()
    roster_snapshot = (
        all_rosters
        if is_current_roster_season
        else historical_roster_snapshot(starters, schools, selected_season)
    )
    history_ledger = build_history_ledger(full_history_schedule, full_scores, schools, full_rankings)

render_data_controls()
render_live_week_refresh(selected_season, schools)

MAIN_SECTIONS = ["🏆 NCAA", "🏆 NPL", "🏟️ Conference", "🎓 Team", "📊 Scores", "⭐ Rankings", "🏈 Players", "📘 Rules"]


def _keep_main_section() -> None:
    # Clicking the active section deselects a segmented control; keep the last one.
    if st.session_state.get("main_section") is None:
        st.session_state["main_section"] = st.session_state.get("_main_section_last", MAIN_SECTIONS[0])
    st.session_state["_main_section_last"] = st.session_state["main_section"]


# Only the selected section is rendered. st.tabs would build all eight sections
# on every interaction, which made each click take tens of seconds.
with st.container(key="main-nav"):
    main_section = st.segmented_control(
        "Section",
        MAIN_SECTIONS,
        default=MAIN_SECTIONS[0],
        key="main_section",
        on_change=_keep_main_section,
        label_visibility="collapsed",
        width="stretch",
    ) or MAIN_SECTIONS[0]

if main_section == MAIN_SECTIONS[0]:
    (
        league_schedule_tab,
        league_standings_tab,
        league_rosters_tab,
        league_drafts_tab,
        league_history_tab,
    ) = st.tabs(
        [
            "📅 Schedule",
            "📊 Standings",
            "👥 Rosters",
            "🧾 Drafts",
        ] + ["🕰️ History"]
    )
    with league_schedule_tab:
        weeks = schedule_weeks(schedule)
        if weeks:
            selected_week = st.selectbox(
                "Week",
                weeks,
                index=next_unplayed_schedule_week_index(weeks, schedule, live_scores),
                key="league_schedule_week_v3",
                format_func=week_label,
            )
            week_games = schedule.loc[schedule["Week"].eq(selected_week)].copy()
            render_schedule_cards(
                week_games,
                live_scores,
                schools,
                rankings=rankings,
                rosters=all_rosters,
                starters=live_starters,
                bowls=bowls,
                schedule_context=schedule,
                empty_label=f"No Week {selected_week} games",
                key_prefix="league_schedule",
            )
        else:
            render_schedule_cards(
                schedule,
                live_scores,
                schools,
                rankings=rankings,
                rosters=all_rosters,
                starters=live_starters,
                bowls=bowls,
                schedule_context=schedule,
                empty_label="No schedule loaded",
                key_prefix="league_schedule_empty",
            )
    with league_standings_tab:
        render_league_standings(
            schedule, scores, schools, conferences, rankings
        )
    with league_rosters_tab:
        # player_download = unique_player_download(all_rosters)
        # st.download_button(
        #     "Download unique player CSV",
        #     data=player_download.to_csv(index=False).encode("utf-8"),
        #     file_name=f"ncaa_nfl_crossover_unique_players_{selected_season}.csv",
        #     mime="text/csv",
        #     width="stretch",
        # )
        render_league_roster_matrix(
            roster_snapshot,
            conferences,
            preview_missing_conferences=is_current_roster_season,
        )
    with league_drafts_tab:
        render_league_draft_board(
            drafts,
            schools,
            conferences,
            selected_season,
        )
    with league_history_tab:
        render_league_history(history_ledger, schools, bowls)

if main_section == MAIN_SECTIONS[1]:
    npl_schedule_tab, npl_standings_tab, npl_league_schedule_tab, npl_projection_tab = st.tabs(
        ["📅 Schedule", "📊 Standings", "🗓️ League Schedule", "🔮 2027 Projection"]
    )
    with npl_schedule_tab:
        render_npl_schedule(
            npl_schedule,
            live_scores,
            schools,
            rankings,
            all_rosters,
            live_starters,
            bowls,
        )
    with npl_standings_tab:
        render_npl_standings(npl_schedule, scores, schools, rankings)
    with npl_league_schedule_tab:
        render_npl_schedule_matrices(
            npl_schedule, live_scores, schools, live_starters
        )
    with npl_projection_tab:
        render_npl_projection(npl_schedule, scores, schools)

if main_section == MAIN_SECTIONS[2]:
    conference_options = [name for name in LEAGUES.keys() if name in set(conferences["Conference"].astype(str))]
    if not conference_options:
        conference_options = list(LEAGUES.keys())

    selected_conference = st.selectbox("Conference", conference_options)
    conference_rosters = roster_snapshot.loc[
        roster_snapshot["league_name"].eq(selected_conference)
    ].copy()
    conf_logo = conference_logo(conferences, selected_conference)
    conf_code = conference_code(conferences, selected_conference)

    st.html(
        f"""
<div class="brand-panel conf-hero" style="--accent:#c8102e;">
  <div class="conf-title-wrap">
    {img_tag(conf_logo, selected_conference, "conf-logo")}
    <div>
      <div class="conf-kicker">{esc(conf_code)} Conference</div>
      <div class="conf-title">{esc(selected_conference)}</div>
    </div>
  </div>
  <img class="league-logo" src="{LEAGUE_LOGO}" alt="{esc(LEAGUE_NAME)}">
</div>
"""
    )
    (
        conf_standings_tab,
        conf_schedule_tab,
        conf_rosters_tab,
        conf_drafts_tab,
        conf_history_tab,
    ) = st.tabs(["📊 Standings", "📅 Schedule", "👥 Rosters", "🧾 Drafts", "🕰️ History"])
    with conf_history_tab:
        render_conference_history(history_ledger, schools, conferences, bowls, selected_conference)
    with conf_standings_tab:
        render_conference_standings(
            schedule,
            scores,
            schools,
            conferences,
            rankings,
            selected_conference,
            starters=static_starters,
        )
    with conf_schedule_tab:
        conference_schedule = filter_conference_schedule(
            schedule,
            schools,
            selected_conference,
        )
        weeks = schedule_weeks(conference_schedule)
        if weeks:
            selected_week = st.selectbox(
                "Week",
                weeks,
                index=next_unplayed_schedule_week_index(
                    weeks, conference_schedule, live_scores
                ),
                key=f"conference_schedule_week_v3_{selected_conference}",
                format_func=week_label,
            )
            week_games = conference_schedule.loc[
                conference_schedule["Week"].eq(selected_week)
            ].copy()
            render_schedule_cards(
                week_games,
                live_scores,
                schools,
                rankings=rankings,
                rosters=all_rosters,
                starters=live_starters,
                bowls=bowls,
                schedule_context=schedule,
                empty_label=f"No Week {selected_week} {selected_conference} games",
                key_prefix=f"conference_schedule_{match_key(selected_conference)}",
            )
            render_conference_schedule_matrix(
                conference_schedule,
                live_scores,
                schools,
                selected_conference,
            )
        else:
            render_schedule_cards(
                conference_schedule,
                live_scores,
                schools,
                rankings=rankings,
                rosters=all_rosters,
                starters=live_starters,
                bowls=bowls,
                schedule_context=schedule,
                empty_label=f"No {selected_conference} games",
                key_prefix=f"conference_schedule_empty_{match_key(selected_conference)}",
            )
            render_conference_schedule_matrix(
                conference_schedule,
                live_scores,
                schools,
                selected_conference,
            )
    with conf_rosters_tab:
        render_roster_matrix(conference_rosters)
        if is_current_roster_season:
            render_conference_draft_pick_matrix(
                conference_rosters,
                future_draft_picks,
            )
    with conf_drafts_tab:
        render_draft_board(
            drafts,
            schools,
            conferences,
            selected_season,
            selected_conference,
        )

if main_section == MAIN_SECTIONS[3]:
    team_options = (
        roster_snapshot["team_name"]
        .dropna()
        .astype(str)
        .sort_values()
        .drop_duplicates()
        .tolist()
    )
    if not team_options:
        st.warning(f"No Week 18 roster snapshot is available for {selected_season}.")
        st.stop()
    selected_team = st.selectbox("Team", team_options)
    selected_team_record = team_record_text(
        schedule,
        scores,
        schools,
        selected_team,
        rankings,
        npl_schedule,
    )
    render_team_hero(roster_snapshot, selected_team, selected_team_record)
    team_schedule_tab, team_roster_tab, team_history_tab = st.tabs(
        ["📅 Schedule", "👥 Rosters", "🕰️ History"]
    )
    with team_schedule_tab:
        ncaa_team_schedule = schedule.loc[
            schedule["TeamA"].eq(selected_team)
            | schedule["TeamB"].eq(selected_team)
        ].copy()
        npl_display_schedule = npl_schedule_for_display(npl_schedule)
        npl_team_schedule = npl_display_schedule.loc[
            npl_display_schedule["TeamA"].eq(selected_team)
            | npl_display_schedule["TeamB"].eq(selected_team)
        ].copy()
        ncaa_col, npl_col = st.columns(2)
        with ncaa_col:
            st.html('<div class="history-section-title"><span>NCAA League Play</span><div></div></div>')
            render_schedule_cards(
                ncaa_team_schedule,
                scores,
                schools,
                rankings=rankings,
                rosters=all_rosters,
                starters=starters,
                bowls=bowls,
                schedule_context=schedule,
                empty_label=f"No NCAA games for {selected_team}",
                stacked=True,
                sort_by_rank=False,
                align_cards=True,
                key_prefix=f"team_schedule_ncaa_{match_key(selected_team)}",
            )
        with npl_col:
            st.html('<div class="history-section-title"><span>Premier League Play</span><div></div></div>')
            render_schedule_cards(
                npl_team_schedule,
                scores,
                schools,
                rankings=rankings,
                rosters=all_rosters,
                starters=starters,
                bowls=bowls,
                schedule_context=npl_display_schedule,
                empty_label=f"No Premier League games for {selected_team}",
                stacked=True,
                sort_by_rank=False,
                align_cards=True,
                key_prefix=f"team_schedule_npl_{match_key(selected_team)}",
            )
    with team_roster_tab:
        render_team_roster(
            roster_snapshot,
            selected_team,
            future_draft_picks if is_current_roster_season else None,
        )
    with team_history_tab:
        render_team_history(history_ledger, full_history_schedule, schools, full_starters, selected_team)

if main_section == MAIN_SECTIONS[4]:
    scored_weeks = pd.to_numeric(scores.get("Week", pd.Series(dtype=float)), errors="coerce")
    latest_scored_week = int(scored_weeks.dropna().max()) if not scored_weeks.dropna().empty else 1
    score_week_options = list(range(1, 18))
    if st.session_state.get("scores_week") not in score_week_options:
        st.session_state.pop("scores_week", None)
    score_week_index = (
        None if "scores_week" in st.session_state
        else max(0, min(latest_scored_week, 17) - 1)
    )
    week_control, search_control, order_control = st.columns([1, 1.8, 1])
    with week_control:
        selected_score_week = st.selectbox(
            "Week",
            score_week_options,
            index=score_week_index,
            format_func=lambda value: f"Week {value}",
            key="scores_week",
        )
    with search_control:
        score_search = st.text_input(
            "Find a team",
            placeholder="Team, nickname, or conference",
            key="scores_search",
        )
    with order_control:
        score_order = st.selectbox(
            "Order",
            ["Highest first", "Lowest first"],
            key="scores_order",
        )
    score_table = build_scores_table(scores, schools, selected_score_week)
    render_scores_board(score_table, schools, selected_score_week, score_search, score_order)
    render_scores_charts(score_table, schools)

if main_section == MAIN_SECTIONS[5]:
    render_rankings(
        rankings,
        schedule,
        npl_schedule,
        scores,
        schools,
        conferences,
        roster_snapshot,
        selected_season,
    )

if main_section == MAIN_SECTIONS[6]:
    player_options = all_time_player_options(all_rosters, full_starters, full_drafts)
    if not player_options:
        st.warning("No player history is currently available.")
    else:
        selected_player = st.selectbox(
            "Player",
            player_options,
            key="all_time_player_selector",
        )
        render_player_dashboard(
            selected_player,
            all_rosters,
            full_starters,
            full_drafts,
            conferences,
            schools,
        )

if main_section == MAIN_SECTIONS[7]:
    render_rules()
