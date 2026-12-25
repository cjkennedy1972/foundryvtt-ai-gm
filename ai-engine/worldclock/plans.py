"""Private faction intentions, timed in campaign seconds."""

async def _read(db, campaign):
    if not isinstance(campaign, str) or not campaign or not hasattr(type(db), "load_state"):
        return {}
    return await db.load_state("faction_plans:" + campaign) or {}


async def schedule(db, campaign, faction, plan, days):
    plans = await _read(db, campaign)
    if days:
        plans[faction] = {"plan": plan, "remaining": days * 86400}
    else:
        plans.pop(faction, None)
    await db.save_state("faction_plans:" + campaign, plans)


async def elapse(db, campaign, seconds):
    if seconds <= 0:
        return
    plans = await _read(db, campaign)
    if plans:
        for entry in plans.values():
            entry["remaining"] = max(0, entry["remaining"] - seconds)
        await db.save_state("faction_plans:" + campaign, plans)


async def describe(db, campaign):
    plans = await _read(db, campaign)
    if not plans:
        return ""
    rows = ["GM only. Reassess due plans against player choices before resolving them. Reveal only observable consequences."]
    for name, entry in sorted(plans.items(), key=lambda item: item[1]["remaining"])[:8]:
        days = (entry["remaining"] + 86399) // 86400
        when = f"in {days}d" if days else "DUE"
        rows.append(f"{name} ({when}) — {entry['plan']}")
    return "\n".join(rows)
