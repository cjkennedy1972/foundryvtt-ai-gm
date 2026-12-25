"""Encounter data that belongs to the token's synthetic actor in Foundry."""

TOKEN_STATE = """
const scene = game.scenes.active ?? game.scenes.viewed;
if (!scene) return null;
return Object.fromEntries(scene.tokens.map(t => {
    const a = t.actor;
    const hp = a?.system?.attributes?.hp;
    return [t.id, {hp: hp?.value, maxHp: hp?.max, conditions: Array.from(a?.statuses ?? []),
        xp: a?.system?.details?.xp?.value, cr: a?.system?.details?.cr}];
}));
"""
