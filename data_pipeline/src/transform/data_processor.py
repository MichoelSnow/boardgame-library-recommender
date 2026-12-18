"""
Data Processor for Board Game Recommender

This script processes the outputs from the crawler and formats them for import into the backend database.
It combines board game rankings and detailed game data into a format that matches the backend models.
"""

import pandas as pd
from pathlib import Path
from typing import List
import logging
import time
import csv
import argparse
import json
import os
import uuid
from collections.abc import Iterator

import duckdb

try:
    from ..common.logging_utils import build_log_handlers
except ImportError:
    from data_pipeline.src.common.logging_utils import build_log_handlers

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=build_log_handlers("data_processor.log"),
)
logger = logging.getLogger(__name__)

# Resolve project root from `data_pipeline/src/transform`.
SCRIPT_DIR = Path(__file__).parent
PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _write_csv(
    dataframe: pd.DataFrame, output_path: str | Path, *, append: bool = False
) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path_exists = path.exists()
    dataframe.to_csv(
        path,
        mode="a" if append else "w",
        header=not append or not path_exists,
        index=False,
        sep="|",
        escapechar="\\",
        quoting=csv.QUOTE_NONE,
    )


def save_basic_info(
    df_merged: pd.DataFrame,
    output_file_base: str,
    timestamp: int,
    *,
    append: bool = False,
) -> None:
    """
    Save the basic info for the games to a csv file.
    Args:
        df_merged (pd.DataFrame): The dataframe to save
        output_file_base (str): The base path to save the file
        timestamp (int): The timestamp to use for the file name
    """
    int_cols = [
        "yearpublished",
        "rank",
        "usersrated",
        "is_expansion",
        "abstracts_rank",
        "cgs_rank",
        "childrensgames_rank",
        "familygames_rank",
        "partygames_rank",
        "strategygames_rank",
        "thematic_rank",
        "wargames_rank",
        "minplayers",
        "maxplayers",
        "playingtime",
        "minplaytime",
        "maxplaytime",
        "minage",
        "owned",
        "trading",
        "wanting",
        "wishing",
        "numcomments",
        "numweights",
        "numratings",
        "avg_box_volume",
    ]

    float_cols = [
        "bayesaverage",
        "average",
        "stddev",
        "median",
        "averageweight",
    ]

    str_cols = [
        "name",
        "thumbnail",
        "image",
        "description",
    ]

    # Games with rank 0 should be nan
    df_merged.loc[df_merged["rank"] == 0, "rank"] = pd.NA

    # Convert columns to nullable integers
    for col in int_cols:
        if col not in df_merged.columns:
            df_merged[col] = pd.NA

        df_merged[col] = pd.to_numeric(df_merged[col], errors="raise").astype("Int64")

    # Convert columns to float
    for col in float_cols:
        if col not in df_merged.columns:
            df_merged[col] = pd.NA
        df_merged[col] = df_merged[col].fillna(value=pd.NA).astype(pd.Float64Dtype())

    for col in str_cols:
        if col not in df_merged.columns:
            df_merged[col] = pd.NA

    # Save the int, float, and str columns to csv
    output_file_data = f"{output_file_base}_data_{timestamp}.csv"
    _write_csv(
        df_merged[["id"] + str_cols + int_cols + float_cols],
        output_file_data,
        append=append,
    )
    logger.info(
        f"Successfully saved basic info for {len(df_merged)} games to {output_file_data}"
    )


