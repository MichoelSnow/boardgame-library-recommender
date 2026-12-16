from __future__ import annotations

import pandas as pd

from scripts.pax_labeling.resolve_existing_pax_titles import (
    MatchingRules,
    clean_raw_publisher,
    load_excluded_title_ids,
    load_manual_fixes_csv,
    normalize_text,
    resolve_matches,
)


def _game(game_id: int, name: str, publisher: str = "kosmos") -> dict:
    return {
        "id": game_id,
        "name": name,
        "yearpublished": 1995,
        "usersrated": 1000,
        "title_norm": name.casefold().replace(":", ""),
        "title_key": name.casefold().replace(":", "").replace(" ", ""),
        "first_publisher_norm": publisher,
        "is_expansion_flag": 0,
    }


def _raw_row(
    *,
    title_id: int = 1,
    title: str = "Catan",
    publisher: str = "Kosmos",
    bgg_id: int | None = None,
) -> dict:
    return {
        "title": title,
        "title_id": title_id,
        "game_id": f"g{title_id}",
        "game_barcode": f"b{title_id}",
        "publisher_name": publisher,
        "bgg_id": bgg_id,
        "created_year": 1996,
        "status": 1,
    }


def _resolve(
    raw_rows: list[dict],
    games: list[dict],
    *,
    bgg_id_fixes: dict[int, int] | None = None,
    title_id_fixes: dict[int, int] | None = None,
    excluded_title_ids: set[int] | None = None,
):
    games_df = pd.DataFrame(games)
    publishers_by_game = {
        int(game["id"]): {str(game["first_publisher_norm"])} for game in games
    }
    return resolve_matches(
        raw_df=pd.DataFrame(raw_rows),
        games_df=games_df,
        publishers_by_game=publishers_by_game,
        versions_by_game={},
        bgg_id_fixes=bgg_id_fixes or {},
        title_id_fixes=title_id_fixes or {},
        title_priors={},
        excluded_title_ids=excluded_title_ids or set(),
        fuzzy_limit=5,
        fuzzy_cutoff=80,
        review_margin=75.0,
        rules=MatchingRules(),
    )


def test_match_input_text_is_normalized_for_matching():
    assert normalize_text("  Café&nbsp;Games  ") == "cafe games"
    assert normalize_text(None) == ""
    assert clean_raw_publisher("Asmodee - DO NOT USE") == "asmodee"


def test_resolver_sends_ambiguous_candidates_to_human_review():
    result_df, review_df = _resolve(
        [_raw_row()],
        [_game(13, "Catan"), _game(14, "Catan")],
    )

    assert result_df.loc[0, "match_confidence"] == "low"
    assert int(result_df.loc[0, "new_bgg_id"]) in {13, 14}
    assert len(review_df) == 1
    assert int(review_df.loc[0, "title_id"]) == 1
    assert {
        int(review_df.loc[0, "candidate_1_id"]),
        int(review_df.loc[0, "candidate_2_id"]),
    } == {13, 14}


def test_resolver_applies_manual_title_and_existing_bgg_overrides(tmp_path):
    fixes_path = tmp_path / "manual_fixes.csv"
    fixes_path.write_text(
        "title_id,bgg_id,old_bgg_id\n1,14,\n,14,13\n",
        encoding="utf-8",
    )
    bgg_fixes, title_fixes = load_manual_fixes_csv(fixes_path)

    result_df, review_df = _resolve(
        [_raw_row(title_id=1), _raw_row(title_id=2, bgg_id=13)],
        [_game(13, "Catan"), _game(14, "Catan: Card Game", "other publisher")],
        bgg_id_fixes=bgg_fixes,
        title_id_fixes=title_fixes,
    )

    assert result_df["new_bgg_id"].astype(int).tolist() == [14, 14]
    assert result_df["new_bgg_name"].tolist() == [
        "Catan: Card Game",
        "Catan: Card Game",
    ]
    assert set(result_df["match_reason"]) == {"manual_title_fix", "manual_bgg_fix"}
    assert set(result_df["match_confidence"]) == {"manual"}
    assert review_df.empty


def test_excluded_title_is_not_matched_or_queued_for_review(tmp_path):
    excluded_path = tmp_path / "excluded_title_ids.csv"
    excluded_path.write_text("title_id\n1\n", encoding="utf-8")
    excluded_ids = load_excluded_title_ids(excluded_path)

    result_df, review_df = _resolve(
        [_raw_row()], [_game(13, "Catan")], excluded_title_ids=excluded_ids
    )

    assert pd.isna(result_df.loc[0, "new_bgg_id"])
    assert result_df.loc[0, "match_confidence"] == "excluded"
    assert bool(result_df.loc[0, "excluded_title_id"])
    assert review_df.empty


def test_publisher_first_fallback_proposes_candidate_for_review():
    raw_df = pd.DataFrame(
        [_raw_row(title="box art alias", publisher="Chip Theory Games")]
    )
    games_df = pd.DataFrame(
        [
            _game(436590, "20 Strong: Solar Sentinels", "chip theory games"),
            _game(999999, "Unrelated Publisher Game", "other publisher"),
        ]
    )

    result_df, review_df = resolve_matches(
        raw_df=raw_df,
        games_df=games_df,
        publishers_by_game={
            436590: {"chip theory games"},
            999999: {"other publisher"},
        },
        versions_by_game={},
        bgg_id_fixes={},
        title_id_fixes={},
        title_priors={},
        excluded_title_ids=set(),
        fuzzy_limit=5,
        fuzzy_cutoff=90,
        review_margin=75.0,
        rules=MatchingRules(),
        publisher_first_fallback=True,
        publisher_first_max_candidates=50,
        publisher_first_title_score_threshold=95.0,
        publisher_first_margin_threshold=60.0,
    )

    assert int(result_df.loc[0, "new_bgg_id"]) == 436590
    assert bool(result_df.loc[0, "used_publisher_first_fallback"])
    assert result_df.loc[0, "match_reason"] == "publisher_first_fallback"
    assert review_df["new_bgg_id"].astype(int).tolist() == [436590]
