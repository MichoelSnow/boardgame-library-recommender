"""Generate a resumable top-10 similar-game artifact for dialog recommendations."""

import argparse
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import sparse

from backend.app.recommender import (
    HYBRID_SCORING_CONFIG,
    _compute_embedding_similarity_scores,
    _compute_hybrid_scores,
)

try:
    from ..common.logging_utils import configure_stage_logging
except ImportError:
    from data_pipeline.src.common.logging_utils import configure_stage_logging


logger = logging.getLogger(__name__)

TOP_K = 10
COLLABORATIVE_CANDIDATE_COUNT = 50
ARTIFACT_FORMAT_VERSION = 2
ALGORITHM_VERSION = 2


def resolve_embeddings_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "backend" / "database"


def resolve_processed_root() -> Path:
    return Path(__file__).resolve().parents[3] / "data" / "transform" / "processed"


def _latest_pair(
    directory: Path,
    embedding_prefix: str,
    mapping_prefix: str,
    run_id: str | None = None,
) -> tuple[Path, Path]:
    if run_id is not None:
        embedding_path = directory / f"{embedding_prefix}_{run_id}.npz"
        mapping_path = directory / f"{mapping_prefix}_{run_id}.json"
        if not embedding_path.is_file() or not mapping_path.is_file():
            raise FileNotFoundError(
                f"Missing matched {embedding_prefix}/{mapping_prefix} artifacts "
                f"for run {run_id} in {directory}"
            )
        return embedding_path, mapping_path

    mappings = {
        path.stem.removeprefix(f"{mapping_prefix}_"): path
        for path in directory.glob(f"{mapping_prefix}_*.json")
    }
    pairs: list[tuple[int, Path, Path]] = []
    for embedding_path in directory.glob(f"{embedding_prefix}_*.npz"):
        timestamp = embedding_path.stem.removeprefix(f"{embedding_prefix}_")
        mapping_path = mappings.get(timestamp)
        if mapping_path is not None and timestamp.isdigit():
            pairs.append((int(timestamp), embedding_path, mapping_path))
    if not pairs:
        raise FileNotFoundError(
            f"No matched {embedding_prefix}/{mapping_prefix} artifacts in {directory}"
        )
    _, embedding_path, mapping_path = max(pairs, key=lambda item: item[0])
    return embedding_path, mapping_path


def _load_mapping(path: Path) -> tuple[dict[int, int], dict[int, int]]:
    with path.open(encoding="utf-8") as handle:
        reverse = {
            int(index): int(game_id) for index, game_id in json.load(handle).items()
        }
    return {game_id: index for index, game_id in reverse.items()}, reverse


def _load_game_mapping(path: Path) -> dict[int, int]:
    """Load only the game-ID-to-row mapping from a reverse mapping file."""
    with path.open(encoding="utf-8") as handle:
        reverse = json.load(handle)
    return {int(game_id): int(index) for index, game_id in reverse.items()}


def _load_game_rows(path: Path) -> dict[int, dict[str, Any]]:
    required = {"id", "bayesaverage", "average", "numratings"}
    frame = pd.read_csv(
        path,
        sep="|",
        escapechar="\\",
        low_memory=False,
        usecols=lambda column: column in required,
    )
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"Processed game data is missing columns: {sorted(missing)}")
    frame = frame[["id", "bayesaverage", "average", "numratings"]]

    rows: dict[int, dict[str, Any]] = {}
    for row in frame.itertuples(index=False, name=None):
        game_id, bayes_average, average, num_ratings = row
        if pd.isna(game_id):
            continue
        rows[int(game_id)] = {
            "bayes_average": None if pd.isna(bayes_average) else float(bayes_average),
            "average": None if pd.isna(average) else float(average),
            "num_ratings": None if pd.isna(num_ratings) else int(num_ratings),
        }
    return rows


