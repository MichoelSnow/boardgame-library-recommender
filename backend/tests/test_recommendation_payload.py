from backend.app import recommender


def test_build_recommendation_payload_adds_score_without_mutating_input():
    record = {
        "id": 42,
        "name": "Test Game",
        "min_players": 1,
    }

    payload = recommender.build_recommendation_payload(record, 0.987)

    assert payload["id"] == 42
    assert payload["name"] == "Test Game"
    assert payload["recommendation_score"] == 0.987
    assert "recommendation_score" not in record
