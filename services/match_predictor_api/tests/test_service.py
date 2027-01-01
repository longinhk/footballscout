from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import requests
from fastapi.testclient import TestClient

from services.match_predictor_api.data_store import (
    DataSnapshot,
    MatchDataStore,
    parse_csv_bytes,
    season_code,
    season_filename,
)
from services.match_predictor_api.inference import (
    EnsemblePredictor,
    MatchFeatures,
    asof_features,
)
from services.match_predictor_api.main import create_app


def sample_csv() -> bytes:
    return (
        b"Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n"
        b"01/08/20,Arsenal,Chelsea,2,1,H\n"
        b"15/08/26,Arsenal,Burnley,,,\n"
    )


def sample_snapshot() -> DataSnapshot:
    matches = pd.DataFrame(
        [
            {
                "Date": pd.Timestamp("2025-08-01"),
                "HomeTeam": "Arsenal",
                "AwayTeam": "Chelsea",
                "FTHG": 2,
                "FTAG": 1,
                "FTR": "H",
                "season": "2025-26",
            }
        ]
    )
    return DataSnapshot(
        matches=matches,
        teams=("Arsenal", "Burnley", "Chelsea"),
        latest_result_date=date(2026, 5, 24),
        refreshed_at="2026-05-25T00:00:00+00:00",
        stale=False,
    )


class FakeStore:
    def snapshot(self):
        return sample_snapshot()


class FakePredictor:
    development_end = date(2025, 6, 30)
    k_factor = 60.0
    home_advantage = 65.0

    def predict(self, features):
        self.last_features = features
        return (0.52, 0.26, 0.22)


class DataParsingTests(unittest.TestCase):
    def test_scheduled_fixture_adds_a_team_without_becoming_a_result(self):
        matches, teams = parse_csv_bytes(sample_csv(), "2020-21")

        self.assertEqual(len(matches), 1)
        self.assertEqual(teams, {"Arsenal", "Chelsea", "Burnley"})
        self.assertEqual(matches.iloc[0]["FTR"], "H")

    def test_scheduled_only_file_can_supply_future_team_names(self):
        payload = b"Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n01/08/26,Burnley,Leeds,,,\n"

        matches, teams = parse_csv_bytes(payload, "2026-27")

        self.assertTrue(matches.empty)
        self.assertEqual(teams, {"Burnley", "Leeds"})

    def test_inconsistent_full_time_result_is_rejected(self):
        payload = b"Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n01/08/20,A,B,0,2,H\n"

        with self.assertRaisesRegex(ValueError, "inconsistent"):
            parse_csv_bytes(payload, "2020-21")

    def test_season_file_and_source_codes_are_stable(self):
        self.assertEqual(season_filename(2025), "E0202526.csv")
        self.assertEqual(season_code(2025), "2526")

    def test_store_downloads_and_atomically_keeps_required_seasons_outside_repo(self):
        response = Mock()
        response.raise_for_status.return_value = None

        def fake_get(url, timeout):
            code = url.split("/")[-2]
            response.content = (
                "Date,HomeTeam,AwayTeam,FTHG,FTAG,FTR\n"
                f"01/08/{code[-2:]},Home {code},Away {code},1,0,H\n"
            ).encode()
            return response

        with tempfile.TemporaryDirectory() as directory:
            store = MatchDataStore(directory, ttl_seconds=600, request_get=fake_get)
            with patch(
                "services.match_predictor_api.data_store.current_season_start",
                return_value=2025,
            ):
                snapshot = store.snapshot()

            self.assertEqual(len(snapshot.matches), 6)
            self.assertIn("Home 2526", snapshot.teams)
            self.assertTrue((Path(directory) / "E0202526.csv").exists())
            self.assertFalse(snapshot.stale)

            def unavailable_get(url, timeout):
                raise requests.ConnectionError("source unavailable")

            store.request_get = unavailable_get
            with patch(
                "services.match_predictor_api.data_store.time.time",
                return_value=10_000_000_000,
            ):
                stale_snapshot = store.snapshot(force_refresh=True)

            self.assertTrue(stale_snapshot.stale)
            self.assertIsNotNone(stale_snapshot.warning)
            self.assertEqual(stale_snapshot.latest_result_date, snapshot.latest_result_date)


