"""Visual stage actions: Sequencer effects, doors, camera, handouts.

Each executor runs one JS snippet in the GM browser via execute_js and
returns an honest result: a no-match or inactive module is an error, never
a silent success.
"""

from __future__ import annotations

import json
import logging
from typing import Optional

logger = logging.getLogger(__name__)


def _payload(foundry_result) -> Optional[dict]:
    if isinstance(foundry_result, dict):
        r = foundry_result.get("result")
        return r if isinstance(r, dict) else None
    return None


async def _run(foundry, js: str) -> dict:
    try:
        res = await foundry.execute_js(js)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    p = _payload(res)
    return p if p is not None else {"ok": False, "error": "Foundry gave no answer"}


def _token_resolve_js(var: str = "tok") -> str:
    # Resolves by token id, actor id/uuid, or name; caller checks .hidden.
    return (
        "const resolveTok=(want)=>{if(!want)return null;const wl=want.toLowerCase(),short=wl.split('.').pop();"
        "return canvas.scene.tokens.find(t=>t.id===want)"
        "||canvas.scene.tokens.find(t=>t.actorId&&(t.actorId.toLowerCase()===short||('actor.'+t.actorId.toLowerCase())===wl))"
        "||canvas.scene.tokens.find(t=>t.actor?.uuid&&t.actor.uuid.toLowerCase()===wl)"
        "||canvas.scene.tokens.find(t=>(t.name||'').toLowerCase()===wl);};"
    )


async def execute_play_effect(
    effect: str, token_id: Optional[str] = None, source_token_id: Optional[str] = None,
    x: Optional[float] = None, y: Optional[float] = None,
    foundry=None, source: Optional[str] = None,
) -> dict:
    """Play a JB2A/Sequencer effect named descriptively (e.g. 'fire bolt')."""
    payload = json.dumps({"effect": effect, "tokenId": token_id, "sourceId": source_token_id, "x": x, "y": y})
    js = f"""
const {{effect, tokenId, sourceId, x, y}} = {payload};
if (!game.modules.get('sequencer')?.active || !globalThis.Sequencer?.Database)
  return {{ok:false, error:'Sequencer is not active in this world'}};
if (!canvas?.scene) return {{ok:false, error:'no active scene'}};
{_token_resolve_js()}
const tgt = tokenId ? resolveTok(tokenId) : null;
if (tokenId && !tgt) return {{ok:false, error:'target token not found: '+tokenId}};
if (tgt?.hidden) return {{ok:false, error:'target token is hidden'}};
const src = sourceId ? resolveTok(sourceId) : null;
if (sourceId && !src) return {{ok:false, error:'source token not found: '+sourceId}};
if (src?.hidden) return {{ok:false, error:'source token is hidden'}};
if (!tgt && (x==null || y==null) && !src) return {{ok:false, error:'play_effect needs a token, a point, or a source token'}};
const DB = Sequencer.Database;
let chosen = null;
if (DB.entryExists(effect)) chosen = effect;
else {{
  let hits = [];
  try {{ const r = DB.searchFor(effect); if (Array.isArray(r)) hits = r; }} catch(e) {{}}
  const words = effect.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  const score = (p)=>{{ const lp=p.toLowerCase(); return words.filter(w=>lp.includes(w)).length; }};
  hits = hits.filter(p=>score(p)>0).sort((a,b)=>score(b)-score(a));
  if (hits.length) chosen = hits[0];
  if (!chosen) {{
    let near = hits.slice(0,5);
    if (!near.length) {{
      try {{ const all = DB.getPathsUnder('jb2a'); if (Array.isArray(all)) near = all.filter(p=>score(p)>0).sort((a,b)=>score(b)-score(a)).slice(0,5).map(p=>'jb2a.'+p); }} catch(e) {{}}
    }}
    return {{ok:false, error:`no Sequencer effect matches '${{effect}}'`, suggestions: near}};
  }}
}}
try {{
  let seq = new Sequence().effect().file(chosen);
  if (src && tgt) seq = seq.atLocation(src).stretchTo(tgt);
  else if (tgt) seq = seq.atLocation(tgt);
  else if (src) seq = seq.atLocation(src);
  else seq = seq.atLocation({{x, y}});
  await seq.play();
}} catch(e) {{ return {{ok:false, error:'effect failed: '+(e?.message||e), effect: chosen}}; }}
return {{ok:true, effect: chosen}};
"""
    out = await _run(foundry, js)
    if not out.get("ok"):
        result = {"type": "play_effect", "success": False, "error": out.get("error", "effect failed")}
        if out.get("suggestions"):
            result["suggestions"] = out["suggestions"]
        return result
    return {"type": "play_effect", "success": True, "effect": out.get("effect")}


