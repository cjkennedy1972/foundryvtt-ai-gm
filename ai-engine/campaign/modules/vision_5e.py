"""Vision 5e — darkvision/blindsight/tremorsense/truesight from NPC senses."""

from campaign.modules.registry import ModuleIntegration, NpcContext, register


def on_npc(ctx: NpcContext) -> None:
    senses = ctx.npc.get("senses")
    if not senses:
        return
    ctx.system.setdefault("attributes", {})["senses"] = {
        "ranges": {k: senses.get(k, 0) for k in ("darkvision", "blindsight", "tremorsense", "truesight")},
        "units": "ft",
    }


register(ModuleIntegration(module_id="vision-5e", on_npc=on_npc))
