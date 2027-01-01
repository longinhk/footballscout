FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    MATCH_PREDICTOR_DATA_DIR=/data/football-data

WORKDIR /app

COPY services/match_predictor_api/requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir -r /app/requirements.txt \
    && useradd --create-home --uid 10001 predictor \
    && mkdir -p /data/football-data \
    && chown -R predictor:predictor /data/football-data

COPY services/match_predictor_api /app/services/match_predictor_api
RUN chown -R predictor:predictor /app

USER 10001:10001
EXPOSE 8000

CMD ["python", "-m", "uvicorn", "services.match_predictor_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
