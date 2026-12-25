"""Run fixed scenes through the configured model without dispatching actions."""

import argparse
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from evals.harness import MockDatabase, MockFoundryClient, MockStateTracker, build_listener
from evals.replay import _make_usage_tracker
from evals.scenario import load_scenario
from evals.story import failed, score_turn, visible_text, visual_use
from llm.manager import LLMManager


async def run_scene(scenario, model):
    setup = scenario.setup
    scene = setup["scene"]
    tokens = setup["tokens"]
    players = setup["players"]
    actors = [{"name": t["name"], "uuid": "Actor." + t["id"],
               "type": "character" if t["name"] in players else "npc"} for t in tokens]
    foundry = MockFoundryClient(actors=actors, tokens=tokens, scenes=[scene], scene_name=scene)

    async def details(scene_name=None):
        return {"data": {"name": scene, "tokens": tokens, "walls": setup.get("walls", [])}}

    execute_js = foundry.execute_js

    async def scene_query(code, **kwargs):
        if "s.walls.contents.filter(w=>w.door>0)" in code:
            return {"result": [w for w in setup.get("walls", []) if w.get("door")]}
        if "game.scenes.active" in code and "s.notes.contents" in code:
            return {"result": {**setup.get("map", {}), "walls": setup.get("walls", []), "name": scene,
                               "party": [t for t in tokens if t["name"] in players]}}
        return await execute_js(code, **kwargs)

    foundry.execute_js = scene_query
    foundry.get_scene_details = details
    state = MockStateTracker(scene=scene)
    state.state.current_scene = scene
    state.state.player_actors = {a["name"]: a["uuid"] for a in actors if a["name"] in players}
    listener = build_listener(model, foundry, MockDatabase(), state)
    listener._campaign_loader = SimpleNamespace(
        campaign_scenes=[], get_scene_briefing=lambda _: setup["briefing"],
        get_encounter_context_for_scene=lambda _: "",
    )
    hidden = setup.get("hidden", []) + [t["name"] for t in tokens if t.get("hidden")]
    recent, turns = [], []
    for step in scenario.script:
        line = step["message"]
        context = await listener._turn_context(line)
        message = line if step["event"] == "session_start" else f"{step.get('speaker', players[0])}: {line}"
        response = await model.generate(message, game_state_summary=state.get_snapshot(), extra_context=context)
        actions = response["actions"]
        scores = score_turn(line, actions, hidden=step.get("hidden", hidden),
                            players=[*players, *state.state.player_actors.values()], recent=recent,
                            total=step.get("total"), scene_change=step.get("scene_change", False))
        recent.append(visible_text(actions))
        turns.append({"message": line, "actions": actions, "scores": scores})
    return {"scenario": scenario.id, "model": model.model, "turns": turns,
            "failed": sum(failed(t["scores"]) for t in turns),
            "visual_use": visual_use([t["scores"] for t in turns])}


async def run(paths, output):
    tracker, session = _make_usage_tracker()
    results = []
    for path in paths:
        scenario = load_scenario(path)
        model = LLMManager()
        try:
            model.set_usage_tracker(tracker)
            model.set_usage_context(session, scenario.id)
            model.set_current_scene(scenario.setup["scene"])
            results.append(await run_scene(scenario, model))
        finally:
            await model.close()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {output}")
    return int(any(result["failed"] for result in results))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenarios", nargs="+", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "results" /
                        f"live-{datetime.now():%Y%m%d-%H%M%S}.json")
    args = parser.parse_args(argv)
    return asyncio.run(run(args.scenarios, args.output))


if __name__ == "__main__":
    raise SystemExit(main())
