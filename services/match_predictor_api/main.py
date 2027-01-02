"""Authenticated HTTP interface for the standalone match predictor."""

from __future__ import annotations

import hmac
import os
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from .data_store import DataSnapshot, DataUnavailableError, MatchDataStore
from .inference import EnsemblePredictor, asof_features

SERVICE_ROOT = Path(__file__).resolve().parent
MODEL_DIR = Path(os.getenv("MATCH_PREDICTOR_MODEL_DIR", SERVICE_ROOT / "models"))


class PredictionRequest(BaseModel):
    home: str = Field(min_length=1, max_length=80)
    away: str = Field(min_length=1, max_length=80)
    match_date: date

    @field_validator("home", "away", mode="before")
    @classmethod
    def clean_team_name(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Team names cannot be blank.")
        return cleaned


def _require_service_token(authorization: Annotated[str | None, Header()] = None) -> None:
    expected = os.getenv("MATCH_PREDICTOR_API_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Prediction service authentication is not configured.",
        )
    supplied = ""
    if authorization:
        scheme, separator, value = authorization.partition(" ")
        if separator and scheme.casefold() == "bearer":
            supplied = value.strip()
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid service token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _snapshot_or_503(store: MatchDataStore) -> DataSnapshot:
    try:
        return store.snapshot()
    except DataUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Validated match data is currently unavailable.",
        ) from error


def create_app(
    store: MatchDataStore | None = None,
    predictor: EnsemblePredictor | None = None,
) -> FastAPI:
    data_store = store or MatchDataStore()
    model = predictor
    model_lock = threading.Lock()

    def loaded_model() -> EnsemblePredictor:
        nonlocal model
        if model is None:
            with model_lock:
                if model is None:
                    try:
                        model = EnsemblePredictor(MODEL_DIR)
                    except Exception as error:
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The prediction model is unavailable.",
                        ) from error
        return model

    app = FastAPI(
        title="Footy-Scout Match Predictor",
        version="1.0.0",
        description=(
            "Experimental English Premier League home/draw/away probabilities. "
            "The service fetches historical results into its own server-side cache."
        ),
    )

    @app.get("/healthz", tags=["health"])
    def health() -> dict[str, object]:
        return {
            "status": "ok",
            "authentication_configured": bool(
                os.getenv("MATCH_PREDICTOR_API_TOKEN", "").strip()
            ),
        }

    @app.get("/v1/teams", dependencies=[Depends(_require_service_token)])
    def teams() -> dict[str, object]:
        snapshot = _snapshot_or_503(data_store)
        return {
            "teams": snapshot.teams,
            "latest_result_date": snapshot.latest_result_date.isoformat(),
            "data_refreshed_at": snapshot.refreshed_at,
            "data_stale": snapshot.stale,
            "warning": snapshot.warning,
        }

    @app.post("/v1/predict", dependencies=[Depends(_require_service_token)])
    def predict(request: PredictionRequest) -> dict[str, object]:
        snapshot = _snapshot_or_503(data_store)
        predictor_instance = loaded_model()
        if request.match_date <= predictor_instance.development_end:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Choose a date after the model development period, which ended "
                    f"on {predictor_instance.development_end.isoformat()}."
                ),
            )
        try:
            features = asof_features(
                snapshot.matches,
                request.home,
                request.away,
                request.match_date,
                predictor_instance.k_factor,
                predictor_instance.home_advantage,
                known_teams=snapshot.teams,
            )
        except ValueError as error:
            raise HTTPException(
                status_code=422,
                detail=str(error),
            ) from error

        home_probability, draw_probability, away_probability = predictor_instance.predict(
            features
        )
        return {
            "home": request.home,
            "away": request.away,
            "match_date": request.match_date.isoformat(),
            "probabilities": {
                "home_win": home_probability,
                "draw": draw_probability,
                "away_win": away_probability,
            },
            "latest_result_date": snapshot.latest_result_date.isoformat(),
            "data_refreshed_at": snapshot.refreshed_at,
            "data_stale": snapshot.stale,
            "warning": snapshot.warning,
            "generated_at": datetime.now(UTC).isoformat(),
            "model": "combined PyTorch MLP ensemble (seeds 42, 123, 2026)",
            "model_disclaimer": (
                "Experimental probabilities, not betting or financial advice. "
                "The archived 2025–26 evaluation reported 49.5% accuracy and "
                "0% draw recall; this is not a proven forecasting system."
            ),
        }

    return app


app = create_app()
