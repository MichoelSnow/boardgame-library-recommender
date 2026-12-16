import duckdb

from data_pipeline.src.features.create_embeddings import (
    GameRecommender,
    resolve_embeddings_output_dir,
)


def test_fit_from_duckdb_builds_game_vectors_and_stable_mappings(tmp_path):
    db_path = tmp_path / "ratings.duckdb"
    with duckdb.connect(str(db_path)) as connection:
        connection.execute(
            "CREATE TABLE boardgame_ratings "
            "(game_id BIGINT, rating_round DOUBLE, username TEXT)"
        )
        connection.execute(
            """
            INSERT INTO boardgame_ratings VALUES
            (10, 8.0, 'u1'), (20, 7.0, 'u1'),
            (10, 9.0, 'u2'), (30, 6.0, 'u3')
            """
        )

    recommender = GameRecommender(min_ratings_per_user=2)
    recommender.fit_from_duckdb(db_path)

    assert recommender.game_embeddings.shape == (3, 1)
    assert recommender.game_embeddings.toarray().tolist() == [
        [1.0],
        [1.0],
        [0.0],
    ]
    assert recommender.user_mapping == {"u1": 0}
    assert recommender.game_mapping == {10: 0, 20: 1, 30: 2}
    assert recommender.reverse_game_mapping == {0: 10, 1: 20, 2: 30}
    assert recommender.rating_matrix.shape == (1, 3)


def test_resolve_embeddings_output_dir_points_to_repo_backend_database():
    output_dir = resolve_embeddings_output_dir()
    assert output_dir.as_posix().endswith("/backend/database")
