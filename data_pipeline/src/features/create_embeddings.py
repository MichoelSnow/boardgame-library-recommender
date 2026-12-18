import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.preprocessing import normalize
import argparse
import logging
from pathlib import Path
import json

import duckdb

try:
    from ..common.logging_utils import build_log_handlers
except ImportError:
    from data_pipeline.src.common.logging_utils import build_log_handlers

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=build_log_handlers("recommender.log"),
)
logger = logging.getLogger(__name__)


def resolve_embeddings_output_dir() -> Path:
    """Return the canonical backend database directory for embedding artifacts."""
    return Path(__file__).resolve().parents[3] / "backend" / "database"


def load_processed_game_ids(run_id: str) -> set[int]:
    """Return game IDs present in this run's processed catalog snapshot."""
    processed_dir = (
        Path(__file__).resolve().parents[3]
        / "data"
        / "transform"
        / "processed"
        / str(run_id)
    )
    games_path = processed_dir / f"processed_games_data_{run_id}.csv"
    if not games_path.is_file():
        raise FileNotFoundError(f"Processed game data not found: {games_path}")

    game_ids = pd.read_csv(
        games_path,
        sep="|",
        escapechar="\\",
        usecols=["id"],
    )["id"]
    valid_game_ids = set(
        pd.to_numeric(game_ids, errors="coerce").dropna().astype("int64")
    )
    if not valid_game_ids:
        raise ValueError(f"No processed game IDs found in {games_path}")
    return valid_game_ids


