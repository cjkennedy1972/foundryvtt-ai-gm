import asyncio
from unittest.mock import AsyncMock, MagicMock
import pytest
from scene import exploration as ex


@pytest.mark.asyncio
async def test_watch_settles_and_resets_on_pause(monkeypatch, caplog):
    playing = AsyncMock(return_value=False)
    e = ex.Exploration(MagicMock(), playing)
    e._room["a"] = "Inn"
    e._at["a"] = (0, 0)
    e._moved = True

    async def move_once(delay):
        if not moved:
            moved.append(True)
            e._moved = True

    moved = []
    monkeypatch.setattr(
        ex, "asyncio", MagicMock(sleep=move_once, create_task=asyncio.create_task)
    )
    await e._watch()
    assert not e._at and not e._room and playing.await_count == 1
    e._moved = True
    playing.side_effect = OSError("offline")
    await e._watch()
    assert "Could not follow" in caplog.text
    e._beats.append("footsteps")
    e.on_beat = AsyncMock(side_effect=OSError("busy"))
    await e._tell()
    assert e.pending and "could not describe" in caplog.text
    for data in ({"whisper": ["x"]}, {"isRoll": False}):
        await e._on_chat_event({"data": {"eventType": "create", "data": data}})
    assert e.take_beats().count("footsteps") == 1


@pytest.mark.asyncio
async def test_rejected_save_retries_documents_and_flags():
    fc = MagicMock()
    fc.execute_js = AsyncMock(side_effect=[{"result": False}, {"result": True}])
    e = ex.Exploration(fc, AsyncMock())
    await e._save("a", {"dangers.pit": "found"}, [dict(kind="drawing", ids=["mark"])])
    data = {}
    e._recall("a", data)
    assert data["explored"]["dangers"]["pit"] == "found"
    await e._save("a", {"dangers.door": "found"}, [dict(kind="door", ids=["gate"])])
    script = fc.execute_js.await_args.args[0]
    assert '"mark"' in script and '"gate"' in script and not e._unsaved


def test_save_acknowledges_only_matching_trap_and_keeps_unspoken_beat():
    e = ex.Exploration(MagicMock(), AsyncMock())
    e._beats.extend(
        [
            "environmental_save [token_id: a]",
            "environmental_save [token_id: b]",
            "smoke",
        ]
    )
    e.take_beats(retain=True)
    e.acknowledge(
        [
            dict(type="environmental_save", success=True),
            dict(
                type="environmental_save",
                success=True,
                _audit={"params": '{"target_token_ids":["b"]}'},
            ),
        ]
    )
    remaining = e.take_beats()
    assert (
        "token_id: b" not in remaining
        and "token_id: a" in remaining
        and "smoke" in remaining
    )
    assert e._harm({"detail": "  Dex   save "}) == " (Dex save)"
    assert "20d6" in e._harm({"detail": "", "label": "250 ft pit"})
