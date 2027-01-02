"""Leakage-safe feature construction and compact NumPy ensemble inference."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

SEEDS = (42, 123, 2026)
ARTIFACT_NAME = "combined_ensemble.npz"


@dataclass(frozen=True)
class MatchFeatures:
    base: np.ndarray
    elo: np.ndarray
    recent: np.ndarray
    recent_mask: np.ndarray


class FeatureEngine:
    def __init__(self, k_factor: float, home_advantage: float) -> None:
        self.history: dict[str, list[dict[str, object]]] = defaultdict(list)
        self.elo: dict[str, float] = defaultdict(lambda: 1500.0)
        self.k_factor = k_factor
        self.home_advantage = home_advantage

    def finish(self, row: object) -> None:
        home = str(row.HomeTeam)  # type: ignore[attr-defined]
        away = str(row.AwayTeam)  # type: ignore[attr-defined]
        home_goals = int(row.FTHG)  # type: ignore[attr-defined]
        away_goals = int(row.FTAG)  # type: ignore[attr-defined]
        match_date = row.Date  # type: ignore[attr-defined]
        home_points = 3 if home_goals > away_goals else (1 if home_goals == away_goals else 0)
        away_points = 3 if away_goals > home_goals else (1 if away_goals == home_goals else 0)
        home_rating, away_rating = self.elo[home], self.elo[away]
        self.history[home].append(
            {
                "points": home_points,
                "gf": home_goals,
                "ga": away_goals,
                "at_home": True,
                "date": match_date,
                "opp_elo": away_rating,
            }
        )
        self.history[away].append(
            {
                "points": away_points,
                "gf": away_goals,
                "ga": home_goals,
                "at_home": False,
                "date": match_date,
                "opp_elo": home_rating,
            }
        )
        expected_home = 1.0 / (
            1.0 + 10.0 ** ((away_rating - home_rating - self.home_advantage) / 400.0)
        )
        actual_home = 1.0 if home_points == 3 else (0.5 if home_points == 1 else 0.0)
        delta = self.k_factor * (actual_home - expected_home)
        self.elo[home] = home_rating + delta
        self.elo[away] = away_rating - delta

    def _team_features(
        self, team: str, at_home: bool, match_date: pd.Timestamp
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        history = self.history[team]
        recent = history[-5:]
        venue = [match for match in history if match["at_home"] == at_home][-5:]

        def totals(rows: list[dict[str, object]]) -> list[float]:
            return [
                float(sum(int(match[key]) for match in rows))
                for key in ("points", "gf", "ga")
            ]

        base = np.asarray(
            totals(recent) + totals(venue) + [len(recent), len(venue)], dtype=np.float32
        )
        weighted_points = sum(
            int(match["points"])
            * float(np.clip(1.0 + (float(match["opp_elo"]) - 1500.0) / 700.0, 0.6, 1.4))
            for match in recent
        )
        mean_opponent = (
            sum(float(match["opp_elo"]) for match in recent) / len(recent)
            if recent else 1500.0
        )
        elo = np.asarray(
            [(self.elo[team] - 1500.0) / 400.0, weighted_points / 15.0,
             (mean_opponent - 1500.0) / 400.0], dtype=np.float32
        )
        recent_values = np.zeros((5, 5), dtype=np.float32)
        recent_mask = np.zeros(5, dtype=np.float32)
        for index, match in enumerate(recent, start=5 - len(recent)):
            days = max((match_date - match["date"]).days, 0)  # type: ignore[operator]
            recent_values[index] = [
                int(match["points"]) / 3.0,
                int(match["gf"]) / 5.0,
                int(match["ga"]) / 5.0,
                float(bool(match["at_home"])),
                min(days / 60.0, 4.0),
            ]
            recent_mask[index] = 1.0
        return base, elo, recent_values, recent_mask

    def features(self, home: str, away: str, match_date: pd.Timestamp) -> MatchFeatures:
        home_values = self._team_features(home, True, match_date)
        away_values = self._team_features(away, False, match_date)
        return MatchFeatures(
            base=np.concatenate((home_values[0], away_values[0])),
            elo=np.concatenate((home_values[1], away_values[1])),
            recent=np.stack((home_values[2], away_values[2])),
            recent_mask=np.stack((home_values[3], away_values[3])),
        )


def asof_features(
    matches: pd.DataFrame,
    home: str,
    away: str,
    match_date: date,
    k_factor: float,
    home_advantage: float,
    known_teams: Iterable[str] | None = None,
) -> MatchFeatures:
    if home == away:
        raise ValueError("Home and away teams must be different.")
    known = (
        set(known_teams)
        if known_teams is not None
        else set(matches["HomeTeam"]) | set(matches["AwayTeam"])
    )
    if home not in known or away not in known:
        raise ValueError("Choose teams listed by the match prediction service.")

    as_of = pd.Timestamp(match_date)
    past = matches.loc[matches["Date"] < as_of].sort_values(
        ["Date", "HomeTeam", "AwayTeam"], kind="stable"
    )
    engine = FeatureEngine(k_factor, home_advantage)
    for _, block in past.groupby("Date", sort=True):
        for row in block.itertuples(index=False):
            engine.finish(row)
    return engine.features(home, away, as_of)


class EnsemblePredictor:
    def __init__(self, model_dir: str | Path) -> None:
        artifact_path = Path(model_dir) / ARTIFACT_NAME
        if not artifact_path.is_file():
            raise FileNotFoundError(f"Model artifact is missing: {artifact_path.name}")
        self.models: list[dict[str, object]] = []
        self.development_end = date.min
        self.k_factor = 20.0
        self.home_advantage = 65.0
        with np.load(artifact_path, allow_pickle=False) as archive:
            if int(archive["format_version"][0]) != 1:
                raise ValueError("Unsupported prediction model artifact version.")
            if tuple(int(seed) for seed in archive["seeds"]) != SEEDS:
                raise ValueError("Prediction model artifact has an unexpected seed list.")
            for seed in SEEDS:
                prefix = f"{seed}__"
                model: dict[str, object] = {
                    key: archive[prefix + key].astype(np.float32, copy=True)
                    for key in (
                        "base_mean",
                        "base_scale",
                        "elo_mean",
                        "elo_scale",
                    )
                }
                for key in (
                    "attention.position",
                    "attention.scorer.0.weight",
                    "attention.scorer.0.bias",
                    "attention.scorer.2.weight",
                    "attention.scorer.2.bias",
                    "net.0.weight",
                    "net.0.bias",
                    "net.3.weight",
                    "net.3.bias",
                    "net.5.weight",
                    "net.5.bias",
                ):
                    model[key] = archive[prefix + "weight__" + key].astype(
                        np.float32, copy=True
                    )
                model["hidden"] = int(archive[prefix + "hidden"][0])
                self.k_factor = float(archive[prefix + "k_factor"][0])
                self.home_advantage = float(archive[prefix + "home_advantage"][0])
                seasons = tuple(
                    str(value)
                    for field in ("training_seasons", "validation_seasons")
                    for value in archive[prefix + field]
                )
                if not seasons:
                    raise ValueError("Prediction model artifact has no development seasons.")
                self.development_end = max(
                    self.development_end,
                    *(date(int(season[:4]) + 1, 6, 30) for season in seasons),
                )
                self.models.append(model)

    @staticmethod
    def _linear(values: np.ndarray, weight: object, bias: object) -> np.ndarray:
        return values @ np.asarray(weight).T + np.asarray(bias)

    @classmethod
    def _model_probabilities(
        cls, model: dict[str, object], features: MatchFeatures
    ) -> np.ndarray:
        base = (features.base[None] - model["base_mean"]) / model["base_scale"]
        elo = (features.elo[None] - model["elo_mean"]) / model["elo_scale"]
        recent = features.recent[None]
        mask = features.recent_mask[None].astype(bool)

        attention_scores = np.tanh(
            cls._linear(
                recent,
                model["attention.scorer.0.weight"],
                model["attention.scorer.0.bias"],
            )
        )
        attention_scores = cls._linear(
            attention_scores,
            model["attention.scorer.2.weight"],
            model["attention.scorer.2.bias"],
        ).squeeze(-1)
        attention_scores = attention_scores + model["attention.position"]
        attention_scores = np.where(mask, attention_scores, -1e9)
        attention_scores -= attention_scores.max(axis=-1, keepdims=True)
        attention_weights = np.exp(attention_scores) * mask
        attention_weights /= np.maximum(
            attention_weights.sum(axis=-1, keepdims=True), 1.0e-8
        )
        attended = (attention_weights[..., None] * recent[..., :3]).sum(
            axis=-2
        ).reshape(1, -1)

        values = np.concatenate((base, elo, attended), axis=-1)
        values = np.maximum(
            cls._linear(values, model["net.0.weight"], model["net.0.bias"]), 0.0
        )
        values = np.maximum(
            cls._linear(values, model["net.3.weight"], model["net.3.bias"]), 0.0
        )
        logits = cls._linear(values, model["net.5.weight"], model["net.5.bias"])
        logits -= logits.max(axis=-1, keepdims=True)
        exp_logits = np.exp(logits)
        return exp_logits / exp_logits.sum(axis=-1, keepdims=True)

    def predict(self, features: MatchFeatures) -> tuple[float, float, float]:
        probabilities = np.mean(
            [self._model_probabilities(model, features)[0] for model in self.models],
            axis=0,
        )
        if not np.isfinite(probabilities).all() or not np.isclose(
            probabilities.sum(), 1.0, atol=1e-5
        ):
            raise RuntimeError("The model generated invalid probabilities.")
        return tuple(float(value) for value in probabilities)  # type: ignore[return-value]