class GameRecommender:
    def __init__(self, min_ratings_per_user: int = 3):
        """
        Initialize the recommender system.

        Args:
            min_ratings_per_user (int): Minimum number of ratings a user must have to be included
        """
        self.min_ratings_per_user = min_ratings_per_user
        self.user_mapping = {}  # Maps user IDs to indices
        self.game_mapping = {}  # Maps game IDs to indices
        self.reverse_game_mapping = {}  # Maps indices back to game IDs
        self.rating_matrix = None
        self.game_embeddings = None

    def _create_rating_matrix(self, df: pd.DataFrame) -> sparse.csr_matrix:
        """
        Convert the input dataframe into a sparse rating matrix.

        Args:
            df (pd.DataFrame): Input dataframe with game_id as index and rating columns containing user lists

        Returns:
            sparse.csr_matrix: Sparse matrix of user-game ratings
        """
        # check if the dataframe has a column called "id"
        if "id" in df.columns:
            df = df.set_index("id")

        # Create mappings for users and games
        all_users = set()
        for col in df.columns:
            # Handle both list and non-list values in the ratings
            for users in df[col].dropna():
                if isinstance(users, list):
                    all_users.update(str(user) for user in users)
                else:
                    # If it's a single user, add them directly
                    all_users.add(str(users))

        # Create user mapping
        for i, user in enumerate(sorted(all_users)):
            self.user_mapping[user] = i

        # Create game mapping
        for i, game_id in enumerate(df.index):
            self.game_mapping[game_id] = i
            self.reverse_game_mapping[i] = game_id

        # Initialize sparse matrix
        n_users = len(self.user_mapping)
        n_games = len(self.game_mapping)
        rating_matrix = sparse.lil_matrix((n_users, n_games))

        # Fill the rating matrix
        for game_id, row in df.iterrows():
            game_idx = self.game_mapping[game_id]
            for rating, users in row.items():
                # Skip missing values.
                if users is None:
                    continue
                if not isinstance(users, list) and pd.isna(users):
                    continue

                # Normalize either list-valued users or scalar user values.
                iter_users = users if isinstance(users, list) else [users]

                # Add ratings for each user
                for user in iter_users:
                    user_id = str(user)
                    if user_id in self.user_mapping:
                        user_idx = self.user_mapping[user_id]
                        rating_matrix[user_idx, game_idx] = float(rating)

        # Convert to CSR format for efficient operations
        return rating_matrix.tocsr()

    def _filter_users(self, rating_matrix: sparse.csr_matrix) -> sparse.csr_matrix:
        """
        Remove users with fewer than min_ratings_per_user ratings.

        Args:
            rating_matrix (sparse.csr_matrix): Input rating matrix

        Returns:
            sparse.csr_matrix: Filtered rating matrix
        """
        # Count non-zero elements per user (number of ratings)
        user_rating_counts = np.diff(rating_matrix.indptr)

        # Get indices of users with enough ratings
        valid_user_indices = np.where(user_rating_counts >= self.min_ratings_per_user)[
            0
        ]

        # Filter the matrix
        return rating_matrix[valid_user_indices]

    def fit(self, df: pd.DataFrame) -> None:
        """
        Fit the recommender system to the input data.

        Args:
            df (pd.DataFrame): Input dataframe with game_id as index and rating columns containing user lists
        """
        # Create and filter rating matrix
        self.rating_matrix = self._create_rating_matrix(df)
        self.rating_matrix = self._filter_users(self.rating_matrix)

        # Compute game similarity matrix
        self.game_embeddings = normalize(self.rating_matrix.T, norm="l2", axis=1)

    def fit_from_duckdb(
        self,
        ratings_duckdb_path: Path,
        *,
        allowed_game_ids: set[int] | None = None,
    ) -> None:
        """Fit directly from DuckDB without building a wide DataFrame."""
        (
            game_matrix,
            self.game_mapping,
            self.reverse_game_mapping,
        ) = load_sparse_ratings_from_duckdb(
            ratings_duckdb_path,
            min_ratings_per_user=self.min_ratings_per_user,
            allowed_game_ids=allowed_game_ids,
        )
        # User indices are needed to build the matrix, but usernames are not
        # retained after the matrix is constructed in this path.
        self.user_mapping = {}
        self.game_embeddings = normalize(game_matrix, norm="l2", axis=1, copy=False)
        # Keep the historical user-by-game attribute without copying the data.
        self.rating_matrix = self.game_embeddings.T

    # def recommend_similar_games(
    #     self,
    #     game_ids: List[str],
    #     disliked_games: List[str] = None,
    #     n_recommendations: int = 5,
    #     anti_weight: float = 1.0,
    # ) -> List[Tuple[str, float]]:
    #     """
    #     Generate recommendations using vector arithmetic on item embeddings.
    #     """
    #     from sklearn.preprocessing import normalize

    #     # Convert liked/disliked game IDs to indices
    #     liked_indices = [
    #         self.game_mapping[g] for g in game_ids if g in self.game_mapping
    #     ]
    #     disliked_indices = [
    #         self.game_mapping[g] for g in disliked_games or [] if g in self.game_mapping
    #     ]

    #     if not liked_indices:
    #         return []

    #     # Get mean embedding vector
    #     pos_vec = self.game_embeddings[liked_indices].mean(axis=0)
    #     neg_vec = (
    #         self.game_embeddings[disliked_indices].mean(axis=0)
    #         if disliked_indices
    #         else 0
    #     )
    #     query_vec = pos_vec - anti_weight * neg_vec
    #     query_vec = normalize(query_vec, norm="l2")

    #     # Compute scores using sparse dot product
    #     scores = self.game_embeddings @ query_vec.T
    #     scores = np.array(scores.todense()).ravel()  # convert sparse to 1D dense array

    #     # Filter out input games
    #     for idx in liked_indices + disliked_indices:
    #         scores[idx] = -1

    #     # Exclude expansions if configured
    #     if self.exclude_expansions and self.valid_game_ids:
    #         for idx, game_id in self.reverse_game_mapping.items():
    #             if game_id not in self.valid_game_ids:
    #                 scores[idx] = -1

    #     # Return top N scores
    #     top_indices = np.argsort(scores)[-n_recommendations:][::-1]
    #     return [
    #         (self.reverse_game_mapping[idx], scores[idx])
    #         for idx in top_indices
    #         if scores[idx] > 0
    #     ]