def add_avg_box_volume(df_merged: pd.DataFrame) -> pd.DataFrame:
    """
    Compute avg_box_volume from English versions and attach to merged game rows.

    avg_box_volume = round(avg(length * width * depth)) across English versions.
    """
    if "versions" not in df_merged.columns:
        df_merged["avg_box_volume"] = pd.NA
        return df_merged

    volume_rows: list[dict[str, float | int]] = []
    for game_id, versions in zip(df_merged["id"], df_merged["versions"], strict=False):
        if not isinstance(versions, list):
            continue
        for version in versions:
            if not isinstance(version, dict):
                continue
            language = str(version.get("language", "")).strip().lower()
            if language != "english":
                continue
            length = pd.to_numeric(version.get("length"), errors="coerce")
            width = pd.to_numeric(version.get("width"), errors="coerce")
            depth = pd.to_numeric(version.get("depth"), errors="coerce")
            if pd.isna(length) or pd.isna(width) or pd.isna(depth):
                continue
            volume_rows.append(
                {"id": int(game_id), "volume": float(length * width * depth)}
            )

    if not volume_rows:
        df_merged["avg_box_volume"] = pd.NA
        return df_merged

    df_volumes = pd.DataFrame(volume_rows)
    df_avg = df_volumes.groupby("id", as_index=False)["volume"].mean()
    df_avg["avg_box_volume"] = (
        (df_avg["volume"] + 0.5).astype(float).astype(int).astype("Int64")
    )
    avg_by_id = df_avg.set_index("id")["avg_box_volume"]
    df_merged["avg_box_volume"] = df_merged["id"].map(avg_by_id).astype("Int64")
    return df_merged


def save_dict_id_cols(
    df_merged: pd.DataFrame,
    output_file_base: str,
    timestamp: int,
    *,
    append: bool = False,
) -> None:
    """
    Save the dict_id_cols for the games to a csv file.
    Args:
        df_merged (pd.DataFrame): The dataframe to save
        output_file_base (str): The base path to save the file
        timestamp (int): The timestamp to use for the file name
    """
    dict_id_cols = [
        "boardgamecategory",
        "boardgamemechanic",
        "boardgamefamily",
        "boardgameexpansion",
        "boardgameartist",
        "boardgamecompilation",
        "boardgameimplementation",
        "boardgamedesigner",
        "boardgamepublisher",
        "boardgameintegration",
    ]

    # Save the dict_id_cols to csv
    for col in dict_id_cols:
        values = (
            df_merged[col]
            if col in df_merged.columns
            else pd.Series([None] * len(df_merged), index=df_merged.index)
        )
        df_dict_id = pd.DataFrame(
            [
                {"game_id": row_id, f"{col}_id": k, f"{col}_name": v}
                for row_id, d in zip(df_merged["id"], values, strict=False)
                if isinstance(d, dict)  # ensure it's a dict
                for k, v in d.items()
            ],
            columns=["game_id", f"{col}_id", f"{col}_name"],
        )
        if not df_dict_id.empty:
            df_dict_id[f"{col}_id"] = df_dict_id[f"{col}_id"].astype(int)
        output_file_dict_id = f"{output_file_base}_{col}_{timestamp}.csv"
        _write_csv(df_dict_id, output_file_dict_id, append=append)
        logger.info(
            f"Successfully saved {col} for {len(df_dict_id)} games to {output_file_dict_id}"
        )


