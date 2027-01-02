"""Convert the supplied PyTorch checkpoints to a safe, compact NumPy bundle."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

import numpy as np
import torch

SEEDS = (42, 123, 2026)


def export_checkpoints(source_dir: Path, output_path: Path) -> None:
    arrays: dict[str, np.ndarray] = {
        "format_version": np.asarray([1], dtype=np.int32),
        "seeds": np.asarray(SEEDS, dtype=np.int32),
    }
    for seed in SEEDS:
        checkpoint_path = source_dir / f"combined_{seed}.pt"
        saved = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
        if saved.get("variant") != "combined" or saved.get("label_order") != ["H", "D", "A"]:
            raise ValueError(f"Unsupported checkpoint format: {checkpoint_path.name}")
        prefix = f"{seed}__"
        for key in ("base_mean", "base_scale", "elo_mean", "elo_scale"):
            arrays[prefix + key] = np.asarray(saved[key], dtype=np.float32)
        for key, value in saved["state_dict"].items():
            arrays[prefix + "weight__" + key] = (
                value.detach().cpu().numpy().astype(np.float32, copy=False)
            )
        config = saved["config"]
        arrays[prefix + "hidden"] = np.asarray([config["hidden"]], dtype=np.int32)
        arrays[prefix + "dropout"] = np.asarray([config["dropout"]], dtype=np.float32)
        arrays[prefix + "k_factor"] = np.asarray([config["k_factor"]], dtype=np.float32)
        arrays[prefix + "home_advantage"] = np.asarray(
            [config["elo_home_advantage"]], dtype=np.float32
        )
        arrays[prefix + "training_seasons"] = np.asarray(
            saved["training_seasons"], dtype="U7"
        )
        arrays[prefix + "validation_seasons"] = np.asarray(
            saved["validation_seasons"], dtype="U7"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{output_path.name}.", suffix=".tmp", dir=output_path.parent,
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            np.savez_compressed(stream, **arrays)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, output_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_dir", type=Path, help="Folder with combined_{seed}.pt files")
    parser.add_argument("output_path", type=Path, help="Path for combined_ensemble.npz")
    args = parser.parse_args()
    export_checkpoints(args.source_dir, args.output_path)


if __name__ == "__main__":
    main()
