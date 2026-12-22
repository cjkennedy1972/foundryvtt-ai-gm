"""Languages NPCs speak, through the Polyglot module.

Polyglot turns a chat message tagged with a language into runes for players whose character does not know it. The voice
and the on-screen subtitle would give the meaning away, so this also works out who understands the line; only they get
those in plain words. Does nothing when Polyglot is not active in the world.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Which language a line is in and who follows it. With no language asked for, an NPC that knows languages but not
# Common, and has no telepathy, speaks its first one. Each player's own client says whether Polyglot lets them read it,
# since that depends on the token they have selected. A client that does not answer is judged by its player's character,
# or by the characters they own.
_TONGUE_JS = """
const polyglot = game.modules.get('polyglot')?.active && game.polyglot;
if (!polyglot?.provider) return null;
const asked = %s, name = %s.toLowerCase(), labels = {};
const walk = group => { for (const [key, v] of Object.entries(group ?? {})) {
  labels[key] = game.i18n.localize(v?.label ?? (typeof v === 'string' ? v : key));
  walk(v?.children);
} };
walk(CONFIG.DND5E?.languages);
for (const [key, v] of Object.entries(polyglot.provider.languages ?? {})) labels[key] = v.label ?? key;
const plain = s => String(s).toLowerCase().replace(/[^\\p{L}\\p{N}]/gu, '');
let key = null;
if (asked) {
  const want = plain(asked), groups = polyglot.provider.languageRarities ?? [];
  key = want && Object.keys(labels).find(k => !groups.includes(k) && [plain(k), plain(labels[k])].includes(want));
  if (!key) return {unknown: true};
} else {
  const token = game.scenes.active?.tokens.find(t => t.name.toLowerCase() === name || t.actor?.name.toLowerCase() === name);
  const speaks = (token?.actor ?? game.actors.find(a => a.name.toLowerCase() === name))?.system?.traits?.languages;
  const known = [...(speaks?.value ?? [])];
  const telepathic = speaks?.communication?.telepathy?.value || /telepathy|common/i.test(speaks?.custom ?? '');
  if (known.length && !known.includes('common') && !telepathic) key = known[0];
}
if (!key || key === 'common') return null;
const everyTongue = [polyglot.omniglot, polyglot.comprehendLanguages, polyglot.truespeech].filter(Boolean);
const byCharacter = user => {
  const actors = user.character ? [user.character]
    : game.actors.filter(a => a.type === 'character' && a.testUserPermission(user, 'OWNER'));
  return actors.some(a => { const known = polyglot.provider.getUserLanguages(a)[0];
    return known.has(key) || everyTongue.some(t => known.has(t)); });
};
const ask = game.modules.get('aigm-tts')?.api?.reads;
const follows = async user => {
  if (user.isGM || key === polyglot.truespeech) return true;
  const answer = ask && await Promise.race([
    Promise.resolve(ask(user.id, key)).catch(() => null), new Promise(r => setTimeout(r, 1500, null))]);
  return typeof answer === 'boolean' ? answer : byCharacter(user);
};
const understand = [], lost = [];
const online = game.users.filter(u => u.active), can = await Promise.all(online.map(follows));
online.forEach((u, i) => (can[i] ? understand : lost).push(u.id));
return {key, label: labels[key] ?? key, understand, lost};
"""


async def tongue(foundry: Any, npc_name: str, language: Optional[str] = None) -> Optional[dict]:
    """The foreign language `npc_name` says a line in: {key, label, understand: [user ids], lost: [user ids]}.

    None when the line is in Common, the language is unknown to Foundry, or Polyglot is not active; never raises.
    """
    try:
        res = await foundry.execute_js(_TONGUE_JS % (json.dumps(language), json.dumps(npc_name)))
    except Exception as e:
        logger.warning(f"[Language] Could not work out what {npc_name} is speaking: {e}")
        return None
    found = res.get("result") if isinstance(res, dict) else None
    if not isinstance(found, dict):
        return None
    if not found.get("key"):
        logger.warning(f"[Language] Foundry has no language called '{language}'; {npc_name} speaks Common")
        return None
    return found