def load_wide_ratings_from_duckdb(ratings_duckdb_path: Path) -> pd.DataFrame:
    """
    Build the wide ratings DataFrame expected by GameRecommender from
    the DuckDB ratings store.

    Input table schema (long format):
    - boardgame_ratings(game_id BIGINT, rating_round DOUBLE, username TEXT)

    Output DataFrame (wide format):
    - id + rating bucket columns containing list[usernames]
    """
    con = duckdb.connect(str(ratings_duckdb_path), read_only=True)
    try:
        table_names = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "boardgame_ratings" not in table_names:
            raise ValueError(
                f"Table 'boardgame_ratings' not found in {ratings_duckdb_path}"
            )
        df_long = con.execute(
            """
            SELECT game_id, rating_round, list(username) AS usernames
            FROM boardgame_ratings
            GROUP BY game_id, rating_round
            """
        ).fetch_df()
    finally:
        con.close()

    if df_long.empty:
        return pd.DataFrame(columns=["id"])

    df_long["usernames"] = df_long["usernames"].apply(
        lambda x: x.tolist() if hasattr(x, "tolist") else list(x)
    )
    df_wide = df_long.pivot(index="game_id", columns="rating_round", values="usernames")
    df_wide.columns.name = None
    df_wide = df_wide.reset_index(names="id")
    df_wide.columns = df_wide.columns.astype(str)
    return df_wide


def load_sparse_ratings_from_duckdb(
    ratings_duckdb_path: Path,
    *,
    min_ratings_per_user: int = 3,
    allowed_game_ids: set[int] | None = None,
) -> tuple[sparse.csr_matrix, dict[int, int], dict[int, int]]:
    """Load ratings as a game-by-user CSR matrix using bounded streaming.

    User indices are assigned in DuckDB and game IDs are optionally restricted
    to a processed game set. Game row sizes are streamed before ratings are
    streamed into preallocated CSR arrays. This avoids retaining complete query
    result lists, the wide Pandas representation, COO arrays, and global sorting.
    """
    if min_ratings_per_user < 1:
        raise ValueError("min_ratings_per_user must be positive")

    connection = duckdb.connect(str(ratings_duckdb_path), read_only=True)
    try:
        table_names = {row[0] for row in connection.execute("SHOW TABLES").fetchall()}
        if "boardgame_ratings" not in table_names:
            raise ValueError(
                f"Table 'boardgame_ratings' not found in {ratings_duckdb_path}"
            )

        connection.execute("SET threads = 1")
        connection.execute("SET preserve_insertion_order = false")

        if allowed_game_ids is not None:
            allowed_games = pd.DataFrame(
                {"game_id": pd.Series(sorted(allowed_game_ids), dtype="int64")}
            )
            connection.register("allowed_games", allowed_games)
            connection.execute(
                """
                CREATE TEMP VIEW scoped_ratings AS
                SELECT ratings.game_id, ratings.rating_round, ratings.username
                FROM boardgame_ratings AS ratings
                INNER JOIN allowed_games AS allowed
                    ON allowed.game_id = ratings.game_id
                """
            )
        else:
            connection.execute(
                """
                CREATE TEMP VIEW scoped_ratings AS
                SELECT game_id, rating_round, username
                FROM boardgame_ratings
                """
            )

        user_count = connection.execute(
            """
            SELECT count(*)
            FROM (
                SELECT username
                FROM scoped_ratings
                GROUP BY username
                HAVING count(*) >= ?
            ) eligible_users
            """,
            [min_ratings_per_user],
        ).fetchone()[0]
        # Keep both streaming queries on this connection so they can see the
        # connection-local scoped_ratings view.
        game_query = connection
        game_query.execute(
            """
            WITH eligible_users AS (
                SELECT username
                FROM scoped_ratings
                GROUP BY username
                HAVING count(*) >= ?
            )
            SELECT games.game_id,
                   count(eligible.username) AS rating_count
            FROM (SELECT DISTINCT game_id FROM scoped_ratings) AS games
            LEFT JOIN scoped_ratings AS ratings
                ON ratings.game_id = games.game_id
            LEFT JOIN eligible_users AS eligible
                ON eligible.username = ratings.username
            GROUP BY games.game_id
            ORDER BY games.game_id
            """,
            [min_ratings_per_user],
        )

        game_mapping: dict[int, int] = {}
        reverse_game_mapping: dict[int, int] = {}
        game_counts: list[int] = []
        while batch := game_query.fetchmany(100_000):
            for game_id, rating_count in batch:
                game_id = int(game_id)
                game_idx = len(game_counts)
                game_mapping[game_id] = game_idx
                reverse_game_mapping[game_idx] = game_id
                game_counts.append(int(rating_count))

        game_counts_array = np.asarray(game_counts, dtype=np.int64)
        indptr = np.empty(len(game_counts) + 1, dtype=np.int64)
        indptr[0] = 0
        np.cumsum(game_counts_array, out=indptr[1:])
        del game_counts, game_counts_array

        # Build game-by-user CSR directly. The streamed rows need not be sorted:
        # each user's next available position is tracked independently.
        indices = np.empty(int(indptr[-1]), dtype=np.int32)
        data = np.empty(int(indptr[-1]), dtype=np.float32)
        next_positions = indptr[:-1].copy()
        ratings_query = connection
        ratings_query.execute(
            """
            WITH eligible_users AS (
                SELECT username, row_number() OVER (ORDER BY username) - 1 AS user_idx
                FROM scoped_ratings
                GROUP BY username
                HAVING count(*) >= ?
            )
            SELECT r.game_id, u.user_idx, r.rating_round
            FROM scoped_ratings AS r
            INNER JOIN eligible_users AS u ON u.username = r.username
            """,
            [min_ratings_per_user],
        )
        while batch := ratings_query.fetchmany(100_000):
            for game_id, user_idx, rating in batch:
                game_idx = game_mapping.get(int(game_id))
                if game_idx is None:
                    continue
                position = next_positions[int(game_idx)]
                indices[position] = int(user_idx)
                data[position] = float(rating)
                next_positions[int(game_idx)] += 1
    finally:
        connection.close()

    matrix = sparse.csr_matrix(
        (data, indices, indptr),
        shape=(len(game_mapping), int(user_count)),
    )
    return matrix, game_mapping, reverse_game_mapping


