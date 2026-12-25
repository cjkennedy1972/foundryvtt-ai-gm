"""Actions for lasting player-facing campaign notes and in-world time."""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from campaign.player_chronicle import clean, render_recap, slug
from immersion.languages import tongue


class PublishQuestAction(BaseModel):
    source: Optional[str] = None
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(default="", max_length=500)
    objective: str = Field(default="", max_length=500)
    deadline: str = Field(default="", max_length=120, description="In-world date or condition")
    deadline_world_time: Optional[int] = Field(default=None, ge=0, description="Foundry worldTime when overdue")
    stakes: str = Field(default="", max_length=500)
    status: Literal["active", "at_risk", "completed", "failed", "paused"] = "active"
    quest_giver: str = Field(default="", max_length=120)
    location: str = Field(default="", max_length=180)
    difficulty: Literal["easy", "medium", "hard", "deadly"] = "medium"
    xp_reward: int = Field(default=0, ge=0, le=100000)
    time_limit_days: int = Field(default=0, ge=0, le=3650)
    model_config = ConfigDict(extra="forbid")


class PublishFactionUpdateAction(BaseModel):
    source: Optional[str] = None
    faction: str = Field(min_length=1, max_length=120)
    update: str = Field(min_length=1, max_length=1200)
    plan: str = Field(default="", max_length=300)
    days_until: Optional[int] = Field(default=None, ge=0, le=3650)
    standing: str = Field(default="", max_length=100)
    visible_to_players: bool = True
    model_config = ConfigDict(extra="forbid")


class AdvanceCampaignTimeAction(BaseModel):
    source: Optional[str] = None
    days: int = Field(ge=0, le=30)
    reason: str = Field(min_length=1, max_length=500)
    model_config = ConfigDict(extra="forbid")


class PublishClueAction(BaseModel):
    source: Optional[str] = None
    title: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=4000)
    language: str = Field(min_length=1, max_length=50)
    model_config = ConfigDict(extra="forbid")


class PublishRecapAction(BaseModel):
    source: Optional[str] = None
    title: str = Field(min_length=1, max_length=160)
    recap: str = Field(min_length=1, max_length=6000)
    image_src: Optional[str] = Field(default=None, max_length=500)

    @field_validator("image_src")
    @classmethod
    def local_image_only(cls, value):
        if value and (value.startswith(("//", "http:", "https:")) or ".." in value.split("/")):
            raise ValueError("recap art must be an in-world Foundry data path")
        return value

    model_config = ConfigDict(extra="forbid")