def _top_collaborative_candidates(
    scores: sparse.csr_matrix,
    score_row_index: int,
    source_index: int,
    reverse_mapping: dict[int, int],
) -> list[tuple[int, float]]:
    score_row = scores.getrow(score_row_index)
    positive_mask = (score_row.data > 0.0) & (score_row.indices != source_index)
    candidate_indices = score_row.indices[positive_mask]
    candidate_scores = score_row.data[positive_mask]

    if candidate_scores.size > COLLABORATIVE_CANDIDATE_COUNT:
        selected = np.argpartition(candidate_scores, -COLLABORATIVE_CANDIDATE_COUNT)[
            -COLLABORATIVE_CANDIDATE_COUNT:
        ]
        candidate_indices = candidate_indices[selected]
        candidate_scores = candidate_scores[selected]

    order = np.argsort(candidate_scores)[::-1]
    return [
        (
            reverse_mapping[int(candidate_indices[index])],
            float(candidate_scores[index]),
        )
        for index in order
    ]


def _file_signature(path: Path) -> dict[str, int | str]:
    stat = path.stat()
    return {
        "name": path.name,
        "size_bytes": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    if path.exists():
        with path.open(encoding="utf-8") as handle:
            existing = json.load(handle)
        if existing != manifest:
            raise ValueError(
                f"Batch directory {path.parent} belongs to different inputs or settings. "
                "Choose another output directory or remove that batch directory."
            )
        return

    if any(path.parent.glob("batch_*.json")):
        raise ValueError(
            f"Batch files exist without a manifest in {path.parent}; "
            "refusing to reuse them."
        )
    _atomic_write_json(path, manifest)


def _batch_path(batch_dir: Path, batch_index: int) -> Path:
    return batch_dir / f"batch_{batch_index:06d}.json"


def _write_batch(
    batch_path: Path,
    *,
    batch_index: int,
    start: int,
    source_game_ids: list[int],
    recommendations: dict[str, list[int]],
) -> None:
    _atomic_write_json(
        batch_path,
        {
            "format_version": ARTIFACT_FORMAT_VERSION,
            "batch_index": batch_index,
            "start": start,
            "source_game_ids": source_game_ids,
            "recommendations": recommendations,
        },
    )


def _load_completed_batch(
    batch_path: Path,
    *,
    batch_index: int,
    start: int,
    source_game_ids: list[int],
) -> dict[str, list[int]]:
    with batch_path.open(encoding="utf-8") as handle:
        batch = json.load(handle)
    if (
        batch.get("format_version") != ARTIFACT_FORMAT_VERSION
        or batch.get("batch_index") != batch_index
        or batch.get("start") != start
        or batch.get("source_game_ids") != source_game_ids
        or set(batch.get("recommendations", {}))
        != {str(game_id) for game_id in source_game_ids}
    ):
        raise ValueError(
            f"Completed batch has invalid or incomplete data: {batch_path}"
        )
    return batch["recommendations"]


def _recommend_for_source(
    *,
    source_game_id: int,
    score_row_index: int,
    source_index: int,
    collaborative_scores: sparse.csr_matrix,
    reverse_mapping: dict[int, int],
    content: sparse.csr_matrix,
    content_mapping: dict[int, int],
    game_rows: dict[int, dict[str, Any]],
) -> list[int]:
    candidates = _top_collaborative_candidates(
        collaborative_scores,
        score_row_index,
        source_index,
        reverse_mapping,
    )
    candidates = [
        (game_id, score) for game_id, score in candidates if game_id in game_rows
    ]
    if not candidates:
        return []

    candidate_ids = [game_id for game_id, _ in candidates]
    content_scores = _compute_embedding_similarity_scores(
        embeddings=content,
        game_mapping=content_mapping,
        source_game_ids=[source_game_id],
        candidate_ids=candidate_ids,
    )
    hybrid_scores = _compute_hybrid_scores(
        recommended_games_with_scores=candidates,
        game_map={game_id: game_rows[game_id] for game_id in candidate_ids},
        content_scores_by_game_id=content_scores,
        config=HYBRID_SCORING_CONFIG,
    )
    ranked = sorted(hybrid_scores.items(), key=lambda item: item[1], reverse=True)
    return [int(game_id) for game_id, _ in ranked[:TOP_K]]


def _write_final_artifact(
    output_path: Path,
    *,
    batch_dir: Path,
    batch_count: int,
    expected_game_count: int,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    written_count = 0
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            temporary_path = Path(output.name)
            output.write("{")
            first_record = True
            for batch_index in range(batch_count):
                batch_path = _batch_path(batch_dir, batch_index)
                with batch_path.open(encoding="utf-8") as handle:
                    batch = json.load(handle)
                for game_id, recommendations in batch["recommendations"].items():
                    if not first_record:
                        output.write(",")
                    json.dump(game_id, output)
                    output.write(":")
                    json.dump(
                        recommendations,
                        output,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
                    first_record = False
                    written_count += 1
            output.write("}\n")

        if written_count != expected_game_count:
            raise ValueError(
                f"Combined {written_count} game lists; expected {expected_game_count}."
            )
        os.replace(temporary_path, output_path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate the top 10 hybrid similar-game recommendations per game."
    )
    parser.add_argument("--processed-root", type=Path, default=resolve_processed_root())
    parser.add_argument(
        "--timestamp",
        "--run-id",
        dest="timestamp",
        default=None,
        help=(
            "Processed run ID/directory name; defaults to the latest "
            "processed directory."
        ),
    )
    parser.add_argument("--embeddings-dir", type=Path, default=resolve_embeddings_dir())
    parser.add_argument("--output-dir", type=Path, default=resolve_embeddings_dir())
    parser.add_argument(
        "--batch-size",
        type=int,
        default=4096,
        help="Number of source games scored and saved per batch.",
    )
    return parser.parse_args()


def _run(args: argparse.Namespace) -> int:
    if args.batch_size < 1:
        raise ValueError("--batch-size must be at least 1")

    timestamp = args.timestamp
    if timestamp is None:
        candidates = [
            path.name
            for path in args.processed_root.iterdir()
            if path.is_dir() and path.name.isdigit()
        ]
        if not candidates:
            raise FileNotFoundError(
                f"No timestamped processed directories in {args.processed_root}"
            )
        timestamp = max(candidates, key=int)
    requested_run_id = timestamp

    processed_dir = args.processed_root / timestamp
    game_data_path = processed_dir / f"processed_games_data_{timestamp}.csv"
    if not game_data_path.is_file():
        raise FileNotFoundError(f"Processed game data not found: {game_data_path}")

    collaborative_path, collaborative_mapping_path = _latest_pair(
        args.embeddings_dir,
        "game_embeddings",
        "reverse_mappings",
        requested_run_id,
    )
    content_path, content_mapping_path = _latest_pair(
        args.embeddings_dir,
        "content_embeddings",
        "content_reverse_mappings",
        requested_run_id,
    )
    input_paths = [
        game_data_path,
        collaborative_path,
        collaborative_mapping_path,
        content_path,
        content_mapping_path,
    ]
    collaborative = sparse.load_npz(collaborative_path).tocsr()
    content = sparse.load_npz(content_path).tocsr()
    collaborative_mapping, collaborative_reverse = _load_mapping(
        collaborative_mapping_path
    )
    content_mapping = _load_game_mapping(content_mapping_path)
    game_rows = _load_game_rows(game_data_path)

    if collaborative.shape[0] != len(collaborative_reverse):
        raise ValueError("Collaborative embedding rows do not match their mapping")
    if content.shape[0] != len(content_mapping):
        raise ValueError("Content embedding rows do not match their mapping")

    source_game_ids = sorted(game_rows)
    batch_count = (len(source_game_ids) + args.batch_size - 1) // args.batch_size
    output_path = args.output_dir / f"similar_games_{timestamp}.json"
    batch_dir = args.output_dir / f"similar_games_{timestamp}.batches"
    batch_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = batch_dir / "manifest.json"
    manifest = {
        "format_version": ARTIFACT_FORMAT_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "processed_timestamp": timestamp,
        "run_id": timestamp,
        "batch_size": args.batch_size,
        "game_count": len(source_game_ids),
        "top_k": TOP_K,
        "collaborative_candidate_count": COLLABORATIVE_CANDIDATE_COUNT,
        "weights": {
            "collaborative": HYBRID_SCORING_CONFIG.collaborative_weight,
            "content": HYBRID_SCORING_CONFIG.content_weight,
            "quality": HYBRID_SCORING_CONFIG.quality_weight,
        },
        "inputs": [_file_signature(path) for path in input_paths],
    }
    _write_manifest(manifest_path, manifest)

    existing_batches = 0
    for batch_index in range(batch_count):
        start = batch_index * args.batch_size
        batch_ids = source_game_ids[start : start + args.batch_size]
        batch_path = _batch_path(batch_dir, batch_index)
        if batch_path.exists():
            _load_completed_batch(
                batch_path,
                batch_index=batch_index,
                start=start,
                source_game_ids=batch_ids,
            )
            existing_batches += 1

    logger.info(
        "Starting similar-game generation: games=%d batch_size=%d batches=%d "
        "completed_batches=%d output=%s",
        len(source_game_ids),
        args.batch_size,
        batch_count,
        existing_batches,
        output_path,
    )
    logger.info(
        "Inputs: collaborative=%s content=%s processed=%s",
        collaborative_path.name,
        content_path.name,
        game_data_path,
    )

    started = time.perf_counter()
    for batch_index in range(batch_count):
        start = batch_index * args.batch_size
        batch_ids = source_game_ids[start : start + args.batch_size]
        batch_path = _batch_path(batch_dir, batch_index)
        if batch_path.exists():
            logger.info(
                "Skipping completed batch %d/%d (%d source games)",
                batch_index + 1,
                batch_count,
                len(batch_ids),
            )
            continue

        batch_started = time.perf_counter()
        source_pairs = [
            (game_id, collaborative_mapping[game_id])
            for game_id in batch_ids
            if game_id in collaborative_mapping
        ]
        batch_recommendations: dict[str, list[int]] = {
            str(game_id): [] for game_id in batch_ids
        }

        if source_pairs:
            source_indices = [source_index for _, source_index in source_pairs]
            collaborative_scores = (
                collaborative[source_indices] @ collaborative.T
            ).tocsr()
            collaborative_scores.eliminate_zeros()
            for row_index, (source_game_id, source_index) in enumerate(source_pairs):
                recommendations = _recommend_for_source(
                    source_game_id=source_game_id,
                    score_row_index=row_index,
                    source_index=source_index,
                    collaborative_scores=collaborative_scores,
                    reverse_mapping=collaborative_reverse,
                    content=content,
                    content_mapping=content_mapping,
                    game_rows=game_rows,
                )
                batch_recommendations[str(source_game_id)] = recommendations

        _write_batch(
            batch_path,
            batch_index=batch_index,
            start=start,
            source_game_ids=batch_ids,
            recommendations=batch_recommendations,
        )
        logger.info(
            "Completed batch %d/%d: source_games=%d elapsed_seconds=%.1f path=%s",
            batch_index + 1,
            batch_count,
            len(batch_ids),
            time.perf_counter() - batch_started,
            batch_path,
        )

    logger.info("Combining %d completed batch files", batch_count)
    _write_final_artifact(
        output_path,
        batch_dir=batch_dir,
        batch_count=batch_count,
        expected_game_count=len(source_game_ids),
    )
    logger.info(
        "Published similar-game artifact: path=%s size_bytes=%d "
        "games=%d total_elapsed_seconds=%.1f",
        output_path,
        output_path.stat().st_size,
        len(source_game_ids),
        time.perf_counter() - started,
    )
    return 0


def main() -> int:
    configure_stage_logging(logger, "similar_games.log")
    try:
        return _run(parse_args())
    except KeyboardInterrupt:
        logger.warning(
            "Similar-game generation interrupted; completed batches are available "
            "for resume."
        )
        raise
    except Exception:
        logger.exception("Similar-game artifact generation failed")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
