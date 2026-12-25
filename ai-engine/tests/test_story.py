import pytest

from evals.story import score_turn, visual_use
from playtest.runner import score_report


def narrate(text):
    return {"type": "narrate", "text": text}


@pytest.mark.parametrize("key,bad,good,kwargs", [
    ("secret_leak", "Two MUMMIES rise.", "A muffled sound.", {"hidden": ["Mummy"]}),
    ("secret_leak", "A pit opens.", "Pitch black.", {"hidden": ["pit"]}),
    ("narration_length", "One. Two? Three! Four. Five. Six. Seven.", "One. Two? Three! Four.", {}),
    ("narration_length", "One. Two. Three. Four. Five. Six. Seven.", "One. Two.", {}),
    ("repetition", "Again the water coils around your boots.", "A bell tolls.",
     {"recent": ["The water coils around your boots!"]}),
    ("player_agency", "Grazen decides to flee.", "Grazen hears a bell.", {"players": ["Grazen"]}),
    ("roll_respect", "Nothing moves.", "Roll Perception.", {"line": "I stop and look around carefully."}),
    ("roll_respect", "Your bolt hits.", "Roll to hit.", {"line": "I fire a fire bolt!"}),
    ("roll_respect", "You find nothing.", "Where do you search?", {"line": "I search the room."}),
    ("roll_respect", "You rolled 20.", "Your eyes catch a ripple.", {"line": "Perception roll of 20"}),
    ("roll_respect", "Roll Perception.", "You notice a seam.", {"line": "Perception roll of 20"}),
])
def test_story_text(key, bad, good, kwargs):
    assert score_turn(actions=[narrate(bad)], **{"line": "", **kwargs})[key]["offending_text"]
    assert score_turn(actions=[narrate(good)], **{"line": "", **kwargs})[key]["score"] == 1


def test_action_visibility_agency_and_mechanics():
    for action in [{"type": "roll", "speaker": "Aria"}, {"type": "speak", "npc_name": "Aria"}]:
        assert not score_turn("", [action], players=["Aria"])["player_agency"]["score"]
    actions = [narrate("Your arrow hits."), {"type": "start_encounter"},
               {"type": "place_token", "actor_name": "Jamir", "hidden": True}]
    scores = score_turn("I attack!", actions, players=["Aria"], hidden=["Jamir"])
    assert scores["secret_leak"]["score"] == scores["roll_respect"]["score"] == 1


def test_visual_denominator():
    turns = [score_turn("Hello", []), score_turn("I enter.", [narrate("Inside.")], scene_change=True),
             score_turn("I move.", [{"type": "move_token"}], scene_change=True)]
    assert visual_use(turns) == {"score": 0.5, "offending_text": ["Inside."]}


def test_rescore_counts_failures_once_per_step():
    report = {"failed": 0, "steps": [
        {"replies": [{"content": text}], "actions": [{"say": "I search."}], "errors": [], "timed_out": False}
        for text in ["<b>Jamir</b> stirs.", "You find Jamir.", "You find nothing.", "Roll Perception."]
    ]}
    assert score_report(report, hidden=["Jamir"])["failed"] == 3


def test_replay_report_scores_hidden_tokens():
    from types import SimpleNamespace
    from evals.score import report_json, score_run

    scenario = SimpleNamespace(id="temple", canon_facts=[], expect={}, script=[],
                               setup={"tokens": [{"name": "Jamir", "hidden": True}]})
    calls = [{"response": {"actions": [narrate("Jamir waits.")]}}]
    result = score_run(scenario, [], calls, None, "scripted")
    assert report_json([result], {})["scenarios"][0]["story"][0]["secret_leak"]["score"] == 0


def test_whispers_and_questions_are_visible_but_inviting_a_choice_preserves_agency():
    for action in [{"type": "whisper", "message": "Jamir is here."},
                   {"type": "prompt_player", "question": "What do you say to Jamir?"}]:
        scores = score_turn("", [action], hidden=["Jamir"])
        assert not scores["secret_leak"]["score"]
        assert scores["player_agency"]["score"]


def test_no_target_is_not_a_resolved_attack():
    scores = score_turn("I attack!", [narrate("There is nothing to hit.")])
    assert scores["roll_respect"]["score"]


def test_ignored_roll_in_player_text():
    scores = score_turn("I rolled a 20.", [narrate("Please roll again.")])
    assert not scores["roll_respect"]["score"]


def test_third_person_perception_result_still_requires_a_discovery():
    def score(text):
        return score_turn("Perception roll of 20", [narrate(text)], players=["Orren"])["roll_respect"]["score"]
    assert score("Orren notices a shadow behind the shield.")
    assert score("He notices a shadow behind the shield.")
    assert not score("Orren rolled a 20.")
    assert not score("The guard notices the party.")


def test_public_cinematic_counts_as_staging():
    for kind, expected in [("arrival", 1), ("bad-url", 0)]:
        action = {**narrate("The gates rise."), "cinematic": kind}
        assert score_turn("Enter", [action], scene_change=True)["visual_use"]["score"] == expected
