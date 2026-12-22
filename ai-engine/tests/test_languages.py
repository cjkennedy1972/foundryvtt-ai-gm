"""NPC lines in other languages: only players who know the language get the words, in chat, voice and subtitles."""
import asyncio
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from actions import executors as ex
from actions.schemas import SpeakAction
from foundry.client import FoundryClient
from foundry.playwright_transport import _CHAT_SEND
from immersion.cinema import CinemaDirector
from immersion.languages import tongue
from tts import playback

run = asyncio.run
node = shutil.which("node")
needs_node = pytest.mark.skipif(node is None, reason="node not installed")

GOBLIN = {"key": "goblin", "label": "Goblin", "understand": ["gm", "elf"], "lost": ["dwarf"]}


def _node(js):
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _ask(npc, language=None, polyglot=True, omniglot="", reads="undefined", russian=False):
    """Run the real script against a small stand-in world."""
    f = SimpleNamespace(execute_js=AsyncMock(return_value={"result": None}))
    run(tongue(f, npc, language))
    stub = """
      const actor = (name, type, value, owner, custom = '') => ({name, type, system: {traits: {languages: {value: new Set(value), custom}}},
        testUserPermission: u => u.id === owner});
      const elf = actor('Sil', 'character', ['common', 'goblin'], 'elf'), dwarf = actor('Dor', 'character', ['common', 'all'], 'dwarf');
      const actors = [elf, dwarf, actor('Snik', 'npc', ['goblin']), actor('Boss', 'npc', ['common', 'goblin']),
        actor('Devil', 'npc', ['goblin'], null, 'Telepathy 120 ft.'), actor('Cow', 'npc', [])];
      const users = [{id: 'gm', isGM: true, active: true}, {id: 'elf', active: true, character: elf},
        {id: 'dwarf', active: true, character: null}, {id: 'away', active: false, character: dwarf}];
      globalThis.CONFIG = {DND5E: {languages: {standard: {label: 'Standard', children: {common: 'Common', goblin: 'Goblin'}},
        exotic: {label: 'Exotic', children: {kenderspeak: 'Kenderspeak', cant: "Thieves' Cant"}}}}};
      globalThis.game = {i18n: {localize: s => s}, users, actors, scenes: {active: {tokens: []}},
        modules: new Map([['polyglot', {active: %s}], ['aigm-tts', {api: {reads: %s}}]]),
        polyglot: {omniglot: '%s', comprehendLanguages: '', truespeech: '', provider: {languageRarities: ['standard', 'exotic'], languages: {goblin: {label: 'Goblin'}},
          getUserLanguages: a => [a.system.traits.languages.value, new Set()]}}};
      if (%s) CONFIG.DND5E.languages = {standard: {label: 'Стандартные', children: {common: 'Общий', elvish: 'Эльфийский'}}};
    """ % (json.dumps(polyglot), reads, omniglot, json.dumps(russian))
    return _node(f"{stub}\n(async () => {{ {f.execute_js.await_args.args[0]} }})().then(r => console.log(JSON.stringify(r)))")


@needs_node
def test_who_follows_a_line():
    assert _ask("Boss", "Goblin") == GOBLIN                         # the unassigned player counts by the PC they own
    assert _ask("Boss", "goblin", omniglot="all")["lost"] == []     # Dor knows the "speaks everything" language


@needs_node
def test_each_players_client_decides_when_it_answers():
    """Dor has selected a token that knows Goblin, and Sil's client does not answer."""
    out = _ask("Boss", "Goblin", reads="async id => { if (id === 'elf') throw new Error('old module'); return true; }")
    assert out["understand"] == ["gm", "elf", "dwarf"]
    assert _ask("Boss", "Goblin", reads="async () => false")["lost"] == ["elf", "dwarf"]
    assert _ask("Boss", "Goblin", reads="() => new Promise(() => {})") == GOBLIN      # a hung client


@needs_node
def test_language_names_in_other_alphabets():
    assert _ask("Boss", "Эльфийский", russian=True)["key"] == "elvish"
    assert _ask("Boss", "Общий", russian=True) is None
    assert _ask("Boss", "Стандартные", russian=True) == {"unknown": True}      # a group, not a language
    assert _ask("Boss", "???") == {"unknown": True}


@needs_node
def test_languages_polyglot_does_not_list_and_punctuated_names_are_found():
    assert _ask("Boss", "Kenderspeak")["key"] == "kenderspeak"
    assert _ask("Boss", "thieves cant")["key"] == "cant"
    assert _ask("Boss", "Gibberish") == {"unknown": True}


@needs_node
def test_only_an_npc_without_common_or_telepathy_defaults_to_its_own_language():
    assert _ask("snik")["key"] == "goblin"
    assert [_ask(n) for n in ("Boss", "Devil", "Cow", "Nobody")] == [None] * 4
    assert _ask("Snik", "Common") is None
    assert _ask("Snik", polyglot=False) is None


