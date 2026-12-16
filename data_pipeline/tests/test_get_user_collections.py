import logging
from pathlib import Path

import duckdb
import requests

from data_pipeline.src.ingest import get_user_collections


def _response(status_code: int, content: bytes, headers: dict[str, str] | None = None):
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response.headers.update(headers or {})
    return response


def _find_store(
    collections_dir: Path,
    ratings_path: Path,
    *,
    max_users: int,
    continue_from_last: bool = True,
    refresh: bool = False,
    refresh_cycle_id: str = "test-run",
):
    return get_user_collections._find_or_create_store(
        collections_dir,
        ratings_path,
        continue_from_last=continue_from_last,
        coverage_percent=None,
        max_users=max_users,
        additional_users=None,
        selection_mode="max_users",
        selection_value=max_users,
        refresh_collections=refresh,
        refresh_threshold_percent=10.0,
        refresh_cycle_id=refresh_cycle_id,
    )


def test_populate_selected_users_counts_each_rating_row(tmp_path: Path):
    ratings_path = tmp_path / "ratings.duckdb"
    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute(
        "CREATE TABLE boardgame_ratings (game_id BIGINT, rating_round DOUBLE, username TEXT)"
    )
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)",
        [
            (1, 8.0, "alice"),
            (1, 8.0, "alice"),
            (2, 7.0, "alice"),
            (3, 9.0, "bob"),
            (4, 6.0, "carol"),
        ],
    )
    ratings_connection.close()

    collections_connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(collections_connection)
    assert get_user_collections._refresh_ranked_user_snapshot(
        collections_connection, ratings_path
    )
    selected_count = get_user_collections._populate_selected_users(
        collections_connection,
        coverage_percent=75,
        max_users=None,
    )

    assert selected_count == 2
    assert collections_connection.execute(
        """
        SELECT username, rating_count, selection_rank, cumulative_rating_count,
               total_rating_count, coverage_percent
        FROM collection_users
        ORDER BY selection_rank
        """
    ).fetchall() == [
        ("alice", 3, 1, 3, 5, 60.0),
        ("bob", 1, 2, 4, 5, 80.0),
    ]
    collections_connection.close()


def test_populate_selected_users_appends_additional_ranked_users(tmp_path: Path):
    ratings_path = tmp_path / "ratings.duckdb"
    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute(
        "CREATE TABLE boardgame_ratings (game_id BIGINT, rating_round DOUBLE, username TEXT)"
    )
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)",
        [
            (1, 8.0, "alice"),
            (2, 8.0, "alice"),
            (3, 8.0, "alice"),
            (4, 7.0, "bob"),
            (5, 7.0, "bob"),
            (6, 6.0, "carol"),
        ],
    )
    ratings_connection.close()

    collections_connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(collections_connection)
    get_user_collections._refresh_ranked_user_snapshot(
        collections_connection, ratings_path
    )

    assert (
        get_user_collections._populate_selected_users(
            collections_connection,
            coverage_percent=None,
            max_users=None,
            additional_users=1,
            existing_user_count=0,
        )
        == 1
    )
    assert (
        get_user_collections._populate_selected_users(
            collections_connection,
            coverage_percent=None,
            max_users=None,
            additional_users=1,
            existing_user_count=1,
        )
        == 2
    )

    assert collections_connection.execute(
        "SELECT username, selection_rank FROM collection_users ORDER BY selection_rank"
    ).fetchall() == [("alice", 1), ("bob", 2)]
    collections_connection.close()


def test_populate_selected_users_fills_max_users_target(tmp_path: Path):
    ratings_path = tmp_path / "ratings.duckdb"
    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute(
        "CREATE TABLE boardgame_ratings (game_id BIGINT, rating_round DOUBLE, username TEXT)"
    )
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)",
        [(1, 8.0, "alice"), (2, 7.0, "bob"), (3, 6.0, "carol")],
    )
    ratings_connection.close()

    collections_connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(collections_connection)
    get_user_collections._refresh_ranked_user_snapshot(
        collections_connection, ratings_path
    )

    assert (
        get_user_collections._populate_selected_users(
            collections_connection,
            coverage_percent=None,
            max_users=1,
            existing_user_count=0,
        )
        == 1
    )
    assert (
        get_user_collections._populate_selected_users(
            collections_connection,
            coverage_percent=None,
            max_users=3,
            existing_user_count=1,
        )
        == 3
    )
    assert collections_connection.execute(
        "SELECT username, selection_rank FROM collection_users ORDER BY selection_rank"
    ).fetchall() == [("alice", 1), ("bob", 2), ("carol", 3)]
    collections_connection.close()


