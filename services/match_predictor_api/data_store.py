"""Download, validate, and cache completed Premier League results."""

from __future__ import annotations

import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd
import requests

DATA_COLUMNS = ("Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG", "FTR")
LABELS = {"H", "D", "A"}
FIRST_SEASON_START = 2020
LAST_MODEL_SEASON_START = 2025
MAX_SOURCE_BYTES = 5 * 1024 * 1024
SOURCE_URL = "https://www.football-data.co.uk/mmz4281/{code}/E0.csv"


class DataUnavailableError(RuntimeError):
    """Raised when there is not enough validated data to make predictions."""


@dataclass(frozen=True)
class DataSnapshot:
    matches: pd.DataFrame
    teams: tuple[str, ...]
    latest_result_date: date
    refreshed_at: str
    stale: bool
    warning: str | None = None


def current_season_start(today: date | None = None) -> int:
    today = today or date.today()
    return today.year if today.month >= 7 else today.year - 1


def season_filename(start_year: int) -> str:
    return f"E0{start_year}{(start_year + 1) % 100:02d}.csv"


def season_code(start_year: int) -> str:
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def parse_csv_bytes(payload: bytes, season: str) -> tuple[pd.DataFrame, set[str]]:
    """Validate source rows while retaining names from scheduled fixtures."""
    try:
        raw = pd.read_csv(
            BytesIO(payload),
            usecols=lambda column: column in DATA_COLUMNS,
            low_memory=False,
            encoding="utf-8-sig",
        )
    except (UnicodeDecodeError, pd.errors.ParserError, ValueError) as error:
        raise ValueError(f"{season} source CSV could not be parsed") from error

    missing = [column for column in DATA_COLUMNS if column not in raw.columns]
    if missing:
        raise ValueError(f"{season} source CSV is missing columns: {missing}")

    frame = raw.loc[:, DATA_COLUMNS].copy()
    frame["Date"] = pd.to_datetime(
        frame["Date"], dayfirst=True, errors="coerce", format="mixed"
    )
    frame["HomeTeam"] = frame["HomeTeam"].astype("string").str.strip()
    frame["AwayTeam"] = frame["AwayTeam"].astype("string").str.strip()
    teams = set(frame["HomeTeam"].dropna()) | set(frame["AwayTeam"].dropna())
    if not teams:
        raise ValueError(f"{season} source CSV has no team names")
    frame["FTHG"] = pd.to_numeric(frame["FTHG"], errors="coerce")
    frame["FTAG"] = pd.to_numeric(frame["FTAG"], errors="coerce")
    frame["FTR"] = frame["FTR"].astype("string").str.strip().str.upper()

    complete = frame["FTHG"].notna() & frame["FTAG"].notna() & frame["FTR"].notna()
    incomplete = ~(frame["FTHG"].isna() & frame["FTAG"].isna() & frame["FTR"].isna())
    if (incomplete & ~complete).any():
        raise ValueError(f"{season} source CSV has partially completed match rows")
    frame = frame.loc[complete].copy()
    if frame["Date"].isna().any() or (~frame["FTR"].isin(LABELS)).any():
        raise ValueError(f"{season} source CSV has invalid dates or result labels")
    scores = frame[["FTHG", "FTAG"]].to_numpy(dtype=float)
    expected = np.where(
        scores[:, 0] > scores[:, 1], "H", np.where(scores[:, 0] == scores[:, 1], "D", "A")
    )
    if (
        (scores < 0).any()
        or (scores != np.floor(scores)).any()
        or (frame["HomeTeam"].isna() | frame["AwayTeam"].isna()).any()
        or (frame["HomeTeam"] == "").any()
        or (frame["AwayTeam"] == "").any()
        or (frame["HomeTeam"] == frame["AwayTeam"]).any()
        or not np.array_equal(expected, frame["FTR"].to_numpy())
    ):
        raise ValueError(f"{season} source CSV has inconsistent match rows")

    frame["FTHG"] = frame["FTHG"].astype(int)
    frame["FTAG"] = frame["FTAG"].astype(int)
    frame["season"] = season
    return frame, teams


