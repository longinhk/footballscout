# Match prediction service

This folder is a separately deployable API. Footy-Scout sends the selected
home team, away team and date to this service; the service owns a private,
persistent cache of match results and returns three probabilities. Match CSVs
are fetched from Football-Data.co.uk at runtime and are not committed to either
the app or service repository.

The service uses only completed match outcomes for model features. Scheduled
fixtures can contribute team names but never scores. Results are refreshed at
most every 12 hours by default, validated, and written atomically. If a refresh
fails, already cached data may be served with a stale-data warning. Mount a
persistent volume at `/data/football-data` if the deployment platform supports
one.

The live service uses a 23 KB NumPy weight bundle, so it does not install
PyTorch or require a GPU. The optional checkpoint exporter is the only code
that needs PyTorch.

## Run locally

From the repository root, use Python 3.12 and install the separate service
dependencies:

```sh
python -m venv .venv-predictor
source .venv-predictor/bin/activate
python -m pip install -r services/match_predictor_api/requirements-dev.txt
export MATCH_PREDICTOR_API_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m uvicorn services.match_predictor_api.main:app --reload
```

The first protected request downloads the required historical seasons. Check
`http://localhost:8000/healthz`; the interactive schema is at
`http://localhost:8000/docs`. The health route is public, while `/v1/teams` and
`/v1/predict` require the bearer token.

## Container deployment

Build from the repository root so Docker can copy the service and bundled model
artifact:

```sh
docker build -f services/match_predictor_api/Dockerfile -t footy-match-predictor .
docker volume create footy-match-data
docker run --rm -p 8000:8000 \
  -e MATCH_PREDICTOR_API_TOKEN="replace-with-a-long-random-secret" \
  -v footy-match-data:/data/football-data \
  footy-match-predictor
```

Set the same token in the Footy-Scout server as `MATCH_PREDICTOR_API_TOKEN`,
and set `MATCH_PREDICTOR_URL` to the deployed API's HTTPS origin. These are
server-side environment variables or Streamlit secrets; visitors never enter
the token. Do not expose it in a browser, commit it, or place it in a public
URL. Use your hosting provider's secret manager and HTTPS endpoint.

The shared token prevents unauthenticated direct requests, but it is not a
per-user quota system. A public app can still use the service token through its
server-side proxy, so enable host-level request limits/monitoring before
expecting substantial traffic.

## API contract

`GET /healthz` returns service/authentication status. Authenticated
`GET /v1/teams` returns accepted team names and the latest completed result
date. Authenticated `POST /v1/predict` accepts:

```json
{"home":"Arsenal","away":"Leeds","match_date":"2026-08-15"}
```

The response contains home-win, draw and away-win probabilities, the source
data freshness, model name and limitation text. The model is experimental: the
provided secondary evaluation reported 49.5% accuracy and 0% draw recall on
2025–26. It must not be presented as a betting tip or a proven forecast.

## Model and data provenance

The `combined_ensemble.npz` file is a NumPy export of the three combined-model
checkpoints supplied in the repository owner's project folder. The archive is
loaded with pickle disabled. This service reimplements their inference
architecture and pre-match feature calculations; it does not retrain them.
The prediction UI reports the recorded evaluation limitation. Historical and
current results are fetched from
[Football-Data.co.uk](https://www.football-data.co.uk/englandm.php), retained
only in the configured service cache, and refreshed independently of app
deployments.

To regenerate the checked-in weight bundle from the supplied checkpoints,
install the opt-in exporter dependencies and run:

```sh
python -m pip install -r services/match_predictor_api/requirements-export.txt
python services/match_predictor_api/tools/export_checkpoints.py \
  /path/to/COMP3057_Football_Improved/models \
  services/match_predictor_api/models/combined_ensemble.npz
```

This conversion dependency is for maintainers only and is not installed in the
container or needed to serve predictions.