def test_find_or_create_store_rebuilds_changed_ranking_without_duplicates(
    tmp_path: Path,
):
    ratings_path = tmp_path / "ratings.duckdb"
    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute(
        "CREATE TABLE boardgame_ratings (game_id BIGINT, rating_round DOUBLE, username TEXT)"
    )
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)",
        [
            (1, 8.0, "alice"),
            (2, 8.0, "alice"),
            (3, 8.0, "alice"),
            (4, 7.0, "bob"),
            (5, 7.0, "bob"),
            (6, 6.0, "carol"),
        ],
    )
    ratings_connection.close()
    collections_dir = tmp_path / "collections"

    store_path, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=1,
        continue_from_last=False,
        refresh_cycle_id="initial",
    )
    initial_fingerprint = get_user_collections._get_metadata(connection)[
        "ratings_user_count_fingerprint"
    ]
    connection.close()

    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute("DELETE FROM boardgame_ratings")
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)",
        [
            (1, 8.0, "alice"),
            (2, 8.0, "alice"),
            (3, 7.0, "bob"),
            (4, 7.0, "bob"),
            (5, 7.0, "bob"),
            (6, 7.0, "bob"),
            (7, 6.0, "carol"),
            (8, 6.0, "carol"),
            (9, 6.0, "carol"),
        ],
    )
    ratings_connection.close()

    resumed_path, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=3,
        refresh_cycle_id="changed-ratings",
    )
    assert resumed_path == store_path
    assert (
        get_user_collections._get_metadata(connection)["ratings_user_count_fingerprint"]
        != initial_fingerprint
    )
    assert connection.execute("SELECT COUNT(*) FROM collection_users").fetchone() == (
        3,
    )
    assert connection.execute(
        "SELECT username, selection_rank FROM collection_users ORDER BY selection_rank"
    ).fetchall() == [("bob", 1), ("carol", 2), ("alice", 3)]
    unchanged_fingerprint = get_user_collections._get_metadata(connection)[
        "ratings_user_count_fingerprint"
    ]
    connection.close()

    _, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=3,
        refresh_cycle_id="unchanged-ratings",
    )
    assert connection.execute("SELECT COUNT(*) FROM collection_users").fetchone() == (
        3,
    )
    assert (
        get_user_collections._get_metadata(connection)["ratings_user_count_fingerprint"]
        == unchanged_fingerprint
    )
    connection.close()