async def execute_set_door(
    operation: str, door_id: Optional[str] = None, token_id: Optional[str] = None,
    foundry=None, source: Optional[str] = None,
) -> dict:
    """Open/close/lock/unlock a door, updating every duplicate wall."""
    from foundry.stage import door_update_js

    out = await _run(foundry, door_update_js(door_id, token_id, operation))
    if not out.get("ok"):
        return {"type": "set_door", "success": False, "error": out.get("error", "door update failed")}
    return {"type": "set_door", "success": True, **out}


async def execute_focus_camera(
    token_id: Optional[str] = None, x: Optional[float] = None, y: Optional[float] = None,
    scale: Optional[float] = None,
    foundry=None, source: Optional[str] = None,
) -> dict:
    """Move every client's view to a token or point and ping there.

    A pulling ping is Foundry's only broadcast that moves players' cameras on the
    scene they are viewing. A null zoom leaves each player's own zoom alone.
    """
    payload = json.dumps({"tokenId": token_id, "x": x, "y": y, "scale": scale})
    js = f"""
const {{tokenId, x, y, scale}} = {payload};
if (!canvas?.scene) return {{ok:false, error:'no active scene'}};
{_token_resolve_js()}
let pos = (x!=null && y!=null) ? {{x, y}} : null;
if (tokenId) {{
  const tok = resolveTok(tokenId);
  if (!tok) return {{ok:false, error:'token not found: '+tokenId}};
  if (tok.hidden) return {{ok:false, error:'token is hidden'}};
  const gs = canvas.scene.grid?.size || 100;
  pos = {{x: tok._source.x + tok.width*gs/2, y: tok._source.y + tok.height*gs/2}};
}}
if (!pos) return {{ok:false, error:'focus_camera needs a token or a point'}};
const sent = await canvas.ping(pos, {{duration: 2000, pull: true, zoom: scale}});
if (sent === false) return {{ok:false, error:'that point is off the map'}};
return {{ok:true, x: pos.x, y: pos.y}};
"""
    out = await _run(foundry, js)
    if not out.get("ok"):
        return {"type": "focus_camera", "success": False, "error": out.get("error", "camera failed")}
    return {"type": "focus_camera", "success": True, **out}


async def execute_show_image(
    src: Optional[str] = None, journal: Optional[str] = None, page: Optional[str] = None,
    title: Optional[str] = None, foundry=None, source: Optional[str] = None, image_index: int = 0,
) -> dict:
    """Share one image, never the surrounding text or the journal's hidden title."""
    from foundry.handouts import catalog
    import re

    def error(reason):
        return {"type": "show_image", "success": False, "error": reason}

    if src and (re.search(r"[:\\?#]", src) or src.strip().startswith("/") or ".." in src.split("/")):
        return error("external URLs are not allowed; use a Foundry data path")
    approved = None
    if source in ("model_turn", "player_turn"):
        info = await _run(foundry, "return {world:game.world.id};")
        approved = next((r for r in catalog(info.get("world"))
                         if r["group"] == "Ready" and not r.get("private") and
                         (r["j"], r["p"], r["i"]) == (journal, page, image_index)), None)
        if not approved:
            return error("No reviewed handout for this page. Keep narrating without an image.")
        title = approved["title"]
    payload = json.dumps(dict(src=src, journal=journal, page=page, title=title, index=image_index,
                              expected=approved and approved["src"]))
    js = "const data=" + payload + r""";
const {journal, page, index, expected} = data;
let image = data.src;
if (journal) {
  const entry = game.journal.get(journal) || game.journal.getName(journal);
  const pages = entry?.pages.contents ?? [];
  const pg = page ? pages.find(p=>p.id===page || p.name===page) : pages.find(p=>p.type==='image');
  if (!pg) return {ok:false,error:'No matching journal image page'};
  if (pg.type==='image') image=pg.src;
  else {
    const root=document.createElement('template');
    root.innerHTML=pg.text?.content || '';
    const img=root.content.querySelectorAll('img')[index];
    if (!img || img.closest('.secret')) return {ok:false,error:'Private or missing illustration'};
    image=img.getAttribute('src');
  }
}
if (!image || (expected && expected!==image)) return {ok:false,error:'Image missing or changed since review'};
const url=new URL(image,document.baseURI);
if (url.origin!==location.origin || !/\.(webp|jpe?g|png|avif|gif)$/i.test(url.pathname))
  return {ok:false,error:'Expected a local Foundry image'};
const check=await fetch(url,{method:'HEAD',redirect:'error'});
if (!check.ok) return {ok:false,error:'Image not found'};
const pop = new foundry.applications.apps.ImagePopout({src:image,window:{title:data.title || 'Handout'},showTitle:false});
await pop.shareImage({showTitle:false});
return {ok:true,src:image,title:data.title || 'Handout'};
"""
    out = await _run(foundry, js)
    if not out.get("ok"):
        return error(out.get("error", "could not show image"))
    return {"type": "show_image", "success": True, **out}