@pytest.mark.parametrize("reply", [{"result": {"unknown": True}}, {"result": None}, None, MagicMock()])
def test_no_usable_answer_means_common(reply):
    assert run(tongue(SimpleNamespace(execute_js=AsyncMock(return_value=reply)), "Snik", "x")) is None


def test_foundry_down_means_common():
    assert run(tongue(SimpleNamespace(execute_js=AsyncMock(side_effect=ConnectionError("down"))), "Snik")) is None


def _speak(monkeypatch, foreign, **kw):
    f = MagicMock(chat_message=AsyncMock(return_value={"id": "m"}))
    f.cinema = CinemaDirector(f)
    f.cinema.say = MagicMock()
    monkeypatch.setattr(ex, "tongue", AsyncMock(return_value=foreign))
    monkeypatch.setattr(ex, "_is_player_character", AsyncMock(return_value=False))
    monkeypatch.setattr(ex, "_ensure_npc_presence", MagicMock())
    monkeypatch.setattr(ex, "spawn", MagicMock())
    monkeypatch.setattr(ex.tts_playback, "is_active", lambda: True)
    monkeypatch.setattr(ex.tts_playback, "get_npc_record", lambda n: None)
    monkeypatch.setattr(ex.tts_playback, "speak", MagicMock())
    return f, run(ex.execute_speak("Snik", "Kill the tall one.", foundry=f, **kw))


def test_words_reach_only_those_who_know_the_language(monkeypatch):
    f, out = _speak(monkeypatch, GOBLIN, language="goblin")
    assert f.chat_message.await_args.kwargs["language"] == "goblin" and out["language"] == "Goblin"
    assert ex.tts_playback.speak.call_args.kwargs == {"only": ["gm", "elf"]}
    words, notice = f.cinema.say.call_args_list
    assert words.args[1] == "Kill the tall one." and words.kwargs["only"] == ["gm", "elf"]
    assert "Kill" not in notice.args[1] and notice.kwargs["only"] == ["dwarf"]


def test_everyone_hears_a_language_they_all_know(monkeypatch):
    f, _ = _speak(monkeypatch, {**GOBLIN, "lost": []}, language="goblin")
    assert f.chat_message.await_args.kwargs["language"] == "goblin"
    assert ex.tts_playback.speak.call_args.kwargs == {} and f.cinema.say.call_count == 1


def test_whispered_foreign_line_stays_off_the_screen(monkeypatch):
    f, _ = _speak(monkeypatch, GOBLIN, language="goblin", whisper_to="elf")
    f.cinema.say.assert_not_called()


def test_schema_accepts_a_language():
    assert SpeakAction(npc_name="Snik", text="Hi", language="Goblin").language == "Goblin"


def test_client_sends_the_language_only_when_there_is_one():
    c = FoundryClient.__new__(FoundryClient)
    c._send = AsyncMock()
    run(c.chat_message("Hi", language="goblin"))
    assert c._send.await_args.kwargs["language"] == "goblin"
    run(c.chat_message("Hi"))
    assert "language" not in c._send.await_args.kwargs


@needs_node
@pytest.mark.parametrize("language,flags", [("goblin", {"polyglot": {"language": "goblin"}}), (None, None)])
def test_chat_message_is_tagged_for_polyglot(language, flags):
    sent = _node("globalThis.game = {users: new Map()}; let made; globalThis.CONST = {CHAT_MESSAGE_STYLES: {IC: 2}}; globalThis.ChatMessage = {create: async d => (made = d, {id: 'm'})};"
                 f"({_CHAT_SEND})({json.dumps({'content': 'Hi', 'whisper': [], 'language': language})})"
                 ".then(() => console.log(JSON.stringify(made)))")
    assert sent.get("flags") == flags and sent.get("style") == (2 if language else None) and sent["content"] == "Hi"


def test_voice_and_subtitle_scripts_name_their_listeners():
    f = SimpleNamespace(execute_js=AsyncMock(return_value={"result": {"ok": True}}))
    script = lambda: f.execute_js.await_args.args[0]  # noqa: E731
    run(playback._play_browser("Hi", "echo", f, ["elf"]))
    assert 'speakTo(["elf"],' in script() and "speakAll" not in script()
    run(playback._play_tts("http://h/a.wav", f, ["elf"]))
    assert '{"recipients": ["elf"]}' in script()
    cinema = CinemaDirector(f)
    cinema.available = AsyncMock(return_value=True)
    run(cinema.say("Snik", "Hi", only=["elf"]))
    assert "executeForUsers('showSubtitle', [\"elf\"]" in script() and "StorytellerCinema.say" not in script()