class MatchDataStore:
    """Small persistent file cache with atomic refresh and stale-data fallback."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        ttl_seconds: int | None = None,
        request_get=requests.get,
    ) -> None:
        self.data_dir = Path(
            data_dir or os.getenv("MATCH_PREDICTOR_DATA_DIR", "/data/football-data")
        )
        self.ttl_seconds = ttl_seconds or int(
            os.getenv("MATCH_PREDICTOR_DATA_TTL_SECONDS", "43200")
        )
        self.request_get = request_get
        self._lock = threading.Lock()
        self._snapshot: DataSnapshot | None = None
        self._loaded_at = 0.0

    def snapshot(self, force_refresh: bool = False) -> DataSnapshot:
        now = time.monotonic()
        if not force_refresh and self._snapshot and now - self._loaded_at < self.ttl_seconds:
            return self._snapshot

        with self._lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self._snapshot
                and now - self._loaded_at < self.ttl_seconds
            ):
                return self._snapshot
            return self._refresh(now)

    def _refresh(self, now: float) -> DataSnapshot:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        wall_now = time.time()
        current_start = current_season_start()
        season_starts = list(range(FIRST_SEASON_START, max(LAST_MODEL_SEASON_START, current_start) + 1))
        required_starts = set(range(FIRST_SEASON_START, LAST_MODEL_SEASON_START + 1))
        stale = False
        warning = None

        for start_year in season_starts:
            path = self.data_dir / season_filename(start_year)
            required = start_year in required_starts
            if path.exists() and wall_now - path.stat().st_mtime < self.ttl_seconds:
                try:
                    parse_csv_bytes(path.read_bytes(), str(start_year))
                    continue
                except (OSError, ValueError):
                    # A recent but corrupt cache file should be repaired now.
                    pass
            try:
                response = self.request_get(
                    SOURCE_URL.format(code=season_code(start_year)),
                    timeout=(5, 25),
                )
                response.raise_for_status()
                payload = response.content
                if not payload or len(payload) > MAX_SOURCE_BYTES:
                    raise ValueError("source response is empty or too large")
                parsed, _ = parse_csv_bytes(payload, str(start_year))
                if required and parsed.empty:
                    raise ValueError("required season CSV has no completed matches")
                self._write_atomic(path, payload)
            except (requests.RequestException, OSError, ValueError) as error:
                if path.exists():
                    stale = True
                    warning = "The data source could not refresh; cached results are in use."
                    continue
                if required:
                    raise DataUnavailableError(
                        f"Historical match data for {start_year}-{start_year + 1} is unavailable."
                    ) from error

        frames: list[pd.DataFrame] = []
        teams: set[str] = set()
        missing = []
        for start_year in season_starts:
            path = self.data_dir / season_filename(start_year)
            required = start_year in required_starts
            if not path.exists():
                if required:
                    missing.append(path.name)
                continue
            try:
                frame, names = parse_csv_bytes(path.read_bytes(), str(start_year))
            except (OSError, ValueError) as error:
                raise DataUnavailableError(
                    f"Cached match data for {start_year}-{start_year + 1} is invalid."
                ) from error
            if required and frame.empty:
                missing.append(path.name)
                continue
            frames.append(frame)
            teams.update(names)
        if missing or not frames:
            raise DataUnavailableError(
                "Required historical match data is missing: " + ", ".join(missing)
            )

        matches = pd.concat(frames, ignore_index=True)
        if matches.duplicated(subset=["Date", "HomeTeam", "AwayTeam"]).any():
            raise DataUnavailableError("The downloaded match data contains duplicates.")
        matches = matches.sort_values(
            ["Date", "HomeTeam", "AwayTeam"], kind="stable"
        ).reset_index(drop=True)
        latest_file_mtime = max(
            (self.data_dir / season_filename(year)).stat().st_mtime
            for year in season_starts
            if (self.data_dir / season_filename(year)).exists()
        )
        snapshot = DataSnapshot(
            matches=matches,
            teams=tuple(sorted(teams)),
            latest_result_date=matches["Date"].max().date(),
            refreshed_at=pd.Timestamp(latest_file_mtime, unit="s", tz="UTC").isoformat(),
            stale=stale,
            warning=warning,
        )
        self._snapshot = snapshot
        self._loaded_at = now
        return snapshot

    @staticmethod
    def _write_atomic(path: Path, payload: bytes) -> None:
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_path, 0o600)
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)