def main():
    """Main function to train and save the recommender model."""
    try:
        parser = argparse.ArgumentParser(
            description="Train and save a the embeddings for a game recommender model"
        )
        parser.add_argument(
            "--min-ratings",
            type=int,
            default=3,
            help="Minimum number of ratings per user (default: 3)",
        )
        parser.add_argument(
            "--run-id",
            default=None,
            help="Collection run ID to use for ratings and output artifacts.",
        )
        args = parser.parse_args()

        # Find the most recent ratings file
        ratings_dir = (
            Path(__file__).resolve().parents[3] / "data" / "ingest" / "ratings"
        )
        ratings_files = list(ratings_dir.glob("boardgame_ratings_*.duckdb"))
        if not ratings_files:
            raise FileNotFoundError("No ratings files found")

        latest_ratings = (
            ratings_dir / f"boardgame_ratings_{args.run_id}.duckdb"
            if args.run_id
            else max(ratings_files, key=lambda x: x.stat().st_mtime)
        )
        if not latest_ratings.is_file():
            raise FileNotFoundError(
                f"Ratings artifact for run {args.run_id} not found: {latest_ratings}"
            )
        logger.info(f"Using ratings file: {latest_ratings}")

        # Initialize and train the recommender
        timestamp = args.run_id or latest_ratings.stem.split("_")[-1]
        allowed_game_ids = load_processed_game_ids(timestamp)
        logger.info(
            "Restricting collaborative artifacts to %d games in processed run %s",
            len(allowed_game_ids),
            timestamp,
        )

        recommender = GameRecommender(min_ratings_per_user=args.min_ratings)
        recommender.fit_from_duckdb(
            latest_ratings,
            allowed_game_ids=allowed_game_ids,
        )

        # Save game embeddings as npz
        database_dir = resolve_embeddings_output_dir()
        database_dir.mkdir(parents=True, exist_ok=True)
        embeddings_path = database_dir / f"game_embeddings_{timestamp}.npz"
        sparse.save_npz(
            file=embeddings_path,
            matrix=recommender.game_embeddings,
        )
        logger.info(f"Successfully saved embeddings to {embeddings_path}")

        # save reverse mappings as JSON
        reverse_mappings_path = database_dir / f"reverse_mappings_{timestamp}.json"
        with open(reverse_mappings_path, "w") as f:
            json.dump(recommender.reverse_game_mapping, f)
        logger.info(f"Successfully saved reverse mappings to {reverse_mappings_path}")

    except Exception as e:
        logger.error(f"Error training recommender model: {str(e)}")
        raise


if __name__ == "__main__":
    main()
