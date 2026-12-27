"""Keep combat work inside the session that owns it."""

import asyncio


def combat_busy(loop):
    task = getattr(loop, "_task", None)
    return getattr(loop, "is_running", False) is True or (
        isinstance(task, asyncio.Task) and not task.done()
    )


async def settle_combat(loop):
    """Cancel setup/turns, but let natural aftermath finish before changing context."""
    if not combat_busy(loop):
        return
    task = getattr(loop, "_task", None)
    await loop.stop()
    if isinstance(task, asyncio.Task) and task is not asyncio.current_task():
        await asyncio.wait({task})