def save_suggested_num_players(
    df_merged: pd.DataFrame,
    output_file_base: str,
    timestamp: int,
    *,
    append: bool = False,
) -> None:
    """
    Extract player count recs from the dataframe.
    Args:
        df_merged (pd.DataFrame): The dataframe to save
        output_file_base (str): The base path to save the file
        timestamp (int): The timestamp to use for the file name
    """
    col = "suggested_numplayers"
    output_columns = [
        "game_id",
        "player_count",
        "best",
        "recommended",
        "not_recommended",
        "total_votes",
        "game_total_votes",
        "recommendation_level",
    ]
    if col not in df_merged.columns:
        df_exploded = pd.DataFrame(columns=output_columns)
    else:
        df_sugg_num_players = df_merged.loc[
            df_merged[col].apply(lambda value: isinstance(value, dict)),
            ["id", col],
        ].copy()
        if not df_sugg_num_players.empty:
            df_sugg_num_players["game_total_votes"] = df_sugg_num_players[col].apply(
                lambda value: value.get("total_votes", 0)
            )
            df_sugg_num_players = df_sugg_num_players.loc[
                df_sugg_num_players["game_total_votes"] > 10
            ]

        exploded_rows = [
            {"id": row_id, col: key, "votes": value}
            for row_id, payload in zip(
                df_sugg_num_players["id"], df_sugg_num_players[col], strict=False
            )
            for key, value in payload.items()
        ]
        df_exploded = pd.DataFrame(exploded_rows, columns=["id", col, "votes"])
        # The overall total is an integer, not a per-player vote dictionary.
        df_exploded = df_exploded.loc[
            (df_exploded[col] != "total_votes")
            & df_exploded["votes"].apply(lambda value: isinstance(value, dict))
        ].reset_index(drop=True)
        if df_exploded.empty:
            df_exploded = pd.DataFrame(columns=output_columns)
        else:
            vote_columns = ["Best", "Recommended", "Not Recommended", "total_votes"]
            vote_data = pd.json_normalize(df_exploded["votes"]).reindex(
                columns=vote_columns
            )
            df_exploded = pd.concat(
                [
                    df_exploded.drop(columns="votes"),
                    vote_data,
                ],
                axis=1,
            )
            df_exploded = df_exploded.loc[
                ~(df_exploded[col].str.contains("+", regex=False))
            ]
            df_exploded = df_exploded.merge(
                df_sugg_num_players[["id", "game_total_votes"]],
                on="id",
                how="left",
            )
            df_exploded.columns = [
                name.lower().replace(" ", "_") for name in df_exploded.columns
            ]
            for numeric_col in [
                "id",
                "suggested_numplayers",
                "best",
                "recommended",
                "not_recommended",
                "total_votes",
                "game_total_votes",
            ]:
                df_exploded[numeric_col] = pd.to_numeric(
                    df_exploded[numeric_col], errors="raise"
                ).astype(pd.Int64Dtype())
            df_exploded["recommendation_level"] = df_exploded[
                ["best", "recommended", "not_recommended"]
            ].idxmax(axis=1)
            df_exploded = df_exploded.rename(
                columns={"suggested_numplayers": "player_count", "id": "game_id"}
            ).reindex(columns=output_columns)

    output_file_suggested_num_players = (
        f"{output_file_base}_suggested_num_players_{timestamp}.csv"
    )
    _write_csv(df_exploded, output_file_suggested_num_players, append=append)
    logger.info(
        f"Successfully saved {len(df_exploded)} suggested num players to {output_file_suggested_num_players}"
    )


def save_versions(
    df_merged: pd.DataFrame,
    output_file_base: str,
    timestamp: int,
    *,
    append: bool = False,
) -> None:
    """
    Save the versions for the games to a csv file.
    Args:
        df_merged (pd.DataFrame): The dataframe to save
        output_file_base (str): The base path to save the file
        timestamp (int): The timestamp to use for the file name
    """
    version_columns = [
        "game_id",
        "version_id",
        "width",
        "length",
        "depth",
        "year_published",
        "thumbnail",
        "image",
        "language",
        "version_nickname",
    ]
    if "versions" not in df_merged.columns:
        df_versions = pd.DataFrame(columns=version_columns)
    else:
        version_rows = (
            df_merged.loc[df_merged["versions"].notna(), ["id", "versions"]]
            .explode("versions")
            .reset_index(drop=True)
        )
        version_data = pd.json_normalize(version_rows["versions"])
        if version_rows.empty:
            df_versions = pd.DataFrame(columns=version_columns)
        else:
            df_versions = pd.concat(
                [
                    version_rows.drop(columns="versions").reset_index(drop=True),
                    version_data,
                ],
                axis=1,
            ).rename(columns={"id": "game_id"})
            df_versions = df_versions.reindex(columns=version_columns)
    output_file_versions = f"{output_file_base}_versions_{timestamp}.csv"
    _write_csv(df_versions, output_file_versions, append=append)
    logger.info(
        f"Successfully saved {len(df_versions)} versions to {output_file_versions}"
    )


