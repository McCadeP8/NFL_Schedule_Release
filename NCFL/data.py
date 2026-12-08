from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import StringIO
from pathlib import Path
import re
from typing import Any, Optional, Tuple
import unicodedata
from urllib.parse import quote

import pandas as pd
from pandas.errors import EmptyDataError
import requests


SLEEPER_API_BASE_URL = "https://api.sleeper.app/v1"

LEAGUES = {
    "Big 12": "1346983655301455872",
    "B1G": "1346983746389151744",
    "SEC": "1346983807705702400",
    "Pac-12": "1346983783475200000",
    "ACC": "1346983719008768000",
    "G6": "1346983691322130432",
    "MW": "1349455273399431168",
    "MAC": "1349455814967971840",
    "C-USA": "1349455990495379456",
    "SBC": "1349456254895951872",
    "American": "1349456864814850048",
    "F12": "1349457011871354880",
}

CONFERENCE_ALIASES = {
    "FCS": "F12",
    "6IX": "G6",
    "The 6ix": "G6",
    "The 12": "F12",
    "Big XII": "Big 12",
    "Big Ten": "B1G",
    "PAC": "Pac-12",
    "AAC": "American",
}

POSITIONS = ["QB", "RB", "WR", "TE"]

SCHOOL_ALIASES = {
    "FSU": "Florida State",
    "Miami": "Miami (FL)",
    "SMU": "Southern Methodist",
    "Oregon St": "Oregon State",
    "Oregon St.": "Oregon State",
    "ECU": "East Carolina",
    "Eastern Carolina": "East Carolina",
    "FAU": "Florida Atlantic",
    "FIU": "Florida International",
    "Sam Houston": "Sam Houston State",
    "Sam Houston St": "Sam Houston State",
    "Sam Houston St.": "Sam Houston State",
    "Southern Miss": "Southern Mississippi",
    "UL Monroe": "Louisiana Monroe",
    "UL Monroe Monroe": "Louisiana Monroe",
    "UL Munroe": "Louisiana Monroe",
    "UL Munroe Monroe": "Louisiana Monroe",
    "UL Monrue": "Louisiana Monroe",
    "UL Monrue Monroe": "Louisiana Monroe",
    "ULM": "Louisiana Monroe",
    "Lousiana Tech": "Louisiana Tech",
    "La Tech": "Louisiana Tech",
    "Tarleton State": "Tarleton St.",
    "Tarleton St": "Tarleton St.",
}

COLUMN_ALIASES = {
    "team a": "TeamA",
    "teama": "TeamA",
    "team_a": "TeamA",
    "team b": "TeamB",
    "teamb": "TeamB",
    "team_b": "TeamB",
    "rivalry": "Rivalry",
    "rivarly": "Rivalry",
    "tier": "Tier",
    "npl tier": "Tier",
    "premier tier": "Tier",
    "division": "Division",
    "npl division": "Division",
    "npl league": "Division",
}

SHEET_ID = "1qjPpIEGmhV8aF3CZ8hi-ijQlIP-_z6QYJzSArjJV9d8"
SCHOOLS_SHEET_ID = "19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY"


_HTTP = requests.Session()
_HTTP.mount("https://", requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=32))


def _get_json(endpoint: str) -> Any:
    response = _HTTP.get(f"{SLEEPER_API_BASE_URL}{endpoint}", timeout=30)
    response.raise_for_status()
    return response.json()


def get_players() -> pd.DataFrame:
    players = _get_json("/players/nfl")
    rows = []

    for player_id, player in players.items():
        rows.append(
            {
                "player_id": player_id,
                "player_name": player.get("full_name"),
                "position": player.get("position"),
                "nfl_team": player.get("team"),
                "injury_status": player.get("injury_status"),
            }
        )

    return pd.DataFrame(rows)


