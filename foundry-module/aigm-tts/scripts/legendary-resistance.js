/**
 * Legendary Resistance for saves that midi-qol rolls, such as a boss's save against a player's spell.
 * midi-qol has no support for it, so the failed save would simply stand.
 *
 * midi-qol runs the spell on the caster's client, which cannot update the boss: that client asks the
 * GM's to spend a use, then marks the save as made before damage and effects are applied.
 * The engine's own saves follow the same rule in ai-engine/foundry/scripts.py (_LEGENDARY_RESISTANCE).
 */

let queue = Promise.resolve();

/** GM client: answer one request at a time, so two spells landing together can't both be resisted with one use. */
export function resist(request) {
  const answer = queue.then(() => spend(request));
  queue = answer.catch(() => {});
  return answer;
}

/** Spend a use if this failed save is worth one. Any player's client may ask, so check everything. */
async function spend({ tokenUuid, damage, savedMultiplier, lasting }) {
  const token = await fromUuid(tokenUuid);
  const actor = token?.actor;
  const { value, max } = actor?.system?.resources?.legres ?? {};
  const hp = actor?.system?.attributes?.hp?.value ?? 0;
  if (!value || hp <= 0) return false;
  if (!lasting) {
    const parts = damage.map((d) => ({ ...d, properties: new Set(d.properties) }));
    const amount = (multiplier) => (multiplier ? actor.calculateDamage(parts, { multiplier })?.amount ?? 0 : 0);
    if (amount(1) - amount(savedMultiplier) < hp / 4) return false;
  }
  await actor.update({ "system.resources.legres.spent": max - value + 1 });
  // Spoken as "GM", which the engine never takes for a player's message.
  const name = foundry.utils.escapeHTML(token.name);
  await ChatMessage.create({
    content: `<b>${name}</b> fails the save, but succeeds with <b>Legendary Resistance</b>!`,
    speaker: { alias: "GM" },
    whisper: token.hidden ? ChatMessage.getWhisperRecipients("GM").map((u) => u.id) : [],
  });
  return true;
}

/** Caster's client: midi-qol awaits this after the saves are rolled and before it shows or applies them. */
export async function checkSaves(workflow, askGM) {
  const activity = workflow.saveActivity;
  if (!activity?.save || !game.users.activeGM) return;
  // A weapon's rider save (poison on a bite) gates the other damage, not the hit itself.
  const rolls = (activity === workflow.activity ? workflow.damageRolls : workflow.otherDamageRolls) ?? [];
  const damage = rolls.map((r) => ({
    value: r.total, type: r.options?.type, properties: [...(r.options?.properties ?? [])],
  }));
  const request = {
    damage,
    savedMultiplier: { full: 1, half: 0.5 }[activity.damage?.onSave] ?? 0,
    // A cantrip's rider is never worth a use; a save with no damage at all is always about something lasting.
    lasting: !damage.length || (activity.item?.system.level !== 0 && [...(activity.effects ?? [])].some((e) => !e.onSave)),
  };
  for (const target of [...workflow.failedSaves]) {
    const token = target.document ?? target;
    if (!token.actor?.system?.resources?.legres?.value) continue;
    if (!(await askGM({ ...request, tokenUuid: token.uuid }))) continue;
    workflow.saves.add(target);
    workflow.failedSaves.delete(target);
    const shown = workflow.saveDisplayData?.find((d) => d.id === token.id);
    if (shown) {
      shown.saveSymbol = shown.saveSymbol.replace("fa-xmark", "fa-check");
      shown.saveClass = "success";
    }
  }
}