def save_language_dependence(
    df_merged: pd.DataFrame,
    output_file_base: str,
    timestamp: int,
    *,
    append: bool = False,
) -> None:
    """
    Save the language dependence for the games to a csv file.
    Args:
        df_merged (pd.DataFrame): The dataframe to save
        output_file_base (str): The base path to save the file
        timestamp (int): The timestamp to use for the file name
    """
    col = "language_dependence"
    output_columns = [
        "id",
        1,
        2,
        3,
        4,
        5,
        "total_votes",
        "language_dependency",
    ]
    if col not in df_merged.columns:
        df_exploded = pd.DataFrame(columns=output_columns)
    else:
        df_lang_dep = df_merged.loc[
            df_merged[col].apply(lambda value: isinstance(value, dict)),
            ["id", col],
        ].copy()
        if not df_lang_dep.empty:
            df_lang_dep["game_total_votes"] = df_lang_dep[col].apply(
                lambda value: value.get("total_votes", 0)
            )
            df_lang_dep = df_lang_dep.loc[df_lang_dep["game_total_votes"] > 10]

        exploded_rows = [
            {"id": row_id, col: key, "votes": value}
            for row_id, payload in zip(
                df_lang_dep["id"], df_lang_dep[col], strict=False
            )
            for key, value in payload.items()
            if key != "total_votes"
        ]
        df_exploded = pd.DataFrame(exploded_rows, columns=["id", col, "votes"])
        if df_exploded.empty:
            df_exploded = pd.DataFrame(columns=output_columns)
        else:
            df_exploded[col] = pd.to_numeric(df_exploded[col], errors="raise").astype(
                int
            )
            df_min = df_exploded.groupby("id")[col].min().rename("lang_min")
            df_exploded = df_exploded.join(df_min, on="id")
            df_exploded["language_dependence_norm"] = (
                df_exploded[col] - df_exploded["lang_min"] + 1
            )
            df_exploded = df_exploded.pivot(
                index="id", columns="language_dependence_norm", values="votes"
            )
            df_exploded = df_exploded.reindex(columns=[1, 2, 3, 4, 5])
            df_exploded["total_votes"] = df_exploded.sum(axis=1)
            df_exploded["language_dependency"] = df_exploded[[1, 2, 3, 4, 5]].idxmax(
                axis=1
            )
            df_exploded = df_exploded.reset_index()
            df_exploded.columns.name = None
            df_exploded = df_exploded.reindex(columns=output_columns)
    output_file_language_dependence = (
        f"{output_file_base}_language_dependence_{timestamp}.csv"
    )
    _write_csv(df_exploded, output_file_language_dependence, append=append)
    logger.info(
        f"Successfully saved {len(df_exploded)} language dependence to {output_file_language_dependence}"
    )


