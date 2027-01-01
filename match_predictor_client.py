"""Server-side HTTP client for the separately deployed predictor API."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
import math
from typing import Any

import requests

CONNECT_TIMEOUT_SECONDS = 4
READ_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class PredictorSettings:
    url: str
    token: str


def predictor_settings(
    environ: Mapping[str, str], secrets: Mapping[str, Any] | None = None
) -> PredictorSettings | None:
    secrets = secrets or {}
    url = environ.get("MATCH_PREDICTOR_URL", "") or str(
        secrets.get("MATCH_PREDICTOR_URL", "")
    )
    token = environ.get("MATCH_PREDICTOR_API_TOKEN", "") or str(
        secrets.get("MATCH_PREDICTOR_API_TOKEN", "")
    )
    url, token = url.strip().rstrip("/"), token.strip()
    if not url or not token:
        return None
    return PredictorSettings(url=url, token=token)


def _request_headers(settings: PredictorSettings) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.token}",
        "Accept": "application/json",
    }


def fetch_teams(settings: PredictorSettings) -> dict[str, Any]:
    response = requests.get(
        f"{settings.url}/v1/teams",
        headers=_request_headers(settings),
        timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("teams"), list):
        raise ValueError("Prediction service returned an invalid team list.")  # noqa: TRY004
    return payload


def predict_match(
    settings: PredictorSettings, home: str, away: str, match_date: date
) -> dict[str, Any]:
    response = requests.post(
        f"{settings.url}/v1/predict",
        headers=_request_headers(settings),
        json={"home": home, "away": away, "match_date": match_date.isoformat()},
        timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS),
    )
    response.raise_for_status()
    payload = response.json()
    probabilities = payload.get("probabilities") if isinstance(payload, dict) else None
    if not isinstance(probabilities, dict) or any(
        key not in probabilities for key in ("home_win", "draw", "away_win")
    ):
        raise ValueError("Prediction service returned an invalid probability result.")
    try:
        values = [float(probabilities[key]) for key in ("home_win", "draw", "away_win")]
    except (TypeError, ValueError) as error:
        raise ValueError("Prediction service returned invalid probabilities.") from error
    if (
        not all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in values)
        or not math.isclose(sum(values), 1.0, abs_tol=0.002)
    ):
        raise ValueError("Prediction service returned invalid probabilities.")
    return payload
