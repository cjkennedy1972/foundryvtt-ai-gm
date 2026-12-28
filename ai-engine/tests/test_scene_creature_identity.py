"""Scene target selection must work even when the browser is unavailable."""

from foundry.turn_context import creatures_named, is_named


def test_blank_identifier_does_not_match_unnamed_creatures():
    anonymous = {"token_id": "a", "name": "", "uuid": "Actor.a"}
    assert not is_named("  ", "the bandit")
    assert creatures_named("  ", [anonymous]) == []


def test_relative_token_reference_selects_one_of_two_identical_bandits():
    bandits = [{"name": "Bandit", "token_id": tid, "uuid": f"Scene.s.Token.{tid}.Actor.b"}
               for tid in ("a", "b")]
    assert creatures_named("Token.b", bandits) == [bandits[1]]
    assert creatures_named("Token.gone", bandits) == []
    assert creatures_named("Scene.previous.Token.b", bandits) == []
    assert creatures_named("Bandit", bandits) == bandits