def combine_crawler_data(
    ranks_file: str,
    data_file: str,
    output_file_base: str,
    timestamp: int,
    exclude_ids: List[int] = None,
    *,
    exclude_expansions: bool = False,
    batch_size: int = 10000,
) -> None:
    """
    Combine board game rankings and detailed data into a format for backend import.

    Args:
        ranks_file (str): Path to the board game rankings CSV file
        data_file (str): Path to the board game data DuckDB file
        output_file_base (str): Base path to save the combined data
        timestamp (int): Unix timestamp for the output file
        exclude_ids (List[int]): List of game IDs to exclude from the data
    """
    logger.info("Starting data combination process")

    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    df_ranks = pd.read_csv(ranks_file, sep="|", escapechar="\\", quoting=csv.QUOTE_NONE)
    if exclude_expansions:
        if "is_expansion" not in df_ranks.columns:
            raise ValueError("Rankings file has no is_expansion column")
        df_ranks = df_ranks.loc[df_ranks["is_expansion"] != 1]
    if exclude_ids:
        df_ranks = df_ranks.loc[~df_ranks["id"].isin(exclude_ids)]
    df_ranks = df_ranks.drop(columns=["queried_at_utc"], errors="ignore")
    if "id" not in df_ranks.columns:
        raise ValueError("Rankings file has no id column")
    rank_ids = {int(game_id) for game_id in df_ranks["id"].dropna()}
    if not rank_ids:
        raise ValueError("The selected rankings contain no game IDs")
    logger.info("Loaded %d rankings", len(df_ranks))

    Path(output_file_base).parent.mkdir(parents=True, exist_ok=True)
    processed_rows = 0
    for batch_number, df_data in enumerate(
        iter_ranked_game_data_from_duckdb(
            data_file, rank_ids=rank_ids, batch_size=batch_size
        )
    ):
        df_merged = pd.merge(df_data, df_ranks, on="id", how="inner")
        del df_data
        df_merged = add_avg_box_volume(df_merged)
        processed_rows += len(df_merged)
        append = batch_number > 0

        if append:
            save_basic_info(df_merged, output_file_base, timestamp, append=True)
            save_dict_id_cols(df_merged, output_file_base, timestamp, append=True)
            save_suggested_num_players(
                df_merged, output_file_base, timestamp, append=True
            )
            save_versions(df_merged, output_file_base, timestamp, append=True)
            save_language_dependence(
                df_merged, output_file_base, timestamp, append=True
            )
        else:
            save_basic_info(df_merged, output_file_base, timestamp)
            save_dict_id_cols(df_merged, output_file_base, timestamp)
            save_suggested_num_players(df_merged, output_file_base, timestamp)
            save_versions(df_merged, output_file_base, timestamp)
            save_language_dependence(df_merged, output_file_base, timestamp)

        logger.info(
            "Processed batch %d: %d games (total %d)",
            batch_number + 1,
            len(df_merged),
            processed_rows,
        )
        del df_merged

    if processed_rows == 0:
        raise ValueError("No game-data records matched the selected rankings")

    logger.info("Processed %d games in total", processed_rows)


def load_game_data_from_duckdb(data_file: str) -> pd.DataFrame:
    """
    Load game records from a DuckDB store produced by get_game_data.py.

    Expected shape:
    - Table with columns `id` and `payload_json` (typically `boardgame_data`)
    """
    conn = duckdb.connect(data_file, read_only=True)
    try:
        table_names = [row[0] for row in conn.execute("SHOW TABLES").fetchall()]
        source_table = None
        for table_name in table_names:
            columns = {
                row[0].lower()
                for row in conn.execute(f"DESCRIBE {table_name}").fetchall()
            }
            if {"id", "payload_json"}.issubset(columns):
                source_table = table_name
                break

        if source_table is None:
            raise ValueError(
                f"No table with columns id + payload_json found in DuckDB file: {data_file}"
            )

        payload_rows = conn.execute(
            f"SELECT payload_json FROM {source_table} ORDER BY id"
        ).fetchall()
        if not payload_rows:
            return pd.DataFrame()

        records = [json.loads(row[0]) for row in payload_rows]
        return pd.DataFrame(records)
    finally:
        conn.close()


def iter_ranked_game_data_from_duckdb(
    data_file: str,
    *,
    rank_ids: set[int],
    batch_size: int,
) -> Iterator[pd.DataFrame]:
    """Yield decoded records in bounded batches, skipping unranked game IDs."""
    conn = duckdb.connect(data_file, read_only=True)
    try:
        table_names = [row[0] for row in conn.execute("SHOW TABLES").fetchall()]
        source_table = None
        for table_name in table_names:
            quoted_table = '"' + table_name.replace('"', '""') + '"'
            columns = {
                row[0].lower()
                for row in conn.execute(f"DESCRIBE {quoted_table}").fetchall()
            }
            if {"id", "payload_json"}.issubset(columns):
                source_table = table_name
                break

        if source_table is None:
            raise ValueError(
                f"No table with columns id + payload_json found in DuckDB file: {data_file}"
            )

        quoted_table = '"' + source_table.replace('"', '""') + '"'
        cursor = conn.execute(
            f"SELECT id, payload_json FROM {quoted_table} ORDER BY id"
        )
        while rows := cursor.fetchmany(batch_size):
            records = [
                json.loads(payload_json)
                for game_id, payload_json in rows
                if int(game_id) in rank_ids
            ]
            if records:
                batch = pd.DataFrame.from_records(records)
                del records, rows
                yield batch
                del batch
    finally:
        conn.close()