class FeatureTests(unittest.TestCase):
    def test_features_exclude_matches_on_the_requested_date(self):
        snapshot = sample_snapshot()
        same_day = snapshot.matches.iloc[0].copy()
        same_day["Date"] = pd.Timestamp("2026-08-15")
        same_day["HomeTeam"] = "Arsenal"
        same_day["AwayTeam"] = "Burnley"
        matches = pd.concat([snapshot.matches, same_day.to_frame().T], ignore_index=True)

        features = asof_features(
            matches,
            "Burnley",
            "Arsenal",
            date(2026, 8, 15),
            60.0,
            65.0,
            known_teams=snapshot.teams,
        )

        self.assertEqual(features.base.shape, (16,))
        self.assertEqual(features.elo.shape, (6,))
        self.assertEqual(float(features.base[0]), 0.0)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.predictor = FakePredictor()
        self.client = TestClient(create_app(self.store, self.predictor))

    def test_health_is_public_and_reports_auth_setup(self):
        with patch.dict("os.environ", {"MATCH_PREDICTOR_API_TOKEN": "secret"}):
            response = self.client.get("/healthz")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["authentication_configured"])

    def test_prediction_routes_require_the_shared_token(self):
        with patch.dict("os.environ", {"MATCH_PREDICTOR_API_TOKEN": "secret"}):
            response = self.client.get("/v1/teams")

        self.assertEqual(response.status_code, 401)

    def test_unconfigured_token_fails_closed(self):
        with patch.dict("os.environ", {}, clear=True):
            response = self.client.get("/v1/teams")

        self.assertEqual(response.status_code, 503)

    def test_prediction_returns_probabilities_and_accepts_new_scheduled_team(self):
        with patch.dict("os.environ", {"MATCH_PREDICTOR_API_TOKEN": "secret"}):
            response = self.client.post(
                "/v1/predict",
                headers={"Authorization": "Bearer secret"},
                json={
                    "home": "Burnley",
                    "away": "Arsenal",
                    "match_date": "2026-08-15",
                },
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            set(payload["probabilities"]), {"home_win", "draw", "away_win"}
        )
        self.assertAlmostEqual(sum(payload["probabilities"].values()), 1.0, places=5)
        self.assertEqual(payload["latest_result_date"], "2026-05-24")

    def test_same_team_is_rejected(self):
        with patch.dict("os.environ", {"MATCH_PREDICTOR_API_TOKEN": "secret"}):
            response = self.client.post(
                "/v1/predict",
                headers={"Authorization": "Bearer secret"},
                json={
                    "home": "Arsenal",
                    "away": "Arsenal",
                    "match_date": "2026-08-15",
                },
            )

        self.assertEqual(response.status_code, 422)

    def test_non_text_team_name_is_a_validation_error(self):
        with patch.dict("os.environ", {"MATCH_PREDICTOR_API_TOKEN": "secret"}):
            response = self.client.post(
                "/v1/predict",
                headers={"Authorization": "Bearer secret"},
                json={"home": 123, "away": "Chelsea", "match_date": "2026-08-15"},
            )

        self.assertEqual(response.status_code, 422)


class ModelArtifactTests(unittest.TestCase):
    def test_all_bundled_checkpoints_load_and_return_normalized_probabilities(self):
        model_dir = Path(__file__).resolve().parents[1] / "models"
        model = EnsemblePredictor(model_dir)
        features = MatchFeatures(
            base=pd.Series([0.0] * 16, dtype="float32").to_numpy(),
            elo=pd.Series([0.0] * 6, dtype="float32").to_numpy(),
            recent=pd.Series([0.0] * 50, dtype="float32").to_numpy().reshape(2, 5, 5),
            recent_mask=pd.Series([0.0] * 10, dtype="float32").to_numpy().reshape(2, 5),
        )

        probabilities = model.predict(features)

        self.assertEqual(len(probabilities), 3)
        self.assertAlmostEqual(sum(probabilities), 1.0, places=5)
        self.assertTrue(all(0.0 <= probability <= 1.0 for probability in probabilities))


if __name__ == "__main__":
    unittest.main()
