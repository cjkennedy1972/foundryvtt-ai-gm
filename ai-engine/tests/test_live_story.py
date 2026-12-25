import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from actions.dispatcher import ActionDispatcher
from evals import live
from foundry.chat_listener import ChatListener


def test_live_cli_uses_real_context_without_dispatch(monkeypatch, tmp_path):
    scenario = Path(live.__file__).parent / "live_scenarios" / "flooded_temple.json"
    model = MagicMock(model="offline-test", conversation_history=[])
    model.generate = AsyncMock(side_effect=[{"actions": actions} for actions in [
        [{"type": "narrate", "text": "Jamir watches."}],
        [{"type": "narrate", "text": "Roll Perception."}],
        [{"type": "narrate", "text": "With a 20, you notice a ripple."}],
        [{"type": "move_token", "token_id": "grazen", "x": 500, "y": 400}],
        [{"type": "skill_check", "skill": "Investigation"}],
        [{"type": "narrate", "text": "Light blooms."}],
        [{"type": "narrate", "text": "Your fire bolt hits."}],
    ]])
    model.close = AsyncMock()
    monkeypatch.setattr(live, "LLMManager", lambda: model)
    context = AsyncMock(side_effect=ChatListener._turn_context)
    monkeypatch.setattr(ChatListener, "_turn_context", lambda self, line: context(self, line))
    execute = AsyncMock()
    monkeypatch.setattr(ActionDispatcher, "execute", execute)
    monkeypatch.setattr(ActionDispatcher, "execute_batch", execute)
    output = tmp_path / "report.json"
    assert live.main(["--scenarios", str(scenario), "--output", str(output)]) == 1
    result, = json.loads(output.read_text())
    assert result["model"] == "offline-test" and result["failed"] == 2
    assert result["visual_use"]["score"] == 0.5
    assert result["turns"][3]["actions"][0]["token_id"] == "grazen"
    assert context.await_count == model.generate.await_count == 7
    for call in model.generate.await_args_list:
        text = call.kwargs["extra_context"]
        assert all(word in text for word in ["Flooded Temple", "two hidden pits", "Grazen", "Aria", "Jamir"])
    contexts = [call.kwargs["extra_context"] for call in model.generate.await_args_list]
    assert "Controlled by players: Grazen, Aria" in contexts[1]
    assert "Never roll for them" in contexts[6]
    assert "Perception skill_check" in contexts[1]
    assert "door_id: west" in contexts[3] and "door_id: east" in contexts[3]
    assert "Investigation skill_check" in contexts[4]
    assert "Active search this turn" not in contexts[2]
    assert "Resolve this roll now" in contexts[2]
    assert "both adjacent leaves" in contexts[3]
    assert "Stop before casting" in contexts[6]
    execute.assert_not_awaited()
    model.close.assert_awaited_once()
