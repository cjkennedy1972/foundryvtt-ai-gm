"""Encounter data that belongs to the token's synthetic actor in Foundry."""

import json

TOKEN_STATE = """
const scene = game.scenes.active ?? game.scenes.viewed;
if (!scene) return null;
return Object.fromEntries(scene.tokens.map(t => {
    const a = t.actor;
    const hp = a?.system?.attributes?.hp;
    return [t.id, {actorUuid: a?.uuid, actorName: a?.name, actorType: a?.type, hasPlayerOwner: a?.hasPlayerOwner, boss: !!a?.flags?.aigm?.boss, hidden: t.hidden, hp: hp?.value, maxHp: hp?.max, conditions: Array.from(a?.statuses ?? []),
        xp: a?.system?.details?.xp?.value, cr: a?.system?.details?.cr}];
}));
"""


def award_xp(encounter_id: str, token_ids: list, total: int) -> str:
    """Update each distinct player sheet and its encounter receipt together."""
    return f"""
const encounter = game.combat?.id;
const expected = {json.dumps(encounter_id)};
if (!encounter || (expected && expected !== encounter)) return null;
const scene = game.scenes.active ?? game.scenes.viewed;
const players = new Map();
for (const id of {json.dumps(token_ids)}) {{
    const actor = game.actors.get(scene?.tokens.get(id)?.actor?.id);
    if (actor?.type === "character" && actor.hasPlayerOwner) players.set(actor.id, actor);
}}
if (!players.size) return null;
const share = Math.floor({int(total)} / players.size);
const unpaid = [...players.values()].filter(a => a.flags.world?.aiGmXpEncounter !== encounter);
if (!share || !unpaid.length) return null;
await Actor.updateDocuments(unpaid.map(a => ({{
    _id: a.id,
    "system.details.xp.value": Number(a.system.details.xp.value ?? 0) + share,
    "flags.world.aiGmXpEncounter": encounter
}})));
return {{share, names: unpaid.map(a => a.name)}};
"""
