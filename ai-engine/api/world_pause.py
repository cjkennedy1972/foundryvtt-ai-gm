"""Confirm the world's pause state before announcing a successful resume."""


async def set_world_pause(foundry, paused: bool) -> None:
    if foundry is None:
        raise ConnectionError("Foundry is unavailable")
    target = "true" if paused else "false"
    reply = await foundry.execute_js(
        f"if(game.paused !== {target}){{await game.togglePause({target},true);}}"
        f"return game.paused === {target};"
    )
    if isinstance(reply, dict) and (reply.get("result") is False or reply.get("error")):
        raise ConnectionError("Foundry did not confirm the pause change")