def _publish_processed_output_dir(staging_dir: Path, output_dir: Path) -> None:
    backup_dir = None
    if output_dir.exists():
        backup_dir = output_dir.parent / (
            f".{output_dir.name}.previous.{uuid.uuid4().hex}"
        )
        os.replace(output_dir, backup_dir)
    try:
        os.replace(staging_dir, output_dir)
    except BaseException:
        if backup_dir is not None and not output_dir.exists():
            os.replace(backup_dir, output_dir)
        raise
    if backup_dir is not None:
        logger.info("Preserved previous processed outputs at: %s", backup_dir)


def main():
    """Main function to process the most recent data pipeline outputs."""
    # Set up argument parser
    parser = argparse.ArgumentParser(
        description="Process board game data from pipeline outputs."
    )
    parser.add_argument(
        "--exclude-expansions",
        action="store_true",
        help="Exclude board game expansions from the output",
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help=(
            "Collection run ID to process. Defaults to the latest artifacts "
            "by modification time."
        ),
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=10000,
        help="Number of game records to decode and transform at a time (default: 10000).",
    )
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

    # Get input/output directories using the project root
    ranks_dir = PROJECT_ROOT / "data" / "ingest" / "ranks"
    game_data_dir = PROJECT_ROOT / "data" / "ingest" / "game_data"
    processed_root_dir = PROJECT_ROOT / "data" / "transform" / "processed"

    # Find the most recent ranks file
    ranks_files = list(ranks_dir.glob("boardgame_ranks_*.csv"))
    if not ranks_files:
        raise FileNotFoundError(f"No board game ranks files found in {ranks_dir}")
    run_ranks = (
        ranks_dir / f"boardgame_ranks_{args.run_id}.csv" if args.run_id else None
    )
    if run_ranks is not None and not run_ranks.is_file():
        raise FileNotFoundError(f"Rankings artifact for run {args.run_id} not found")
    latest_ranks = (
        run_ranks
        if run_ranks is not None
        else max(ranks_files, key=lambda x: x.stat().st_mtime)
    )
    logger.info("Using rankings file: %s", latest_ranks)

    # Find the most recent data file
    data_files = list(game_data_dir.glob("boardgame_data_*.duckdb"))
    if not data_files:
        raise FileNotFoundError(f"No board game data files found in {game_data_dir}")
    run_data = (
        game_data_dir / f"boardgame_data_{args.run_id}.duckdb" if args.run_id else None
    )
    if run_data is not None and not run_data.is_file():
        raise FileNotFoundError(f"Game-data artifact for run {args.run_id} not found")
    latest_data = (
        run_data
        if run_data is not None
        else max(data_files, key=lambda x: x.stat().st_mtime)
    )
    logger.info("Using game data file: %s", latest_data)

    # Set output file path with Unix timestamp
    timestamp = int(args.run_id) if args.run_id else int(time.time())
    output_dir = processed_root_dir / str(timestamp)
    processed_root_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = processed_root_dir / (f".{timestamp}.{uuid.uuid4().hex}.inprogress")
    staging_dir.mkdir()
    output_file_base = staging_dir / "processed_games"
    logger.info("Writing processed outputs to staging directory: %s", staging_dir)

    # Process the data
    combine_crawler_data(
        ranks_file=str(latest_ranks),
        data_file=str(latest_data),
        output_file_base=str(output_file_base),
        timestamp=timestamp,
        exclude_expansions=args.exclude_expansions,
        batch_size=args.batch_size,
    )

    metadata_path = staging_dir / "processing_metadata.json"
    with metadata_path.open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "run_id": str(timestamp),
                "exclude_expansions": bool(args.exclude_expansions),
            },
            handle,
            indent=2,
            sort_keys=True,
        )

    _publish_processed_output_dir(staging_dir, output_dir)
    logger.info("Published processed outputs to: %s", output_dir)


if __name__ == "__main__":
    main()
