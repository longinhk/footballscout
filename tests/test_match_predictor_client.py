from datetime import date
from unittest import TestCase
from unittest.mock import Mock, patch

from match_predictor_client import (
    PredictorSettings,
    fetch_teams,
    predict_match,
    predictor_settings,
)


class PredictorClientTests(TestCase):
    def test_settings_can_be_loaded_from_server_secrets(self):
        settings = predictor_settings(
            {},
            {
                "MATCH_PREDICTOR_URL": "https://predict.example/",
                "MATCH_PREDICTOR_API_TOKEN": "private-token",
            },
        )

        self.assertEqual(
            settings, PredictorSettings("https://predict.example", "private-token")
        )

    def test_missing_url_or_token_disables_prediction_service(self):
        self.assertIsNone(predictor_settings({}, {"MATCH_PREDICTOR_URL": "https://x"}))

    @patch("match_predictor_client.requests.get")
    def test_team_request_uses_bearer_auth_and_validates_shape(self, get):
        response = Mock()
        response.json.return_value = {"teams": ["Arsenal"]}
        get.return_value = response
        settings = PredictorSettings("https://predict.example", "secret")

        payload = fetch_teams(settings)

        self.assertEqual(payload["teams"], ["Arsenal"])
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(get.call_args.kwargs["timeout"], (4, 20))

    @patch("match_predictor_client.requests.post")
    def test_prediction_payload_uses_selected_fixture(self, post):
        response = Mock()
        response.json.return_value = {
            "probabilities": {"home_win": 0.5, "draw": 0.3, "away_win": 0.2}
        }
        post.return_value = response
        settings = PredictorSettings("https://predict.example", "secret")

        predict_match(settings, "Arsenal", "Chelsea", date(2026, 8, 15))

        self.assertEqual(
            post.call_args.kwargs["json"],
            {"home": "Arsenal", "away": "Chelsea", "match_date": "2026-08-15"},
        )