def get_weekly_projections(season: int, weeks: list[int] | tuple[int, ...]) -> pd.DataFrame:
    """Return Sleeper PPR projections for the requested regular-season weeks."""
    requested_weeks = sorted({int(value) for value in weeks if 1 <= int(value) <= 17})

    def projection_rows(week: int) -> list[dict[str, object]]:
        try:
            projections = _get_json(f"/projections/nfl/regular/{int(season)}/{week}") or {}
        except requests.RequestException:
            return []
        week_rows = []
        for player_id, projection in projections.items():
            projected_points = pd.to_numeric(
                (projection or {}).get("pts_ppr"), errors="coerce"
            )
            if pd.isna(projected_points):
                continue
            week_rows.append(
                {
                    "PlayerID": str(player_id),
                    "Week": week,
                    "ProjectedPoints": float(projected_points),
                }
            )
        return week_rows

    rows = []
    with ThreadPoolExecutor(max_workers=min(6, max(1, len(requested_weeks)))) as pool:
        for week_rows in pool.map(projection_rows, requested_weeks):
            rows.extend(week_rows)
    return pd.DataFrame(rows, columns=["PlayerID", "Week", "ProjectedPoints"])


def get_rosters(league_id: Any) -> list[dict[str, Any]]:
    return _get_json(f"/league/{league_id}/rosters")


def get_future_draft_picks(
    future_seasons: int = 3,
    default_rounds: int = 5,
) -> pd.DataFrame:
    rows = []

    def fetch_league(league_id: str) -> Optional[tuple[Any, Any, Any]]:
        try:
            return (
                _get_json(f"/league/{league_id}"),
                get_rosters(league_id),
                _get_json(f"/league/{league_id}/traded_picks") or [],
            )
        except requests.RequestException:
            return None

    with ThreadPoolExecutor(max_workers=len(LEAGUES)) as pool:
        league_payloads = list(pool.map(fetch_league, LEAGUES.values()))

    for (conference, league_id), payload in zip(LEAGUES.items(), league_payloads):
        if payload is None:
            continue
        league, rosters, traded_picks = payload

        league_season = int(league.get("season") or 0)
        settings = league.get("settings") or {}
        rounds = int(settings.get("draft_rounds") or default_rounds)
        roster_ids = sorted(
            int(roster["roster_id"])
            for roster in rosters
            if roster.get("roster_id") is not None
        )
        traded_seasons = {
            int(pick["season"])
            for pick in traded_picks
            if str(pick.get("season", "")).isdigit()
            and int(pick["season"]) > league_season
        }
        seasons = sorted(
            traded_seasons
            | set(range(league_season + 1, league_season + future_seasons + 1))
        )

        ownership = {
            (season, round_number, roster_id): roster_id
            for season in seasons
            for round_number in range(1, rounds + 1)
            for roster_id in roster_ids
        }
        for pick in traded_picks:
            season = int(pick.get("season") or 0)
            round_number = int(pick.get("round") or 0)
            original_roster_id = int(pick.get("roster_id") or 0)
            owner_roster_id = int(pick.get("owner_id") or 0)
            key = (season, round_number, original_roster_id)
            if key in ownership and owner_roster_id:
                ownership[key] = owner_roster_id

        for (season, round_number, original_roster_id), owner_roster_id in ownership.items():
            rows.append(
                {
                    "league_name": conference,
                    "league_id": str(league_id),
                    "season": season,
                    "round": round_number,
                    "original_roster_id": original_roster_id,
                    "owner_roster_id": owner_roster_id,
                }
            )

    return pd.DataFrame(rows)


def get_roster(
    league_id: Any,
    players: Optional[pd.DataFrame] = None,
    league_name: Optional[str] = None,
) -> pd.DataFrame:
    rosters = get_rosters(league_id)
    if players is None:
        players = get_players()

    rows = []
    for roster in rosters:
        metadata = roster.get("metadata") or {}
        starters = set(roster.get("starters") or [])
        reserve = set(roster.get("reserve") or [])
        taxi = set(roster.get("taxi") or [])

        for player_id in roster.get("players") or []:
            if player_id in starters:
                roster_spot = "Starter"
            elif player_id in reserve:
                roster_spot = "Reserve"
            elif player_id in taxi:
                roster_spot = "Taxi"
            else:
                roster_spot = "Bench"

            rows.append(
                {
                    "league_id": str(roster.get("league_id")),
                    "league_name": league_name,
                    "roster_id": roster.get("roster_id"),
                    "owner_id": roster.get("owner_id"),
                    "sleeper_team_name": metadata.get("team_name"),
                    "player_id": player_id,
                    "roster_spot": roster_spot,
                }
            )

    roster_df = pd.DataFrame(rows)
    if roster_df.empty:
        return roster_df

    return roster_df.merge(players, on="player_id", how="left")


