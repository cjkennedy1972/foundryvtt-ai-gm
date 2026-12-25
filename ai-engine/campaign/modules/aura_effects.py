"""Aura Effects (`auraeffects` 2.4) — spell and hazard zones.

The installed module renders auras from ActiveEffects of type
``auraeffects.aura`` on the actor (system.distanceFormula etc., read from
its AuraActiveEffectData), not from prototype-token flags. Each NPC aura
becomes one such effect.
"""

from campaign.modules.registry import ModuleIntegration, NpcContext, register


def on_npc(ctx: NpcContext) -> None:
    """Turn aura-creating spells/abilities into auraeffects ActiveEffects."""
    for aura in ctx.npc.get("auras", []) or []:
        if isinstance(aura, str):
            name, radius = aura, 10
        elif isinstance(aura, dict):
            name = aura.get("name") or aura.get("label") or "Aura"
            radius = aura.get("radius", aura.get("r", aura.get("distance", 10)))
        else:
            continue
        ctx.effects.append({
            "name": str(name),
            "type": "auraeffects.aura",
            "img": "icons/svg/aura.svg",
            "system": {
                "distanceFormula": str(radius),
                "applyToSelf": True,
                "showRadius": True,
            },
        })


register(ModuleIntegration(module_id="auraeffects", on_npc=on_npc))