def test_refresh_only_requeues_changed_collections_and_terminal_users(
    tmp_path: Path,
):
    ratings_path = tmp_path / "ratings.duckdb"
    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute(
        "CREATE TABLE boardgame_ratings (game_id BIGINT, rating_round DOUBLE, username TEXT)"
    )
    initial_rows = [(index, 8.0, "at_cutoff") for index in range(10)] + [
        (10 + index, 8.0, "over_cutoff") for index in range(10)
    ]
    initial_rows.extend([(20, 8.0, "too_large"), (21, 8.0, "invalid_user")])
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)", initial_rows
    )
    ratings_connection.close()

    collections_dir = tmp_path / "collections"
    store_path, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=4,
        continue_from_last=False,
        refresh_cycle_id="initial",
    )
    connection.execute(
        """
        UPDATE collection_users
        SET status = 'complete', attempts = 3, completed_at = '2026-12-01T00:00:00Z'
        WHERE username IN ('at_cutoff', 'over_cutoff')
        """
    )
    connection.execute(
        "UPDATE collection_users SET status = 'too_large', attempts = 3 WHERE username = 'too_large'"
    )
    connection.execute(
        "UPDATE collection_users SET status = 'invalid_user', attempts = 3 WHERE username = 'invalid_user'"
    )
    connection.executemany(
        """
        INSERT INTO collection_refresh_baselines
            (username, rating_count, last_fetched_at)
        VALUES (?, 10, '2026-12-01T00:00:00Z')
        """,
        [("at_cutoff",), ("over_cutoff",)],
    )
    connection.executemany(
        "INSERT INTO user_collection_items (username, game_id) VALUES (?, ?)",
        [
            ("at_cutoff", 100),
            ("over_cutoff", 101),
            ("too_large", 102),
            ("invalid_user", 103),
        ],
    )
    connection.close()

    ratings_connection = duckdb.connect(str(ratings_path))
    ratings_connection.execute(
        "DELETE FROM boardgame_ratings WHERE username IN ('at_cutoff', 'over_cutoff')"
    )
    changed_rows = [(index, 8.0, "at_cutoff") for index in range(11)] + [
        (11 + index, 8.0, "over_cutoff") for index in range(12)
    ]
    ratings_connection.executemany(
        "INSERT INTO boardgame_ratings VALUES (?, ?, ?)", changed_rows
    )
    ratings_connection.close()

    _, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=4,
        refresh_cycle_id="normal-run",
    )
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'too_large'"
    ).fetchone() == ("too_large", 3)
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'invalid_user'"
    ).fetchone() == ("invalid_user", 3)
    assert connection.execute(
        "SELECT COUNT(*) FROM user_collection_items"
    ).fetchone() == (4,)
    connection.close()

    resumed_path, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=4,
        refresh=True,
        refresh_cycle_id="refresh-run",
    )
    assert resumed_path == store_path
    statuses = dict(
        connection.execute("SELECT username, status FROM collection_users").fetchall()
    )
    assert statuses == {
        "at_cutoff": "complete",
        "over_cutoff": "pending",
        "too_large": "pending",
        "invalid_user": "pending",
    }
    remaining_items = dict(
        connection.execute(
            """
            SELECT username, COUNT(*)
            FROM user_collection_items
            GROUP BY username
            """
        ).fetchall()
    )
    assert remaining_items == {"at_cutoff": 1}
    attempts = dict(
        connection.execute("SELECT username, attempts FROM collection_users").fetchall()
    )
    assert attempts == {
        "at_cutoff": 3,
        "over_cutoff": 0,
        "too_large": 0,
        "invalid_user": 0,
    }
    connection.execute(
        "UPDATE collection_users SET status = 'too_large', attempts = 1 WHERE username = 'too_large'"
    )
    connection.execute(
        "UPDATE collection_users SET status = 'invalid_user', attempts = 1 WHERE username = 'invalid_user'"
    )
    connection.commit()
    connection.close()

    _, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=4,
        refresh=True,
        refresh_cycle_id="refresh-run",
    )
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'too_large'"
    ).fetchone() == ("too_large", 1)
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'invalid_user'"
    ).fetchone() == ("invalid_user", 1)
    connection.close()

    _, connection = _find_store(
        collections_dir,
        ratings_path,
        max_users=4,
        refresh=True,
        refresh_cycle_id="next-refresh-run",
    )
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'too_large'"
    ).fetchone() == ("pending", 0)
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'invalid_user'"
    ).fetchone() == ("pending", 0)
    connection.close()


def test_parse_collection_items_extracts_user_level_fields():
    content = b"""<?xml version='1.0'?>
    <items username='alice' totalitems='1'>
      <item objecttype='thing' objectid='224517' subtype='boardgame' collid='42'>
        <name type='primary'>Brass: Birmingham</name>
        <originalname>Brass: Birmingham</originalname>
        <yearpublished>2018</yearpublished>
        <status own='1' prevowned='0' fortrade='0' want='0' wanttoplay='1'
          wanttobuy='0' wishlist='1' wishlistpriority='3' preordered='0'
          lastmodified='2026-11-01 12:00:00'/>
        <numplays>12</numplays>
        <stats><rating value='6.75'/></stats>
        <comment>Great game</comment>
        <conditiontext>Like New</conditiontext>
      </item>
    </items>"""

    result = get_user_collections._parse_collection_items(content, "alice")

    assert result.kind == "ready"
    assert result.items == [
        {
            "username": "alice",
            "game_id": 224517,
            "collection_id": 42,
            "object_type": "thing",
            "subtype": "boardgame",
            "name": "Brass: Birmingham",
            "original_name": "Brass: Birmingham",
            "year_published": 2018,
            "own": 1,
            "previously_owned": 0,
            "for_trade": 0,
            "want": 0,
            "want_to_play": 1,
            "want_to_buy": 0,
            "wishlist": 1,
            "wishlist_priority": 3,
            "preordered": 0,
            "last_modified": "2026-11-01 12:00:00",
            "num_plays": 12,
            "rating": 6.75,
            "comment": "Great game",
            "condition_text": "Like New",
        }
    ]