def _read_csv_url(url: str) -> pd.DataFrame:
    headers = {"User-Agent": "Mozilla/5.0"}
    response = _HTTP.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    if not response.text.strip():
        raise EmptyDataError("No columns to parse from file")
    return _normalize_sheet(pd.read_csv(StringIO(response.text)))


def _sheet_csv_url(sheet_id: str, gid: Any) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:csv&gid={gid}"


def _sheet_name_csv_url(sheet_id: str, sheet_name: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:csv&sheet={quote(sheet_name)}"


def _sheet_export_url(sheet_id: str, gid: Any) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"


def _read_google_sheet(sheet_id: str, gid: Any) -> pd.DataFrame:
    try:
        return _read_csv_url(_sheet_csv_url(sheet_id, gid))
    except requests.RequestException:
        return _read_csv_url(_sheet_export_url(sheet_id, gid))


def _empty_schedule() -> pd.DataFrame:
    return pd.DataFrame(
        columns=["Year", "Week", "TeamA", "TeamB", "Conference", "Notes", "Rivalry"]
    )


def _empty_npl_schedule() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "Year", "Week", "Tier", "Division", "TeamA", "TeamB",
            "TeamASeed", "TeamBSeed", "Notes", "Rivalry",
        ]
    )


def _empty_scores() -> pd.DataFrame:
    return pd.DataFrame(columns=["Year", "Team", "Week", "Points"])


def _empty_rankings() -> pd.DataFrame:
    return pd.DataFrame(columns=["Year", "Week", "Type", "Rank", "Team"])


def _empty_drafts() -> pd.DataFrame:
    return pd.DataFrame(columns=["Year", "Conference", "Type", "Round", "Pick", "Team", "Player"])


def _empty_bowls() -> pd.DataFrame:
    return pd.DataFrame(columns=["Bowl", "Logo"])


def _empty_player_pictures() -> pd.DataFrame:
    return pd.DataFrame(columns=["Player", "Picture"])


def _empty_starters() -> pd.DataFrame:
    return pd.DataFrame(columns=["Team", "Position", "Player", "RosterSpot", "Week", "Year", "Conference", "Points", "TeamPoints"])


def _safe_read_csv_url(url: str, fallback: pd.DataFrame) -> pd.DataFrame:
    try:
        return _read_csv_url(url)
    except (requests.RequestException, EmptyDataError):
        return fallback.copy()


def _safe_read_google_sheet(
    sheet_id: str,
    gid: Any,
    fallback: pd.DataFrame,
) -> pd.DataFrame:
    try:
        return _read_google_sheet(sheet_id, gid)
    except requests.RequestException:
        return fallback.copy()


