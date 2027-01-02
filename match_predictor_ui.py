"""Streamlit view for the separately hosted match prediction service."""

from __future__ import annotations

from datetime import date
import os
from typing import Any

import requests
import streamlit as st

from match_predictor_client import (
    PredictorSettings,
    fetch_teams,
    predict_match,
    predictor_settings,
)


@st.cache_data(ttl=900, show_spinner=False)
def _cached_teams(url: str, token: str) -> dict[str, Any]:
    return fetch_teams(PredictorSettings(url=url, token=token))


def render_match_predictor() -> None:
    st.html("<div class='fs-kicker'>Fixture intelligence</div>")
    st.title("Predict a match")
    st.markdown(
        "Choose the home side, away side and fixture date. The independent "
        "prediction service keeps the results data on its own server and returns "
        "home-win, draw and away-win probabilities."
    )

    settings = predictor_settings(os.environ, st.secrets)
    if settings is None:
        st.info(
            "The site owner needs to configure MATCH_PREDICTOR_URL and "
            "MATCH_PREDICTOR_API_TOKEN in the Streamlit server settings. "
            "Visitors do not need to provide an API key."
        )
        return

    try:
        with st.spinner("Loading teams from the prediction service…"):
            team_payload = _cached_teams(settings.url, settings.token)
    except (requests.RequestException, ValueError):
        st.error(
            "The match prediction service is unavailable or not configured. "
            "Try again later, or ask the site owner to check its deployment."
        )
        return

    teams = [team for team in team_payload["teams"] if isinstance(team, str)]
    if len(teams) < 2:
        st.warning("The prediction service has not loaded enough team data yet.")
        return
    if team_payload.get("data_stale"):
        st.warning(
            "The data provider could not be reached during the last refresh; "
            "the service is using its cached match results."
        )
    if team_payload.get("warning"):
        st.caption(str(team_payload["warning"]))

    with st.form("match_prediction_form"):
        home = st.selectbox("Home team", teams, key="prediction_home")
        away_choices = [team for team in teams if team != home]
        away = st.selectbox("Away team", away_choices, key="prediction_away")
        match_date = st.date_input(
            "Match date",
            value=max(date.today(), date(2025, 7, 1)),
            min_value=date(2025, 7, 1),
            key="prediction_date",
            help="The model only accepts dates after its 2024–25 development data.",
        )
        submitted = st.form_submit_button("Get prediction", type="primary")

    st.caption(
        "Latest completed match in the service data: "
        f"{team_payload.get('latest_result_date', 'unknown')} · "
        "only matches before your selected fixture date are used."
    )
    if not submitted:
        return

    try:
        with st.spinner("Calculating the matchup…"):
            result = predict_match(settings, home, away, match_date)
    except requests.HTTPError as error:
        status_code = error.response.status_code if error.response else "unknown"
        st.error(
            "The prediction service rejected this request "
            f"(HTTP {status_code}). Check the fixture date and team selections."
        )
        return
    except (requests.RequestException, ValueError):
        st.error("The prediction service could not return a valid result. Try again later.")
        return

    probabilities = result["probabilities"]
    columns = st.columns(3)
    outcomes = (
        ("Home win", probabilities["home_win"]),
        ("Draw", probabilities["draw"]),
        ("Away win", probabilities["away_win"]),
    )
    for column, (label, probability) in zip(columns, outcomes, strict=True):
        column.metric(label, f"{float(probability):.1%}")

    st.progress(
        min(max(float(max(probabilities.values())), 0.0), 1.0),
        text="Highest model probability (not a certainty)",
    )
    st.caption(
        f"Model: {result.get('model', 'experimental ensemble')} · "
        f"latest result date: {result.get('latest_result_date', 'unknown')} · "
        f"generated: {result.get('generated_at', 'unknown')}"
    )
    if result.get("data_stale") or result.get("warning"):
        st.warning(
            "The service used cached data because the source could not be refreshed. "
            "Check the latest-result date before relying on the probabilities."
        )
    st.warning(str(result.get("model_disclaimer", "Experimental model output.")))