def test_process_batch_requeues_pending_users_and_saves_ready_items(
    tmp_path: Path, monkeypatch
):
    connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(connection)
    connection.execute(
        """
        INSERT INTO collection_users (
            username, rating_count, selection_rank, cumulative_rating_count,
            total_rating_count, coverage_percent, status, updated_at
        ) VALUES ('alice', 1, 1, 1, 1, 100, 'pending', 'now')
        """
    )
    monkeypatch.setattr(get_user_collections, "MIN_REQUEST_INTERVAL_SECONDS", 0)
    responses = iter(
        [
            _response(
                202,
                b"<message>Your request has been accepted and will be processed.</message>",
            ),
            _response(
                200,
                b"""
                <items>
                  <item objectid='224517' collid='42'><status own='1'/></item>
                  <item objectid='224517' collid='43'><status own='0'/></item>
                  <item objectid='224517' collid='42'><status own='1'/></item>
                </items>
                """,
            ),
        ]
    )

    failed = get_user_collections._process_batch(
        connection,
        get_user_collections._load_collection_user_batch(connection, 100),
        sleep_fn=lambda _seconds: None,
        monotonic_fn=lambda: 0,
        request_fn=lambda _username: next(responses),
    )

    assert failed == 0
    assert connection.execute(
        "SELECT status, attempts FROM collection_users WHERE username = 'alice'"
    ).fetchone() == ("complete", 2)
    assert connection.execute(
        """
        SELECT username, game_id, collection_id, own
        FROM user_collection_items
        ORDER BY collection_id
        """
    ).fetchall() == [
        ("alice", 224517, 42, 1),
        ("alice", 224517, 42, 1),
        ("alice", 224517, 43, 0),
    ]
    connection.close()


def test_process_batch_logs_compact_progress_counts(tmp_path: Path, caplog):
    connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(connection)
    connection.executemany(
        """
        INSERT INTO collection_users (
            username, rating_count, selection_rank, cumulative_rating_count,
            total_rating_count, coverage_percent, status, updated_at
        ) VALUES (?, 1, ?, ?, 5, 100, ?, 'now')
        """,
        [
            ("alice", 1, 1, "pending"),
            ("bob", 2, 2, "pending"),
            ("carol", 3, 3, "queued"),
            ("dave", 4, 4, "complete"),
            ("eve", 5, 5, "too_large"),
        ],
    )
    responses = iter(
        [
            _response(200, b"<items><item objectid='1'/></items>"),
            _response(
                202,
                b"<message>Your request has been accepted and will be processed.</message>",
            ),
            _response(
                200,
                b"<message>Collection exceeds maximum export size</message>",
            ),
            _response(200, b"<items><item objectid='2'/></items>"),
        ]
    )

    caplog.set_level(logging.INFO, logger=get_user_collections.logger.name)
    get_user_collections._process_batch(
        connection,
        [
            {
                "username": username,
                "selection_rank": rank,
                "status": status,
                "attempts": 0,
            }
            for username, rank, status in [
                ("alice", 1, "pending"),
                ("bob", 2, "pending"),
                ("carol", 3, "queued"),
                ("dave", 4, "complete"),
                ("eve", 5, "too_large"),
            ]
        ],
        sleep_fn=lambda _seconds: None,
        monotonic_fn=lambda: 0,
        request_fn=lambda _username: next(responses),
    )

    progress_lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("total=")
    ]
    assert progress_lines == [
        "total=5 complete=2 failed=1 retry_queued=1",
        "total=5 complete=2 failed=1 retry_queued=2",
        "total=5 complete=2 failed=2 retry_queued=1",
        "total=5 complete=3 failed=2 retry_queued=0",
    ]
    connection.close()