def _ensure_columns(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    df = df.copy()
    for column in columns:
        if column not in df.columns:
            df[column] = pd.NA
    return df


def _has_columns(df: pd.DataFrame, columns: list[str]) -> bool:
    return all(column in df.columns for column in columns)


def _optional_npl_schedule() -> pd.DataFrame:
    npl_schedule_path = Path(__file__).with_name("npl_schedule_2026.csv")
    if npl_schedule_path.exists():
        return _normalize_sheet(pd.read_csv(npl_schedule_path))

    for sheet_name in ("NPL", "NPL Schedule", "Premier League"):
        try:
            schedule = _read_csv_url(_sheet_name_csv_url(SCHOOLS_SHEET_ID, sheet_name))
        except (requests.RequestException, EmptyDataError):
            continue
        if _has_columns(schedule, ["Week", "TeamA", "TeamB"]):
            return schedule

    return _empty_npl_schedule()


def _optional_schedule() -> Optional[pd.DataFrame]:
    schedule_path = Path(__file__).with_name("schedule_2026.csv")
    if not schedule_path.exists():
        return None

    schedule = _normalize_sheet(pd.read_csv(schedule_path))
    if not _has_columns(schedule, ["Week", "TeamA", "TeamB"]):
        return None
    schedule["Year"] = 2026
    return schedule


def _derive_schedule_conference_flags(schedule: pd.DataFrame, schools: pd.DataFrame) -> pd.DataFrame:
    schedule = schedule.copy()
    if schedule.empty or schools.empty or not _has_columns(schedule, ["TeamA", "TeamB"]):
        return schedule
    if "Conference" in schedule.columns and schedule["Conference"].notna().any():
        return schedule
    if not _has_columns(schools, ["School", "Conference"]):
        return schedule

    school_conferences = (
        schools.dropna(subset=["School"])
        .assign(Conference=lambda frame: frame["Conference"].map(_normalize_conference))
        .drop_duplicates("School", keep="last")
        .set_index("School")["Conference"]
        .to_dict()
    )
    schedule["Conference"] = schedule.apply(
        lambda row: bool(
            school_conferences.get(row.get("TeamA"))
            and school_conferences.get(row.get("TeamA")) == school_conferences.get(row.get("TeamB"))
        ),
        axis=1,
    )
    return schedule


def _school_match_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


_SCHOOL_ALIAS_LOOKUP = {
    _school_match_text(str(key)): normalized for key, normalized in SCHOOL_ALIASES.items()
}


@lru_cache(maxsize=None)
def _normalize_school_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", value)
    text = text.replace("\u00a0", " ").replace("\u200b", "").strip()
    text = re.sub(r"\s+", " ", text)
    return _SCHOOL_ALIAS_LOOKUP.get(_school_match_text(text), text)


def _normalize_school(value: object) -> object:
    if pd.isna(value):
        return value
    return _normalize_school_text(str(value))


def _normalize_school_names(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    for column in ("School", "Team", "TeamA", "TeamB"):
        if column in df.columns:
            # Normalize each distinct name once instead of once per row.
            mapping = {value: _normalize_school(value) for value in df[column].dropna().unique()}
            df[column] = df[column].map(mapping).where(df[column].notna(), df[column])
    return df


def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    rename_map = {}
    for column in df.columns:
        clean = str(column).strip()
        alias_key = clean.lower().replace("-", " ").replace(".", "")
        rename_map[column] = COLUMN_ALIASES.get(alias_key, clean)
    return df.rename(columns=rename_map)


def _normalize_sheet(df: pd.DataFrame) -> pd.DataFrame:
    return _normalize_school_names(_normalize_columns(df))


def _repair_school_branding(schools: pd.DataFrame) -> pd.DataFrame:
    schools = schools.copy()
    if schools.empty or "School" not in schools.columns:
        return schools

    school_names = schools["School"].fillna("").astype(str)
    nicknames = schools.get("Nickname", pd.Series("", index=schools.index)).fillna("").astype(str)
    cajuns_mask = (
        school_names.eq("Louisiana Monroe")
        & nicknames.str.contains("Ragin", case=False, na=False)
    )
    schools.loc[cajuns_mask, "School"] = "Louisiana"
    schools["School"] = schools["School"].map(_normalize_school)
    schools = schools.drop_duplicates("School", keep="last").reset_index(drop=True)

    return schools


def _normalize_conference(value: object) -> str:
    conference = str(value).strip()
    aliases = {str(key).casefold(): normalized for key, normalized in CONFERENCE_ALIASES.items()}
    return aliases.get(conference.casefold(), conference)


def _parse_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    return text in {"true", "t", "yes", "y", "1"}


def _fallback_conferences(schools: pd.DataFrame) -> pd.DataFrame:
    school_conferences = set(
        schools["Conference"].dropna().map(_normalize_conference).astype(str)
    )
    conferences = [name for name in LEAGUES if name in school_conferences]
    return pd.DataFrame(
        {
            "Conference": conferences,
            "Code": conferences,
            "Logo": ["" for _ in conferences],
        }
    )


def get_data() -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    schools_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=1436567589"
    conferences_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=1436567589"
    schedule_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=1612692704"
    scores_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=702965459"
    rankings_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=1261881922"
    drafts_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=1037681902"
    bowls_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=445477995"
    player_pictures_url = "https://docs.google.com/spreadsheets/d/19bH4vYzaV7pbuQ2bcdz3HAaOWGb-BBJhQ9EgBp7YvoY/export?format=csv&gid=1477564005"

    local_schedule = _optional_schedule()
    schedule_fallback = local_schedule if local_schedule is not None else _empty_schedule()
    starters_path = Path(__file__).with_name("weekly_starters.csv")

    def read_conferences() -> Any:
        try:
            return _read_csv_url(conferences_url)
        except requests.RequestException as exc:
            return exc

    def read_starters() -> pd.DataFrame:
        if not starters_path.exists():
            return _empty_starters()
        return _normalize_sheet(pd.read_csv(starters_path, low_memory=False))

    # Every source is independent, so download them concurrently instead of
    # waiting on each Google Sheets request in turn.
    with ThreadPoolExecutor(max_workers=10) as pool:
        schools_job = pool.submit(_read_csv_url, schools_url)
        conferences_job = pool.submit(read_conferences)
        schedule_job = pool.submit(_safe_read_csv_url, schedule_url, schedule_fallback)
        scores_job = pool.submit(_safe_read_csv_url, scores_url, _empty_scores())
        rankings_job = pool.submit(_safe_read_csv_url, rankings_url, _empty_rankings())
        drafts_job = pool.submit(_safe_read_csv_url, drafts_url, _empty_drafts())
        bowls_job = pool.submit(_safe_read_csv_url, bowls_url, _empty_bowls())
        pictures_job = pool.submit(
            _safe_read_csv_url, player_pictures_url, _empty_player_pictures()
        )
        npl_job = pool.submit(_optional_npl_schedule)
        starters_job = pool.submit(read_starters)

    schools = schools_job.result()
    schedule = schedule_job.result()
    scores = scores_job.result()
    rankings = rankings_job.result()
    drafts = drafts_job.result()
    bowls = bowls_job.result()
    player_pictures = pictures_job.result()
    npl_schedule = npl_job.result()
    starters = starters_job.result()
    conferences_result = conferences_job.result()

    if not _has_columns(schools, ["School", "TeamID"]):
        schools = _read_google_sheet(SCHOOLS_SHEET_ID, 0)
    if rankings.empty:
        rankings = _safe_read_google_sheet(SCHOOLS_SHEET_ID, 1261881922, _empty_rankings())
    if drafts.empty:
        drafts = _safe_read_google_sheet(SCHOOLS_SHEET_ID, 1037681902, _empty_drafts())
    if bowls.empty:
        bowls = _safe_read_google_sheet(SCHOOLS_SHEET_ID, 445477995, _empty_bowls())
    if player_pictures.empty:
        player_pictures = _safe_read_google_sheet(
            SCHOOLS_SHEET_ID, 1477564005, _empty_player_pictures()
        )
    schools = _repair_school_branding(schools)
    schedule = _ensure_columns(schedule, ["Year", "Week", "TeamA", "TeamB", "Conference", "Notes", "Rivalry"])
    schedule = _derive_schedule_conference_flags(schedule, schools)
    npl_schedule = _ensure_columns(npl_schedule, ["Year", "Week", "Tier", "Division", "TeamA", "TeamB", "TeamASeed", "TeamBSeed", "Notes", "Rivalry"])
    scores = _ensure_columns(scores, ["Year", "Team", "Week", "Points"])
    rankings = _ensure_columns(rankings, ["Year", "Week", "Type", "Rank", "Team"])
    drafts = _ensure_columns(drafts, ["Year", "Conference", "Type", "Round", "Pick", "Team", "Player"])
    bowls = _ensure_columns(bowls, ["Bowl", "Logo"])
    player_pictures = _ensure_columns(player_pictures, ["Player", "Picture"])
    starters = _ensure_columns(starters, ["Team", "Position", "Player", "RosterSpot", "Week", "Year", "Conference", "Points", "TeamPoints"])

    try:
        if isinstance(conferences_result, Exception):
            raise conferences_result
        conferences = conferences_result
        if "Conference" not in conferences.columns:
            conferences = _fallback_conferences(schools)
    except requests.RequestException:
        conferences = _safe_read_google_sheet(
            SCHOOLS_SHEET_ID,
            1436567589,
            _fallback_conferences(schools),
        )

    conferences = conferences.copy()
    for column in ("Conference", "Code", "Logo"):
        if column not in conferences.columns:
            conferences[column] = ""
    conferences["Conference"] = conferences["Conference"].map(_normalize_conference)
    conferences["Code"] = conferences["Code"].map(_normalize_conference)
    conferences["Logo"] = conferences["Logo"].map(
        lambda value: "" if pd.isna(value) else str(value).strip()
    )

    existing = set(conferences["Conference"].dropna().astype(str))
    missing = [conference for conference in LEAGUES if conference not in existing]
    if missing:
        conferences = pd.concat(
            [
                conferences,
                pd.DataFrame(
                    {
                        "Conference": missing,
                        "Code": missing,
                        "Logo": ["" for _ in missing],
                    }
                ),
            ],
            ignore_index=True,
        )

    if "Year" in schedule.columns:
        schedule["Year"] = pd.to_numeric(schedule["Year"], errors="coerce")
    if "Week" in schedule.columns:
        schedule["Week"] = pd.to_numeric(schedule["Week"], errors="coerce")
    if "Conference" in schedule.columns:
        schedule["Conference"] = schedule["Conference"].map(_parse_bool)
    if "Year" in npl_schedule.columns:
        npl_schedule["Year"] = pd.to_numeric(npl_schedule["Year"], errors="coerce")
    if "Week" in npl_schedule.columns:
        npl_schedule["Week"] = pd.to_numeric(npl_schedule["Week"], errors="coerce")
    for column in ("TeamASeed", "TeamBSeed"):
        if column in npl_schedule.columns:
            npl_schedule[column] = pd.to_numeric(npl_schedule[column], errors="coerce")
    if "Year" in scores.columns:
        scores["Year"] = pd.to_numeric(scores["Year"], errors="coerce")
    if "Week" in scores.columns:
        scores["Week"] = pd.to_numeric(scores["Week"], errors="coerce")
    if "Points" in scores.columns:
        scores["Points"] = pd.to_numeric(scores["Points"], errors="coerce")
    if "Year" in rankings.columns:
        rankings["Year"] = pd.to_numeric(rankings["Year"], errors="coerce")
    if "Week" in rankings.columns:
        rankings["Week"] = pd.to_numeric(rankings["Week"], errors="coerce")
    if "Rank" in rankings.columns:
        rankings["Rank"] = pd.to_numeric(rankings["Rank"], errors="coerce")
    if "Year" in drafts.columns:
        drafts["Year"] = pd.to_numeric(drafts["Year"], errors="coerce")
    if "Round" in drafts.columns:
        drafts["Round"] = pd.to_numeric(drafts["Round"], errors="coerce")
    if "Pick" in drafts.columns:
        drafts["Pick"] = pd.to_numeric(drafts["Pick"], errors="coerce")
    if "Conference" in drafts.columns:
        drafts["Conference"] = drafts["Conference"].map(_normalize_conference)
    drafts = _normalize_school_names(drafts)
    if "Year" in starters.columns:
        starters["Year"] = pd.to_numeric(starters["Year"], errors="coerce")
    if "Week" in starters.columns:
        starters["Week"] = pd.to_numeric(starters["Week"], errors="coerce")
    if "Points" in starters.columns:
        starters["Points"] = pd.to_numeric(starters["Points"], errors="coerce")
    if "TeamPoints" in starters.columns:
        starters["TeamPoints"] = pd.to_numeric(starters["TeamPoints"], errors="coerce")
    if "Conference" in starters.columns:
        starters["Conference"] = starters["Conference"].map(_normalize_conference)
    starters = _normalize_school_names(starters)
    player_pictures["Player"] = player_pictures["Player"].astype("string").str.strip()
    player_pictures["Picture"] = player_pictures["Picture"].astype("string").str.strip()
    player_pictures = player_pictures.loc[
        player_pictures["Player"].notna() & player_pictures["Player"].ne("")
    ].drop_duplicates("Player", keep="last").reset_index(drop=True)

    return schools, conferences, schedule, scores, rankings, drafts, starters, bowls, player_pictures, npl_schedule


# The nightly GitHub Action commits scores to main. Reading that copy directly
# means the hosted app shows new weeks without waiting for a redeploy.
PUBLISHED_STARTERS_URL = (
    "https://raw.githubusercontent.com/McCadeP8/NFL_Schedule_Release/main/NCFL/weekly_starters.csv"
)
STARTER_REQUIRED_COLUMNS = ["Team", "Position", "Player", "RosterSpot", "Week", "Year", "Conference", "Points", "TeamPoints"]


def _prepare_starters(starters: pd.DataFrame) -> pd.DataFrame:
    starters = _ensure_columns(_normalize_sheet(starters), STARTER_REQUIRED_COLUMNS)
    for column in ("Year", "Week", "Points", "TeamPoints"):
        starters[column] = pd.to_numeric(starters[column], errors="coerce")
    starters["Conference"] = starters["Conference"].map(_normalize_conference)
    return _normalize_school_names(starters)


def load_published_starters() -> Tuple[pd.DataFrame, str]:
    """Return (starters, source). Prefers GitHub main; falls back to the local file."""
    try:
        response = _HTTP.get(PUBLISHED_STARTERS_URL, timeout=30)
        response.raise_for_status()
        remote = pd.read_csv(StringIO(response.text), low_memory=False)
        if _has_columns(remote, ["Team", "Week", "Year", "TeamPoints"]) and len(remote):
            return _prepare_starters(remote), "github"
    except (requests.RequestException, ValueError, EmptyDataError):
        pass
    starters_path = Path(__file__).with_name("weekly_starters.csv")
    if not starters_path.exists():
        return _empty_starters(), "none"
    return _prepare_starters(pd.read_csv(starters_path, low_memory=False)), "local"


def enrich_rosters(rosters: pd.DataFrame, schools: pd.DataFrame) -> pd.DataFrame:
    schools = schools.copy()
    schools["TeamID"] = pd.to_numeric(schools["TeamID"], errors="coerce")
    schools["Conference"] = schools["Conference"].map(_normalize_conference)
    schools = schools.rename(
        columns={
            "School": "school",
            "Logo": "team_logo",
            "Conference": "conference",
            "Color": "team_color",
            "Color2": "team_color2",
            "Wordmark": "team_wordmark",
        }
    )

    enriched = rosters.merge(
        schools,
        left_on=["league_name", "roster_id"],
        right_on=["conference", "TeamID"],
        how="left",
    )
    enriched["team_name"] = enriched["school"].fillna(enriched["sleeper_team_name"])
    enriched["team_name"] = enriched["team_name"].fillna(
        "Roster " + enriched["roster_id"].astype(str)
    )
    enriched["team_color"] = enriched["team_color"].fillna("#1a2030")
    enriched["team_color2"] = enriched["team_color2"].fillna("#c8102e")

    return enriched.sort_values(
        ["league_name", "team_name", "position", "player_name"],
        na_position="last",
    ).reset_index(drop=True)


def load_all_rosters(schools: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    players = get_players()
    if schools is None:
        schools, *_ = get_data()
    with ThreadPoolExecutor(max_workers=len(LEAGUES)) as pool:
        league_rosters = list(
            pool.map(
                lambda item: get_roster(league_id=item[1], players=players, league_name=item[0]),
                LEAGUES.items(),
            )
        )

    return enrich_rosters(pd.concat(league_rosters, ignore_index=True), schools)


def load_branding_data() -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    return get_data()


def position_table(rosters: pd.DataFrame, position: str) -> pd.DataFrame:
    filtered = rosters.loc[rosters["position"].eq(position)].copy()
    if filtered.empty:
        return pd.DataFrame()

    filtered["player_label"] = filtered["player_name"].fillna(filtered["player_id"])
    team_players = {}

    for team_name, team_roster in filtered.groupby("team_name"):
        team_players[team_name] = sorted(team_roster["player_label"].dropna())

    return pd.DataFrame.from_dict(team_players, orient="index").transpose().fillna("")