def _quoted(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _js_result(result) -> dict:
    if not isinstance(result, dict):
        return {"ok": False, "error": "Foundry returned no result"}
    nested = result.get("result")
    if isinstance(nested, dict):
        return nested
    return result


async def _campaign_name(app_state) -> str:
    db = getattr(app_state, "db", None)
    if not db:
        return ""
    try:
        info = await db.get_active_session_info()
        return (info or {}).get("campaign") or ""
    except Exception:
        return ""


async def _run(foundry, js: str, action: str) -> dict:
    try:
        out = _js_result(await foundry.execute_js(js))
    except Exception as exc:
        return {"type": action, "success": False, "error": f"Foundry request failed: {exc}"}
    if not out.get("ok"):
        return {"type": action, "success": False, "error": out.get("error", "Foundry rejected update")}
    return {"type": action, "success": True, **{k: v for k, v in out.items() if k != "ok"}}


def _key(name: str) -> str:
    return slug(name) + "-" + hashlib.sha256(name.encode()).hexdigest()


async def publish_quest(title: str, foundry=None, app_state=None, **fields):
    campaign = await _campaign_name(app_state)
    if not campaign:
        return {"type": "publish_quest", "success": False, "error": "No active campaign"}
    quest = PublishQuestAction(title=title, **fields)
    aliases = {"deadline_world_time": "deadlineWorldTime", "quest_giver": "questGiver",
               "xp_reward": "xpReward", "time_limit_days": "timeLimitDays"}
    defaults = {aliases.get(k, k): v for k, v in quest.model_dump(exclude={"source"}).items()}
    defaults["id"] = _key(title)
    patch = {aliases.get(k, k): defaults[aliases.get(k, k)] for k in quest.model_fields_set - {"source"}}
    js = f"""
const key={_quoted('campaign-quest-log-'+_key(campaign))};
let entry=game.journal.find(j=>j.flags?.['aigm-control-panel']?.campaign==={_quoted(campaign)} && j.flags['aigm-control-panel'].chronicleKey===key);
if(!entry) entry=await JournalEntry.create({{name:{_quoted('Campaign Quest Log — '+campaign)},ownership:{{default:2}},flags:{{'aigm-control-panel':{{chronicleKey:key,campaign:{_quoted(campaign)},quests:[]}}}},pages:[{{name:'Quests',type:'text',text:{{content:'<h1>Campaign Quests</h1><p>No active quests yet.</p>'}}}}]}});
const defaults={_quoted(defaults)}, patch={_quoted(patch)};
const quests=[...(entry.flags?.['aigm-control-panel']?.quests||[])];
const i=quests.findIndex(q=>q.id===defaults.id);
const row=i<0 ? defaults : {{...quests[i],...patch}};
if(i<0) quests.push(row); else quests[i]=row;
await entry.update({{'flags.aigm-control-panel.quests':quests}});
const page=entry.pages.contents.find(p=>p.name==='Quests')||entry.pages.contents[0];
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
const renderQuest=q=>'<h2>'+esc(q.title)+'</h2><p><strong>'+esc(q.status.replace('_',' ').replace(/\\b\\w/g,c=>c.toUpperCase()))+'</strong></p>'+[['What you know',q.summary],['Objective',q.objective],['Deadline',q.deadline],['What is at stake',q.stakes]].filter(x=>x[1]).map(x=>'<p><strong>'+x[0]+':</strong> '+esc(x[1])+'</p>').join('');
const content='<h1>Campaign Quests</h1>'+quests.map(renderQuest).join('');
await page.update({{text:{{content}}}});
const questKey={_quoted('campaign-quest-'+_key(campaign)+'-'+_key(title))};
let questEntry=game.journal.find(j=>j.flags?.['aigm-control-panel']?.campaign==={_quoted(campaign)} && j.flags['aigm-control-panel'].questKey===questKey);
if(!questEntry) questEntry=await JournalEntry.create({{name:'Quest — '+row.title,ownership:{{default:2}},flags:{{'aigm-control-panel':{{questKey,campaign:{_quoted(campaign)}}}}},pages:[{{name:row.title,type:'text',text:{{content:renderQuest(row)}}}}]}});
else {{
  await questEntry.update({{name:'Quest — '+row.title,'flags.aigm-control-panel.campaign':{_quoted(campaign)}}});
  const qp=questEntry.pages.contents[0]; if(qp) await qp.update({{name:row.title,text:{{content:renderQuest(row)}}}});
}}
if(game.modules.get('progress-tracker')?.active) await questEntry.update({{'flags.progress-tracker':{{enabled:true,status:row.status,objectives:row.objective?[row.objective]:[],completed:row.status==='completed'?1:0}}}});
if(game.modules.get('rpgx-quest-log')?.active) await questEntry.update({{'flags.rpgx-quest-log':{{questGiver:row.questGiver,location:row.location,difficulty:row.difficulty,xpReward:row.xpReward,timeLimitDays:row.timeLimitDays,calendarDueDate:{{}}}}}});
return {{ok:true,journal_id:entry.id,quest_id:row.id,status:row.status}};
"""
    return await _run(foundry, js, "publish_quest")


async def publish_faction_update(faction: str, update: str, standing: str = "",
                                 visible_to_players: bool = True, foundry=None, app_state=None,
                                 plan="", days_until=None, **_):
    if bool(clean(plan, 300)) != bool(days_until):
        return {"type": "publish_faction_update", "success": False, "error": "Supply both plan and positive days_until, or zero days to clear."}
    campaign = await _campaign_name(app_state)
    if not campaign:
        return {"type": "publish_faction_update", "success": False, "error": "No active campaign"}
    name, body = clean(faction, 120), clean(update, 1200)
    # Player-known faction developments get a normal observer-owned journal.
    # GM-only developments use default ownership 0 and are never posted to chat.
    key = "faction-public-" if visible_to_players else "faction-gm-"
    entry_name = f"Faction Chronicle — {name}"
    js = f"""
const key={_quoted(key+_key(campaign)+'-'+_key(name))}; const title={_quoted(entry_name+' — '+campaign)};
let entry=game.journal.find(j=>j.flags?.['aigm-control-panel']?.campaign==={_quoted(campaign)} && j.flags['aigm-control-panel'].chronicleKey===key);
if(!entry) entry=await JournalEntry.create({{name:title,ownership:{{default:{2 if visible_to_players else 0}}},flags:{{'aigm-control-panel':{{chronicleKey:key,campaign:{_quoted(campaign)},updates:[]}}}},pages:[{{name:'Developments',type:'text',text:{{content:''}}}}]}});
let updates=entry.flags?.['aigm-control-panel']?.updates||[]; updates.push({{text:{_quoted(body)},standing:{_quoted(clean(standing,100))},at:game.time.worldTime}});
updates=updates.slice(-40);
await entry.update({{'flags.aigm-control-panel.updates':updates}});
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
const content='<h1>'+esc(title)+'</h1>'+updates.slice().reverse().map(u=>'<article><p><strong>Day '+Math.floor((u.at||0)/86400+1)+'</strong></p>'+(u.standing?'<p><strong>Standing:</strong> '+esc(u.standing)+'</p>':'')+'<p>'+esc(u.text).replace(/\\n/g,'<br>')+'</p></article>').join('');
const p=entry.pages.contents[0]; await p.update({{text:{{content}}}});
return {{ok:true,journal_id:entry.id,visible:{str(visible_to_players).lower()}}};
"""
    result = await _run(foundry, js, "publish_faction_update")
    if result["success"] and days_until is not None:
        from worldclock.plans import schedule
        await schedule(app_state.db, campaign, name, clean(plan, 300), days_until)
    return result


async def publish_clue(title: str, text: str, language: str, foundry=None, **_):
    spoken = await tongue(foundry, clean(title, 120), clean(language, 50))
    if not spoken or not spoken.get("key"):
        return {"type": "publish_clue", "success": False,
                "error": "Polyglot could not verify who understands this language; no clue was sent"}
    eligible = [str(user_id) for user_id in spoken.get("understand", []) if user_id]
    if not eligible:
        return {"type": "publish_clue", "success": False,
                "error": "No connected player is verified to understand this language; no clue was sent"}
    result = await foundry.chat_message(
        f"📜 **{clean(title, 120)}**\n{clean(text, 4000)}", speaker="GM", whisper=eligible,
        language=spoken["key"],
    )
    failed = isinstance(result, dict) and result.get("success") is False
    return {"type": "publish_clue", "success": not failed, "title": clean(title, 120),
            "language": spoken.get("label", clean(language, 50)), "delivered_to": len(eligible),
            **({"error": result.get("error", "Foundry rejected clue")} if failed else {})}


async def publish_recap(title: str, recap: str, image_src: Optional[str] = None,
                        foundry=None, app_state=None, **_):
    campaign = await _campaign_name(app_state)
    if not campaign:
        return {"type": "publish_recap", "success": False, "error": "No active campaign"}
    title = f"{clean(title, 140)} — {campaign}"
    content = render_recap(title, recap, image_src)
    js = f"""
const title={_quoted(clean(title,160))};
const entry=await JournalEntry.create({{name:title,ownership:{{default:2}},flags:{{'aigm-control-panel':{{type:'public_session_recap',campaign:{_quoted(campaign)}}}}},pages:[{{name:'Recap',type:'text',text:{{content:{_quoted(content)}}}}}]}});
return {{ok:true,journal_id:entry.id}};
"""
    return await _run(foundry, js, "publish_recap")


async def advance_campaign_time(days: int, reason: str, foundry=None, app_state=None, **_):
    campaign = await _campaign_name(app_state)
    if not campaign:
        return {"type": "advance_campaign_time", "success": False, "error": "No active campaign"}
    seconds = days * 86400
    js = f"""
if (!game.time?.advance) return {{ok:false,error:'Foundry world clock is unavailable'}};
try {{
  await game.time.advance({seconds});
}} catch(e) {{ return {{ok:false,error:'world clock failed: '+(e?.message||e)}}; }}
const advanced={{ok:true,days:{days},world_time:game.time.worldTime,reason:{_quoted(clean(reason,500))}}};
try {{
  const key={_quoted('campaign-quest-log-'+_key(campaign))};
  const entry=game.journal.find(j=>j.flags?.['aigm-control-panel']?.campaign==={_quoted(campaign)} && j.flags['aigm-control-panel'].chronicleKey===key);
  const quests=(entry?.flags?.['aigm-control-panel']?.quests||[]).map(q=>({{...q}})); const newlyAtRisk=[];
  for(const q of quests) if(q.status==='active'&&Number.isFinite(q.deadlineWorldTime)&&game.time.worldTime>=q.deadlineWorldTime) {{ q.status='at_risk'; newlyAtRisk.push(q.title); }}
  if(entry&&newlyAtRisk.length) {{
    await entry.update({{'flags.aigm-control-panel.quests':quests}});
    const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
    const p=entry.pages.contents.find(p=>p.name==='Quests')||entry.pages.contents[0];
    const content='<h1>Campaign Quests</h1>'+quests.map(q=>'<h2>'+esc(q.title)+'</h2><p><strong>'+esc(q.status.replace('_',' ').replace(/\\b\\w/g,c=>c.toUpperCase()))+'</strong></p>'+[['What you know',q.summary],['Objective',q.objective],['Deadline',q.deadline],['What is at stake',q.stakes]].filter(x=>x[1]).map(x=>'<p><strong>'+x[0]+':</strong> '+esc(x[1])+'</p>').join('')).join('');
    await p.update({{text:{{content}}}});
  }}
  return {{...advanced,newly_at_risk:newlyAtRisk}};
}} catch(e) {{ return {{...advanced,quest_refresh_warning:String(e?.message||e)}}; }}
"""
    result = await _run(foundry, js, "advance_campaign_time")
    if result.get("success") and days and app_state:
        # Reuse the existing session clock and NPC goals so time advances reach faction plans.
        listener = getattr(app_state, "chat_listener", None)
        if listener and getattr(listener, "_world_clock", None):
            try:
                session = await listener.db.get_active_session_info()
                if session:
                    campaign = session.get("campaign") or ""
                    await listener._world_clock.advance(session["session_id"], campaign, seconds)
                    await listener._maybe_trigger_npc_agents(
                        session["session_id"], campaign,
                        {"type": "time_advanced", "payload": {"duration_seconds": seconds}},
                    )
                    result["faction_and_npc_plans_advanced"] = True
            except Exception as exc:
                result["world_tick_warning"] = f"Foundry time moved, but campaign plans did not advance: {exc}"
    return result


ACTION_SCHEMAS = {
    "publish_quest": PublishQuestAction,
    "publish_faction_update": PublishFactionUpdateAction,
    "advance_campaign_time": AdvanceCampaignTimeAction,
    "publish_clue": PublishClueAction,
    "publish_recap": PublishRecapAction,
}

ACTION_HANDLERS = {
    "publish_quest": publish_quest,
    "publish_faction_update": publish_faction_update,
    "advance_campaign_time": advance_campaign_time,
    "publish_clue": publish_clue,
    "publish_recap": publish_recap,
}