def test_classify_response_handles_bgg_pending_and_oversized_messages():
    pending = get_user_collections._classify_response(
        _response(
            202,
            b"<message>Your request has been accepted and will be processed.</message>",
        ),
        "alice",
    )
    too_large = get_user_collections._classify_response(
        _response(200, b"<message>Collection exceeds maximum export size</message>"),
        "alice",
    )
    invalid_user = get_user_collections._classify_response(
        _response(200, b"<message>Invalid username specified</message>"),
        "alice",
    )

    assert pending.kind == "pending"
    assert too_large.kind == "too_large"
    assert invalid_user.kind == "invalid_user"


def test_process_batch_marks_invalid_user_terminal_and_does_not_retry(
    tmp_path: Path,
):
    connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(connection)
    connection.execute(
        """
        INSERT INTO collection_users (
            username, rating_count, selection_rank, cumulative_rating_count,
            total_rating_count, coverage_percent, status, updated_at
        ) VALUES ('invalid', 1, 1, 1, 1, 100, 'pending', 'now')
        """
    )

    failed = get_user_collections._process_batch(
        connection,
        get_user_collections._load_collection_user_batch(connection, 100),
        sleep_fn=lambda _seconds: None,
        monotonic_fn=lambda: 0,
        request_fn=lambda _username: _response(
            200, b"<message>Invalid username specified</message>"
        ),
    )

    assert failed == 0
    assert connection.execute(
        "SELECT status, last_error FROM collection_users WHERE username = 'invalid'"
    ).fetchone() == ("invalid_user", "Invalid username specified")
    assert get_user_collections._load_collection_user_batch(connection, 100) == []
    connection.close()


def test_reset_failed_users_does_not_reset_invalid_users(tmp_path: Path):
    connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(connection)
    connection.executemany(
        """
        INSERT INTO collection_users (
            username, rating_count, selection_rank, cumulative_rating_count,
            total_rating_count, coverage_percent, status, updated_at
        ) VALUES (?, 1, ?, ?, 2, 100, ?, 'now')
        """,
        [("invalid", 1, 1, "invalid_user"), ("retryable", 2, 2, "failed")],
    )

    get_user_collections._reset_failed_users(connection)

    assert connection.execute(
        "SELECT username, status FROM collection_users ORDER BY selection_rank"
    ).fetchall() == [("invalid", "invalid_user"), ("retryable", "pending")]
    connection.close()


def test_classify_response_uses_retry_after_for_rate_limits():
    rate_limited = get_user_collections._classify_response(
        _response(
            429,
            b"<error><message>Rate limit exceeded.</message></error>",
            headers={"Retry-After": "45"},
        ),
        "alice",
    )

    assert rate_limited.kind == "transient"
    assert rate_limited.retry_after_seconds == 45.0


def test_429_applies_global_cooldown_before_next_request(tmp_path: Path, monkeypatch):
    connection = duckdb.connect(str(tmp_path / "collections.duckdb"))
    get_user_collections._initialize_collection_store(connection)
    connection.executemany(
        """
        INSERT INTO collection_users (
            username, rating_count, selection_rank, cumulative_rating_count,
            total_rating_count, coverage_percent, status, updated_at
        ) VALUES (?, 1, ?, ?, 2, 100, 'pending', 'now')
        """,
        [("alice", 1, 1), ("bob", 2, 2)],
    )
    monkeypatch.setattr(get_user_collections, "MIN_REQUEST_INTERVAL_SECONDS", 0)

    clock = [0.0]
    sleeps: list[float] = []

    def monotonic() -> float:
        return clock[0]

    def sleep_for(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    responses = iter(
        [
            _response(
                429,
                b"<error><message>Rate limit exceeded.</message></error>",
            ),
            _response(200, b"<items><item objectid='2'/></items>"),
            _response(200, b"<items><item objectid='1'/></items>"),
        ]
    )
    requested_users: list[str] = []

    get_user_collections._process_batch(
        connection,
        get_user_collections._load_collection_user_batch(connection, 100),
        sleep_fn=sleep_for,
        monotonic_fn=monotonic,
        request_fn=lambda username: (
            requested_users.append(username) or next(responses)
        ),
    )

    assert requested_users == ["alice", "bob", "alice"]
    assert sleeps == [30.0]
    connection.close()
