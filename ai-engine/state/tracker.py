import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from persistence.db import Database
from state.models import GameState, GameMode


class GameStateTracker:
    """Tracks game state with thread-safe mutations protected by asyncio.Lock.

    Every mutator persists before releasing the lock. It used to be the
    caller's job, and six of the thirteen call sites did not do it — all of
    them on the live gameplay path, so a scene change or the end of a fight
    was lost on restart while a route's set_campaign survived. Writing here
    is one guard instead of thirteen, and the state is a single row.
    """

    def __init__(self, db: Database):
        self.db = db
        self.combat_generation = 0  # Local lifetime for pending rolls, independent of Foundry IDs.
        self._state: GameState = GameState()
        self._state_lock = asyncio.Lock()  # Protects _state from concurrent mutations
        self._combat_snapshot: Optional[Dict[str, Any]] = None  # Latest pre-combat snapshot

    @staticmethod
    def _parse_datetime(val):
        """Convert ISO string or None to datetime."""
        if val is None:
            return None
        if isinstance(val, str):
            return datetime.fromisoformat(val)
        return val

    async def load(self):
        state_data = await self.db.load_state("game_state")
        if state_data:
            # Fix datetime field for Pydantic compatibility
            if "updated_at" in state_data and state_data["updated_at"]:
                state_data["updated_at"] = self._parse_datetime(state_data["updated_at"])
            self._state = GameState(**state_data)
        else:
            await self._save_current()

    async def _save_current(self):
        """Save current state to database (protected by lock in callers).

        Updates timestamp only after confirming persistence to prevent
        stale timestamps on save failure.
        """
        state_dump = self._state.model_dump()
        state_dump["updated_at"] = datetime.now(timezone.utc)
        await self.db.save_state("game_state", state_dump)
        # Update in-memory state only after successful persistence
        self._state.updated_at = state_dump["updated_at"]

    async def save(self):
        """Save state to database with lock protection."""
        async with self._state_lock:
            await self._save_current()

    async def reset(self, campaign: str = ""):
        """Discard all state and start fresh (used by campaign restart)."""
        async with self._state_lock:
            self._state = GameState(campaign=campaign)
            self._combat_snapshot = None
            await self._save_current()

    def _change_mode(self, mode: GameMode):
        if (self._state.mode == GameMode.COMBAT) != (mode == GameMode.COMBAT):
            self.combat_generation += 1
        self._state.mode = mode

    async def set_mode(self, mode: GameMode):
        """Set game mode with lock protection."""
        async with self._state_lock:
            # Coerce strings ("combat") to the enum so .value access never breaks
            self._change_mode(GameMode(mode))
            await self._save_current()

    async def set_scene(self, scene: str):
        """Set current scene with lock protection."""
        async with self._state_lock:
            self._state.current_scene = scene
            await self._save_current()

    async def set_campaign(self, campaign: str):
        """Set campaign with lock protection."""
        async with self._state_lock:
            if self._state.campaign and self._state.campaign != campaign:
                previous = self._state
                await self.db.save_state("campaign_state:" + previous.campaign, previous.model_dump())
                saved = await self.db.load_state("campaign_state:" + campaign)
                self._state = (GameState(**saved) if saved and saved.get("campaign") == campaign
                               else GameState(campaign=campaign))
                try:
                    await self._save_current()
                except Exception:
                    self._state = previous
                    raise
                self._combat_snapshot = None
                return
            self._state.campaign = campaign
            await self._save_current()

    async def set_session_number(self, number: int):
        """Set which session of the campaign this is, with lock protection."""
        async with self._state_lock:
            self._state.session_number = number
            await self._save_current()

    async def update_combat(self, in_combat: bool, round_num: int = 0, turn: int = 0, turn_order: list = None):
        """Update combat state atomically with lock protection."""
        async with self._state_lock:
            self._state.combat.in_combat = in_combat
            if in_combat:
                self._state.combat.round = round_num
                self._state.combat.turn = turn
                if turn_order is not None:
                    self._state.combat.turn_order = turn_order
            else:
                self._state.combat.round = 0
                self._state.combat.turn = 0
                self._state.combat.turn_order = []
            await self._save_current()

    async def set_combat_mode(self, in_combat: bool, turn_order: list = None):
        """Flip mode + combat.in_combat together under a single lock acquisition.

        set_mode() and update_combat() each lock/unlock independently, so
        calling them back-to-back (as every combat-start/end call site used
        to) leaves a real window — this is asyncio, not threads, but each
        is a separate `await`, so the event loop can run another task (e.g.
        a concurrent /api/status request) between them and observe
        mode="combat" with combat.in_combat still False, or vice versa on
        exit. Same class of bug as an unparameterized multi-column UPDATE
        split into two statements. This method is the atomic replacement.
        """
        async with self._state_lock:
            self._change_mode(GameMode("combat" if in_combat else "exploration"))
            self._state.combat.in_combat = in_combat
            if in_combat:
                if turn_order is not None:
                    self._state.combat.turn_order = turn_order
            else:
                self._state.combat.round = 0
                self._state.combat.turn = 0
                self._state.combat.turn_order = []
            await self._save_current()

    async def record_event(self, event: str):
        """Record an event with lock protection and persist to database."""
        async with self._state_lock:
            self._state.last_event = event
            await self._save_current()

        # Persist to database (outside lock to avoid blocking)
        try:
            session_info = await self.db.get_active_session_info()
            if session_info:
                await self.db.record_event(session_info["session_id"], session_info.get("campaign") or "", event)
        except Exception as e:
            # Log but don't block on database errors
            import logging
            logging.getLogger(__name__).warning(f"Failed to persist event to database: {e}")

    def get_snapshot(self) -> str:
        """Get a snapshot of game state (read-only, no lock needed)."""
        return self._state.get_summary()

    @property
    def state(self) -> GameState:
        """Get reference to state (readers must handle potential concurrent updates)."""
        return self._state

    async def set_scene_data(self, data: dict):
        """Update scene data and persist with lock protection."""
        async with self._state_lock:
            self._state.scene_data.update(data)
            await self._save_current()

    async def set_npc_context(self, context: str):
        """Set NPC context and persist with lock protection."""
        async with self._state_lock:
            self._state.npc_context = context
            await self._save_current()

    async def set_encounter_context(self, context: str):
        """Set encounter context for the current scene (not persisted — refreshed on scene change)."""
        async with self._state_lock:
            self._state.encounter_context = context

    def get_encounter_context(self) -> str:
        """Return the encounter context for the current scene (read-only).

        Safe to call while another coroutine holds _state_lock — returns a
        string snapshot. If _state hasn't been initialized yet (e.g. load
        failed), falls back to the empty string rather than raising.
        """
        try:
            return self._state.encounter_context
        except (RuntimeError, AttributeError):
            return ""

    async def clear_stale_scene_data(self) -> bool:
        """Clear encounter and scene context when the current scene changes.

        Returns True if stale context was cleared, False if the scene
        is already current or no stale data exists.
        """
        async with self._state_lock:
            current_scene = self._state.current_scene
            encounter = self._state.encounter_context
            scene_data = self._state.scene_data
            # If we have stale encounter context or scene_data from a
            # previous scene, clear them so the LLM doesn't reference
            # data from the old scene.
            if encounter or (scene_data and not current_scene):
                self._state.encounter_context = ""
                self._state.scene_data.clear()
                # scene_data is persisted by set_scene_data, so a clear that
                # did not persist let the old scene's data come back on the
                # next load — the exact thing this method exists to prevent.
                await self._save_current()
                return True
            return False

    async def save_combat_snapshot(self, tokens: list = None, actors: dict = None) -> Dict[str, Any]:
        """Capture full combat state before a fight starts, for rollback if needed.

        Args:
            tokens: List of token dicts from the current scene.
            actors: Dict of {uuid: actor_data} for all combatants.

        Returns the snapshot dict (also stored internally for quick restore).
        """
        async with self._state_lock:
            snapshot = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "round": self._state.combat.round,
                "turn": self._state.combat.turn,
                "turn_order": list(self._state.combat.turn_order),
                "mode": self._state.mode.value if hasattr(self._state.mode, "value") else str(self._state.mode),
                "scene": self._state.current_scene,
                "tokens": [dict(t) for t in (tokens or [])],
                "actors": {k: dict(v) if not isinstance(v, dict) else v for k, v in (actors or {}).items()},
            }
            self._combat_snapshot = snapshot
        return snapshot

    def get_combat_snapshot(self) -> Optional[Dict[str, Any]]:
        """Return the most recently saved combat snapshot, or None."""
        return self._combat_snapshot

    def clear_combat_snapshot(self):
        """Discard the stored snapshot after a clean combat end."""
        self._combat_snapshot = None

    async def update(self, **kwargs):
        """Update multiple state fields atomically with lock protection."""
        async with self._state_lock:
            for key, value in kwargs.items():
                if hasattr(self._state, key):
                    setattr(self._state, key, value)
            await self._save_current()
