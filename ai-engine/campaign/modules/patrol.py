"""Patrol — guard NPCs walk around outside combat (the module stops them once a fight starts)."""

from campaign.modules.registry import ModuleIntegration, NpcContext, register


def on_npc(ctx: NpcContext) -> None:
    npc = ctx.npc
    if npc.get("npc_type") != "guard":
        return
    # Patrol follows a drawn path, not waypoint names; without one the token wanders.
    ctx.prototype_token.setdefault("flags", {})["patrol"] = {"enablePatrol": True}


register(ModuleIntegration(module_id="patrol", on_npc=on_npc))
