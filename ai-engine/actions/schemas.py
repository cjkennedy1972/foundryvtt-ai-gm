"""
Pydantic schemas for validating LLM-produced actions before dispatch.

Each schema defines the exact fields an action type is allowed to carry.
Extra fields (``__pydantic_extra``) are rejected at validation time, and
numeric fields are clamped/bounded so hallucinated values (e.g. damage=99999)
cannot corrupt the game state.
"""

import re
from typing import Literal, Optional, List

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Shared defaults
# ---------------------------------------------------------------------------

# Damage limits: negative = healing, positive = damage.
# Prevents "one-shot" HP removal and accidental negative damage.
MIN_DAMAGE = -200  # max heal in a single action
MAX_DAMAGE = 500   # max damage in a single action

# Min/Max coordinates on the Foundry grid (arbitrary safety bounds).
MIN_COORD = -50000
MAX_COORD = 50000

# Dice formulas are sent straight to Foundry, so we require a non-empty
# string; the actual syntax is validated by Foundry's dice parser.
MIN_FORMULA_LEN = 1
MAX_FORMULA_LEN = 256
MAX_DICE_COUNT = 100   # total dice in one formula
MAX_DIE_FACES = 1000

_DICE_TERM = re.compile(r"(\d*)d(\d+)", re.IGNORECASE)


def _check_dice_caps(formula: Optional[str]) -> Optional[str]:
    """Reject formulas like 999d999 that would stall or flood Foundry."""
    if formula is None:
        return formula
    total = 0
    for count, faces in _DICE_TERM.findall(formula):
        total += int(count or 1)
        if int(faces) > MAX_DIE_FACES:
            raise ValueError(f"die size d{faces} exceeds the maximum of d{MAX_DIE_FACES}")
    if total > MAX_DICE_COUNT:
        raise ValueError(f"{total} dice exceeds the maximum of {MAX_DICE_COUNT} per formula")
    return formula


# ---------------------------------------------------------------------------
# Concrete action schemas (extra fields rejected by default)
# ---------------------------------------------------------------------------

class NarrateAction(BaseModel):
    source: Optional[str] = Field(None)
    """send narration as GM in Foundry chat."""
    cinematic: Optional[Literal["arrival", "memory", "vision", "dream"]] = None

    text: str = Field(..., min_length=1, max_length=4000)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SpeakAction(BaseModel):
    source: Optional[str] = Field(None)
    """speak as an NPC in Foundry chat."""

    npc_name: str = Field(..., min_length=1, max_length=200)
    text: str = Field(..., min_length=1, max_length=4000)
    whisper_to: Optional[str] = Field(None, min_length=1, max_length=200)
    language: Optional[str] = Field(None, max_length=50,
                                    description="Language the line is spoken in, when not Common")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class RollAction(BaseModel):
    source: Optional[str] = Field(None)
    """roll dice in Foundry."""

    formula: str = Field(..., min_length=MIN_FORMULA_LEN, max_length=MAX_FORMULA_LEN)
    speaker: str = Field(..., min_length=1, max_length=200)
    flavor: Optional[str] = Field(None, max_length=500)
    advantage: Optional[bool] = Field(None, description="True for advantage, False for disadvantage, None for normal")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))

    _formula_caps = field_validator("formula")(_check_dice_caps)


class MoveTokenAction(BaseModel):
    source: Optional[str] = Field(None)
    """move a token on the grid."""

    token_id: str = Field(..., min_length=1)
    x: float = Field(..., ge=MIN_COORD, le=MAX_COORD)
    y: float = Field(..., ge=MIN_COORD, le=MAX_COORD)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class UpdateHpAction(BaseModel):
    source: Optional[str] = Field(None)
    """apply damage (positive) or healing (negative) to an actor."""

    actor_uuid: str = Field(..., min_length=1)
    damage: int = Field(..., ge=MIN_DAMAGE, le=MAX_DAMAGE)
    hp_path: Optional[str] = Field("hp.value", min_length=1)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))

    @field_validator("hp_path")
    @classmethod
    def _sanitize_hp_path(cls, v: str) -> str:
        """Only hit points: any other path would let a damage action rewrite max HP, ability scores or currency."""
        if v not in ("hp.value", "hp.temp"):
            raise ValueError("hp_path must be 'hp.value' or 'hp.temp'")
        return v


class PlaySoundAction(BaseModel):
    source: Optional[str] = Field(None)
    """play a sound effect in Foundry."""

    sound_name: str = Field(..., min_length=1, max_length=500)
    volume: float = Field(0.5, ge=0.0, le=1.0, description="Playback volume 0-1")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PlayMusicAction(BaseModel):
    source: Optional[str] = Field(None)
    """play background music from a Foundry playlist."""

    playlist_name: str = Field(..., min_length=1, max_length=200)
    volume: float = Field(0.5, ge=0.0, le=1.0, description="0-1, with 0.5 as default (50%)")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class WhisperAction(BaseModel):
    source: Optional[str] = Field(None)
    """send a private message to a specific player."""

    player_id: str = Field(..., min_length=1, max_length=200,
                           description="Foundry user ID (not display name)")
    message: str = Field(..., min_length=1, max_length=4000)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SwitchSceneAction(BaseModel):
    source: Optional[str] = Field(None)
    """change the current scene."""

    scene_name: str = Field(..., min_length=1, max_length=200)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class StartEncounterAction(BaseModel):
    source: Optional[str] = Field(None)
    """begin combat."""

    token_ids: Optional[List[str]] = Field(None, max_length=50,
        description="Specific token IDs to include. Omit to use all tokens on scene.")
    encounter_name: Optional[str] = Field(None, max_length=100,
        description="Optional name for the encounter, shown in Foundry's combat tracker.")
    auto_roll_initiative: Optional[bool] = Field(True, description="Auto-roll initiative for turn order")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class EndEncounterAction(BaseModel):
    source: Optional[str] = Field(None)
    """end combat."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PromptPlayerAction(BaseModel):
    source: Optional[str] = Field(None)
    """ask a specific player for input."""

    player_id: str = Field(..., min_length=1, max_length=200,
                           description="Foundry user ID (not display name)")
    question: str = Field(..., min_length=1, max_length=4000)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PromptPartyAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Optional[str] = None
    question: str = Field(..., min_length=1, max_length=4000)
    advance_on: Optional[str] = Field(None, max_length=200)


class PromptGroupAction(PromptPartyAction):
    player_ids: List[str] = Field(..., min_length=2)


class CastSpellAction(BaseModel):
    source: Optional[str] = Field(None)
    """Cast a spell, optionally as a ritual."""

    actor_uuid: str = Field(..., min_length=1)
    spell_name: str = Field(..., min_length=1, max_length=200)
    spell_level: int = Field(..., ge=0, le=9, description="Spell level (0-9)")
    ritual: bool = Field(default=False, description="Cast as a ritual; only valid for ritual spells")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SetWeatherAction(BaseModel):
    source: Optional[str] = Field(None)
    """set weather and atmosphere."""

    weather: str = Field(..., min_length=1, max_length=50,
                         description="Weather type (clear, rain, thunderstorm, snow, fog, etc)")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SetSoundscapeAction(BaseModel):
    source: Optional[str] = Field(None)
    """play the ambience for a kind of place on the current map."""

    soundscape: str = Field(..., min_length=1, max_length=50,
                            description="Kind of place (tavern, dungeon, forest, cave, etc), or none for silence")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SetTimeAction(BaseModel):
    source: Optional[str] = Field(None)
    """set time of day for atmosphere."""

    time: str = Field(..., min_length=1, max_length=50,
                      description="Time of day (dawn, morning, noon, afternoon, dusk, evening, night)")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ApplyTokenEffectAction(BaseModel):
    source: Optional[str] = Field(None)
    """apply visual effects to tokens."""

    token_id: str = Field(..., min_length=1)
    effect_type: str = Field(..., min_length=1, max_length=50,
                             description="Effect type (condition, aura, animation, overlay)")
    effect_name: str = Field(..., min_length=1, max_length=100)
    duration: Optional[int] = Field(None, ge=0, description="Duration in turns")

    @field_validator("duration", mode="before")
    @classmethod
    def coerce_duration(cls, v):
        """LLM sometimes passes descriptive strings (e.g. 'until_encounter_start'); treat as None."""
        if isinstance(v, str):
            try:
                return int(v)
            except (ValueError, TypeError):
                return None
        return v

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class UpdateVisionAction(BaseModel):
    source: Optional[str] = Field(None)
    """update vision and fog of war."""

    token_id: str = Field(..., min_length=1)
    vision_range: Optional[float] = Field(None, ge=0, le=1000, description="Vision range in feet; omit to leave it alone")
    has_light: bool = Field(False, description="Token has a light source")
    light_radius: Optional[float] = Field(None, ge=0, le=500, description="Light radius in feet")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GenerateEncounterAction(BaseModel):
    source: Optional[str] = Field(None)
    """generate a new combat encounter."""

    party_level: int = Field(..., ge=1, le=20, description="Party level (1-20)")
    party_size: int = Field(..., ge=1, le=10, description="Number of party members")
    difficulty: Optional[str] = Field(
        "medium",
        pattern="^(trivial|easy|medium|hard|deadly)$",
        description="Encounter difficulty: trivial, easy, medium, hard, or deadly",
    )
    environment: Optional[str] = Field(None, max_length=100, description="Environment/location type")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GenerateTreasureAction(BaseModel):
    source: Optional[str] = Field(None)
    """generate loot and treasure."""

    cr: float = Field(..., ge=0, le=30, description="Challenge Rating of defeated enemy")
    rarity_preference: Optional[str] = Field(None, max_length=50, description="Preference (common, uncommon, rare, very_rare, legendary)")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GenerateNpcAction(BaseModel):
    source: Optional[str] = Field(None)
    """generate a new NPC."""

    role: Optional[str] = Field(None, max_length=100, description="NPC role (merchant, guard, wizard, etc)")
    faction: Optional[str] = Field(None, max_length=100, description="Faction or organization")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GenerateQuestAction(BaseModel):
    source: Optional[str] = Field(None)
    """generate a new quest."""

    theme: Optional[str] = Field(None, max_length=100, description="Quest theme or type")
    difficulty: Optional[str] = Field(None, max_length=50, description="Difficulty level (easy, medium, hard, deadly)")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


# ---------------------------------------------------------------------------
# Scene-building actions — walls, lights, sounds, full setup, map generation
# ---------------------------------------------------------------------------

class PlaceWallsAction(BaseModel):
    source: Optional[str] = Field(None)
    """place wall segments on the current scene."""

    walls: List[dict] = Field(
        ..., min_length=1, max_length=500,
        description="List of wall objects. Each: {c:[x0,y0,x1,y1], move:20, sight:20, door:0, ds:0}"
    )
    clear_existing: bool = Field(False, description="Remove all existing walls first")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PlaceLightsAction(BaseModel):
    source: Optional[str] = Field(None)
    """place ambient light sources on the current scene."""

    lights: List[dict] = Field(
        ..., min_length=1, max_length=100,
        description="List of light objects. Each: {x, y, config:{bright, dim, color, alpha}}"
    )
    clear_existing: bool = Field(False, description="Remove all existing lights first")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PlaceSoundsAction(BaseModel):
    source: Optional[str] = Field(None)
    """place ambient sound emitters on the current scene."""

    sounds: List[dict] = Field(
        ..., min_length=1, max_length=50,
        description="List of sound objects. Each: {x, y, path, radius, volume}"
    )
    clear_existing: bool = Field(False, description="Remove all existing sounds first")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PlaceTokenAction(BaseModel):
    source: Optional[str] = Field(None)
    """place an actor's token on the current scene."""

    # The model targets an actor by name OR by uuid (it has both in context and
    # often passes uuid). Accept either; require at least one. Rejecting uuid as
    # an "extra" field silently dropped every enemy the AI tried to place.
    actor_name: Optional[str] = Field(None, max_length=200)
    uuid: Optional[str] = Field(None, max_length=200, description="Actor uuid (alternative to actor_name)")
    x: float = Field(..., ge=0, le=MAX_COORD)
    y: float = Field(..., ge=0, le=MAX_COORD)
    disposition: int = Field(0, ge=-1, le=1, description="-1=hostile, 0=neutral, 1=friendly")
    hidden: bool = Field(False, description="Start hidden from players")
    count: int = Field(1, ge=1, le=8, description="Copies to place (non-PC actors only)")

    @model_validator(mode="after")
    def _require_identifier(self):
        if not (self.actor_name or self.uuid):
            raise ValueError("place_token requires actor_name or uuid")
        return self

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PlayEffectAction(BaseModel):
    source: Optional[str] = Field(None)
    """play a JB2A/Sequencer effect at a token, point, or token-to-token."""

    effect: str = Field(..., min_length=1, max_length=200, description="Short descriptive name, e.g. 'fire bolt', 'healing', 'explosion'")
    token_id: Optional[str] = Field(None, max_length=200, description="Target token (id, actor uuid, or name)")
    source_token_id: Optional[str] = Field(None, max_length=200, description="Origin token for a token-to-token effect")
    x: Optional[float] = Field(None, ge=MIN_COORD, le=MAX_COORD)
    y: Optional[float] = Field(None, ge=MIN_COORD, le=MAX_COORD)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SetDoorAction(BaseModel):
    source: Optional[str] = Field(None)
    """open, close, lock or unlock a door on the current scene."""

    operation: Literal["open", "close", "lock", "unlock"] = Field(...)
    door_id: Optional[str] = Field(None, max_length=200, description="Wall/door id; required for secret doors")
    token_id: Optional[str] = Field(None, max_length=200, description="Pick the door nearest this token")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class FocusCameraAction(BaseModel):
    source: Optional[str] = Field(None)
    """move players' view to a token or point and ping there."""

    token_id: Optional[str] = Field(None, max_length=200)
    x: Optional[float] = Field(None, ge=MIN_COORD, le=MAX_COORD)
    y: Optional[float] = Field(None, ge=MIN_COORD, le=MAX_COORD)
    scale: Optional[float] = Field(None, gt=0, le=10, description="Zoom scale (1.0 = 100%)")

    @model_validator(mode="after")
    def _require_target(self):
        if not self.token_id and (self.x is None or self.y is None):
            raise ValueError("focus_camera requires token_id or x and y")
        return self

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ShowImageAction(BaseModel):
    source: Optional[str] = Field(None)
    """show an image or journal page image to players as a handout."""
    image_index: int = Field(0, ge=0, le=999)

    src: Optional[str] = Field(None, max_length=1000, description="Foundry data path (no external URLs)")
    journal: Optional[str] = Field(None, max_length=200, description="Journal entry name or id")
    page: Optional[str] = Field(None, max_length=200, description="Journal page name (default: first image page)")
    title: Optional[str] = Field(None, max_length=200)

    @model_validator(mode="after")
    def _require_target(self):
        if not self.src and not self.journal:
            raise ValueError("show_image requires src or journal")
        return self

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class BringReinforcementsAction(BaseModel):
    source: Optional[str] = Field(None)
    """bring creatures onto the current map with a visible arrival; they join a fight already under way."""

    actor_name: Optional[str] = Field(None, max_length=200)
    uuid: Optional[str] = Field(None, max_length=200, description="Actor uuid (alternative to actor_name)")
    count: int = Field(1, ge=1, le=8, description="How many arrive")
    x: float = Field(..., ge=0, le=MAX_COORD)
    y: float = Field(..., ge=0, le=MAX_COORD)
    arrival: Literal["portal", "smoke", "lightning", "ground", "walk"] = Field("portal")
    disposition: Optional[Literal[-1, 0, 1]] = Field(None, description="Default: the actor's own")

    @model_validator(mode="after")
    def _require_identifier(self):
        if not (self.actor_name or self.uuid):
            raise ValueError("bring_reinforcements requires actor_name or uuid")
        return self

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ConfigureSceneAction(BaseModel):
    source: Optional[str] = Field(None)
    """update scene-level vision, lighting, and grid settings."""

    darkness: Optional[float] = Field(None, ge=0.0, le=1.0, description="0=bright, 1=pitch black")
    global_illumination: Optional[bool] = Field(None, description="Illuminates entire scene, bypassing fog")
    fog_exploration: Optional[bool] = Field(None, description="Enable fog-of-war exploration mode")
    tokenVision: Optional[bool] = Field(None, description="Enable per-token vision")
    grid_size: Optional[int] = Field(None, ge=50, le=300, description="Pixels per grid square (typically 100)")
    scene_name: Optional[str] = Field(None, max_length=200, description="Scene to update (default: active scene)")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SetupSceneAction(BaseModel):
    source: Optional[str] = Field(None)
    """complete scene setup — walls, lights, sounds, tokens, and config in one action.

    This is the primary world-building action. Use it to turn an empty scene
    into a fully interactive map with vision-blocking walls, atmospheric
    lighting, ambient sounds, and placed NPCs/monsters.
    """

    scene_name: Optional[str] = Field(None, max_length=200, description="Scene to set up (default: active scene)")
    background_src: Optional[str] = Field(None, max_length=500, description="Path or URL for the scene background image (e.g. 'worlds/valenthal/maps/gatehouse.webp'). Set this to give a black scene a visual map.")
    walls: Optional[List[dict]] = Field(
        None,
        description="Wall segments. Each: {c:[x0,y0,x1,y1], move:20, sight:20, door:0, ds:0}. "
                    "move: 0=none, 20=blocks. sight/light/sound: 0=none, 10=limited, 20=normal, 30=proximity, 40=distance. "
                    "door: 0=wall, 1=door, 2=secret. ds: 0=closed, 1=open, 2=locked."
    )
    lights: Optional[List[dict]] = Field(
        None,
        description="Ambient lights. Each: {x, y, config:{bright:30, dim:60, color:'#ff4400', alpha:0.5}}"
    )
    sounds: Optional[List[dict]] = Field(
        None,
        description="Ambient sounds. Each: {x, y, path:'path/to/sound.ogg', radius:50, volume:0.5}"
    )
    tokens: Optional[List[dict]] = Field(
        None,
        description="Tokens to place. Each: {actor_name, x, y, disposition:-1/0/1, hidden:false}"
    )
    darkness: Optional[float] = Field(None, ge=0.0, le=1.0)
    grid_size: Optional[int] = Field(None, ge=50, le=300, description="Grid square size in pixels (Foundry default: 100)")
    fog_exploration: Optional[bool] = None
    global_illumination: Optional[bool] = None
    tokenVision: Optional[bool] = None
    clear_walls: bool = Field(False, description="Remove all existing walls before placing new ones")
    clear_lights: bool = Field(False, description="Remove all existing lights before placing new ones")
    clear_tokens: bool = Field(False, description="Remove all existing tokens before placing new ones (prevents orphaned tokens from prior sessions)")
    narrate: Optional[str] = Field(None, max_length=2000, description="Narration text to send after setup")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GenerateMapAction(BaseModel):
    source: Optional[str] = Field(None)
    """generate an AI battle map image via ComfyUI and create a new Foundry scene."""

    prompt: str = Field(..., min_length=5, max_length=500,
                        description="Description of the map to generate")
    scene_name: str = Field(..., min_length=1, max_length=100,
                            description="Name for the new Foundry scene")
    style: str = Field("battlemap", description="Visual style: battlemap (play surface, default), dungeon, overworld, fantasy_map")
    size: str = Field("medium", description="Size: small=1024px, medium=1536px, large=2048px")
    switch_to_scene: bool = Field(True, description="Activate the new scene after creation")
    narration: Optional[str] = Field(None, max_length=1000,
                                     description="Vivid scene intro played via TTS after map loads")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PauseGameAction(BaseModel):
    source: Optional[str] = Field(None)
    """pause the game — halts AI-GM responses and pauses FoundryVTT for all players."""

    reason: Optional[str] = Field(None, max_length=200,
                                  description="Optional reason shown in chat (e.g. 'taking a short break')")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ResumeGameAction(BaseModel):
    source: Optional[str] = Field(None)
    """resume the game after a pause — re-enables AI-GM and unpauses FoundryVTT."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ExecuteJSAction(BaseModel):
    source: Optional[str] = Field(None)
    """execute arbitrary Foundry JavaScript (power user / fallback action).

    Use only when no structured action covers the needed operation.
    The code runs in the Foundry client context with full API access.

    Security: `description` is validated against a strict pattern to reject
    anything that looks like a code payload. The actual JS code is gated by
    `ALLOW_EXECUTE_JS` and logged for audit.
    """

    code: str = Field(..., min_length=1, max_length=10000,
                      description="JavaScript to execute in the Foundry client")
    description: Optional[str] = Field(
        None,
        max_length=200,
        pattern=r"^[a-zA-Z0-9 _\-.,:;'!?]+$",
        description=(
            "Human-readable description. Only letters, numbers, spaces, "
            "punctuation allowed — no code, no variable names, no operators."
        )
    )

    @model_validator(mode="after")
    def _reject_code_in_description(self):
        """Reject description fields that look like JS code."""
        if self.description:
            desc_lower = self.description.lower()
            forbidden_patterns = [
                "const ", "let ", "var ", "function ", "return ",
                "await ", "async ", "=>", "()", "{}", "function(",
                "game.", "canvas.", "fromUuid", "execute_js",
            ]
            for pat in forbidden_patterns:
                if pat in desc_lower:
                    raise ValueError(
                        f"Description contains disallowed pattern '{pat}'. "
                        "Description must be natural language only."
                    )
        return self

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SkillCheckAction(BaseModel):
    source: Optional[str] = Field(None)
    """request a skill check from a player."""

    actor_uuid: str = Field(..., min_length=1, description="Actor UUID of the creature making the check")
    skill: str = Field(..., min_length=1, max_length=50, description="Skill name (e.g., stealth, perception)")
    dc: int = Field(..., ge=0, le=40, description="Difficulty class (0-40)")
    reason: Optional[str] = Field(None, max_length=500, description="Reason for the check")
    advantage: Optional[bool] = Field(None, description="True for advantage, False for disadvantage, None for normal")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ShortRestAction(BaseModel):
    source: Optional[str] = Field(None)
    """perform a short rest for one or more characters — hit dice recovery, class feature resets (e.g. Pact Magic)."""

    actor_uuids: list[str] = Field(..., min_length=1, max_length=10)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class LongRestAction(BaseModel):
    source: Optional[str] = Field(None)
    """perform a long rest for one or more characters — full HP, spell slots, hit dice, and feature resets."""

    actor_uuids: list[str] = Field(..., min_length=1, max_length=10)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SetExhaustionAction(BaseModel):
    source: Optional[str] = Field(None)
    """adjust a creature's exhaustion level by delta (positive = gain, negative = recover)."""

    actor_uuid: str = Field(..., min_length=1)
    delta: int = Field(..., ge=-6, le=6, description="Levels to add (positive) or remove (negative); clamped 0-6")
    reason: Optional[str] = Field(None, max_length=200, description="What caused it, e.g. 'a forced march through the desert'")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GrantInspirationAction(BaseModel):
    source: Optional[str] = Field(None)
    """grant Heroic Inspiration to a player character for good roleplay."""

    actor_uuid: str = Field(..., min_length=1)
    reason: Optional[str] = Field(None, max_length=300, description="What earned it, for the chat announcement")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class DeathSaveAction(BaseModel):
    source: Optional[str] = Field(None)
    """request a death saving throw from a creature at 0 HP."""

    actor_uuid: str = Field(..., min_length=1, description="Actor UUID of the creature making the death save")
    advantage: Optional[bool] = Field(None, description="True for advantage, False for disadvantage, None for normal")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class SavingThrowAction(BaseModel):
    source: Optional[str] = Field(None)
    """request an ability saving throw from a creature."""

    actor_uuid: str = Field(..., min_length=1, description="Actor UUID of the creature making the save")
    ability: str = Field(..., min_length=1, max_length=20, description="Ability (e.g., dexterity, constitution, wisdom)")
    dc: int = Field(..., ge=0, le=40, description="Difficulty class (0-40)")
    reason: Optional[str] = Field(None, max_length=500, description="Reason for the save")
    advantage: Optional[bool] = Field(None, description="True for advantage, False for disadvantage, None for normal")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class UseSaveItemAction(BaseModel):
    source: Optional[str] = Field(None)
    """trigger a save-based item/spell (e.g. breath weapon, AoE spell) against one or more targets."""

    caster_uuid: str = Field(..., min_length=1, description="Actor UUID of the creature using the item/spell")
    item_name: str = Field(..., min_length=1, max_length=200)
    target_token_ids: list[str] = Field(..., min_length=1, max_length=20)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class EnvironmentalSaveAction(BaseModel):
    source: Optional[str] = Field(None)
    """trigger a saving throw from a trap/hazard/environmental effect against one or more targets."""

    ability: str = Field(..., min_length=1, max_length=20, description="Ability (e.g., dexterity, constitution, wisdom)")
    dc: int = Field(..., ge=0, le=40, description="Difficulty class (0-40)")
    target_token_ids: list[str] = Field(..., min_length=1, max_length=20)
    damage_formula: Optional[str] = Field(None, min_length=MIN_FORMULA_LEN, max_length=MAX_FORMULA_LEN,
                                           description="Dice formula for damage on a failed save, e.g. '2d6' (omit for no damage)")
    half_on_save: bool = Field(True, description="If True, a successful save halves damage instead of negating it")
    reason: Optional[str] = Field(None, max_length=300, description="What triggers the save, e.g. 'a poison gas trap'")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))

    _formula_caps = field_validator("damage_formula")(_check_dice_caps)


class ApplyConditionAction(BaseModel):
    source: Optional[str] = Field(None)
    """apply a condition to a creature."""

    actor_uuid: str = Field(..., min_length=1)
    condition: str = Field(..., min_length=1, max_length=100)
    duration: Optional[str] = Field(None, max_length=200, description="How long the condition lasts")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class OpportunityAttackAction(BaseModel):
    source: Optional[str] = Field(None)
    """trigger an opportunity attack when a creature moves away."""

    attacker_uuid: str = Field(..., min_length=1)
    target_uuid: str = Field(..., min_length=1)
    reason: Optional[str] = Field(None, max_length=200)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class TacticalAnalysisAction(BaseModel):
    source: Optional[str] = Field(None)
    """request tactical analysis of the current battlefield."""

    actor_uuid: str = Field(..., min_length=1)

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class ExecuteMacroAction(BaseModel):
    source: Optional[str] = Field(None)
    """execute a registered GM automation macro."""

    macro_id: str = Field(..., min_length=1, max_length=200, description="ID of the registered macro")
    overrides: Optional[dict] = Field(None, description="Optional parameter overrides for the macro")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class PassiveCheckAction(BaseModel):
    source: Optional[str] = Field(None)
    """resolve a passive check (e.g., passive perception)."""

    actor_uuid: str = Field(..., min_length=1, description="Actor UUID of the creature")
    skill: str = Field(..., min_length=1, max_length=50, description="Skill name (e.g., perception, insight)")
    dc: int = Field(..., ge=0, le=40, description="Difficulty class (0-40)")
    reason: Optional[str] = Field(None, max_length=500, description="Reason for the check")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class GrappleAction(BaseModel):
    source: Optional[str] = Field(None)
    """attempt to grapple a target."""

    grappler_uuid: str = Field(..., min_length=1, description="Actor UUID of the grappler")
    target_uuid: str = Field(..., min_length=1, description="Actor UUID of the target")
    reason: Optional[str] = Field(None, max_length=500, description="Reason for the grapple")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


class AttackWithItemAction(BaseModel):
    source: Optional[str] = Field(None)
    """resolve a weapon/spell attack with a real dnd5e attack roll and damage."""

    attacker_uuid: str = Field(..., min_length=1, description="Actor UUID of the attacker")
    item_name: str = Field(..., min_length=1, max_length=200, description="Name of the item/weapon/spell to use")
    target_token_id: str = Field(..., min_length=1, description="Token ID of the target")
    advantage: Optional[bool] = Field(None, description="True for advantage, False for disadvantage, None for normal")
    disadvantage: Optional[bool] = Field(None, description="Deprecated: use advantage field instead")

    model_config = ConfigDict(extra="forbid", protected_namespaces=('_',))


# ---------------------------------------------------------------------------
# Schema lookup — maps action type to its Pydantic model class.
# ---------------------------------------------------------------------------

ACTION_SCHEMAS: dict[str, type[BaseModel]] = {
    # Scene-building
    "place_walls": PlaceWallsAction,
    "place_lights": PlaceLightsAction,
    "place_sounds": PlaceSoundsAction,
    "place_token": PlaceTokenAction,
    "play_effect": PlayEffectAction,
    "set_door": SetDoorAction,
    "focus_camera": FocusCameraAction,
    "show_image": ShowImageAction,
    "bring_reinforcements": BringReinforcementsAction,
    "configure_scene": ConfigureSceneAction,
    "setup_scene": SetupSceneAction,
    "generate_map": GenerateMapAction,
    "execute_js": ExecuteJSAction,
    "narrate": NarrateAction,
    "speak": SpeakAction,
    "roll": RollAction,
    "move_token": MoveTokenAction,
    "update_hp": UpdateHpAction,
    "play_sound": PlaySoundAction,
    "play_music": PlayMusicAction,
    "whisper": WhisperAction,
    "switch_scene": SwitchSceneAction,
    "start_encounter": StartEncounterAction,
    "end_encounter": EndEncounterAction,
    "prompt_player": PromptPlayerAction,
    "prompt_party": PromptPartyAction,
    "prompt_group": PromptGroupAction,
    "cast_spell": CastSpellAction,
    "skill_check": SkillCheckAction,
    "death_save": DeathSaveAction,
    "grant_inspiration": GrantInspirationAction,
    "set_exhaustion": SetExhaustionAction,
    "short_rest": ShortRestAction,
    "long_rest": LongRestAction,
    "saving_throw": SavingThrowAction,
    "use_save_item": UseSaveItemAction,
    "environmental_save": EnvironmentalSaveAction,
    "apply_condition": ApplyConditionAction,
    "opportunity_attack": OpportunityAttackAction,
    "tactical_analysis": TacticalAnalysisAction,
    "set_weather": SetWeatherAction,
    "set_soundscape": SetSoundscapeAction,
    "set_time": SetTimeAction,
    "apply_token_effect": ApplyTokenEffectAction,
    "update_vision": UpdateVisionAction,
    "generate_encounter": GenerateEncounterAction,
    "generate_treasure": GenerateTreasureAction,
    "generate_npc": GenerateNpcAction,
    "generate_quest": GenerateQuestAction,
    "execute_macro": ExecuteMacroAction,
    "pause_game": PauseGameAction,
    "resume_game": ResumeGameAction,
    # Combat actions
    "passive_check": PassiveCheckAction,
    "grapple": GrappleAction,
    "attack_with_item": AttackWithItemAction,
}

# Campaign-persistent tools are registered in their own module because they
# write player journals and advance Foundry's world clock.
from actions.campaign_chronicle import ACTION_SCHEMAS as CHRONICLE_SCHEMAS
ACTION_SCHEMAS.update(CHRONICLE_SCHEMAS)


# ---------------------------------------------------------------------------
# Player-allowed actions
# ---------------------------------------------------------------------------

"""Action types an LLM turn triggered by a player message may dispatch.

The dispatcher gate that reads this ran for narrate/speak only, because nothing
stamped source="player_turn" onto mechanical actions (see
ChatListener._process_player_input). It has now been wired up, so this list
finally takes effect.

Scope, deliberately narrow: this list cannot be the defence against prompt
injection. Reshaping the world in response to what players type IS the product.
The recorded eval corpus (evals/scenarios/) has the model emitting
switch_scene, setup_scene, place_token and generate_treasure on ordinary
player turns, and the E2E harness asserts that a failed place_token retries
successfully. Any allowlist tight enough to stop a griefing switch_scene also
stops the AI GM from running a game. The controls that actually bear weight are
the referee's semantic adjudication (referee/agent.py), the dispatcher's damage
clamp, and the audit trail every action writes.

What a player message genuinely never needs is code execution and control over
the table itself. That is what stays blocked. execute_js and execute_macro also
gate themselves, so the marginal value here is pause_game/resume_game, plus a
mechanism that now works when someone tightens it on purpose.

Adding a new action type opts it IN by default. To block one, add it here and to
WORLD_DESTRUCTIVE in tests/conftest.py, which pins the policy.
"""

PLAYER_BLOCKED_ACTIONS = {
    "execute_js",       # also gated by ALLOW_EXECUTE_JS
    "execute_macro",    # also gated by its own provenance check
    "pause_game",       # pausing the table is the human GM's call
    "resume_game",
    "publish_quest",
    "publish_faction_update",
    "advance_campaign_time",
    "publish_clue",
    "publish_recap",
}

PLAYER_ALLOWED_ACTIONS = set(ACTION_SCHEMAS) - PLAYER_BLOCKED_ACTIONS

# Turns the model starts itself (idle beats, NPC/combat turns, lair actions) carry no player
# message, but player text still sits in the history, so an injection can steer them. They keep
# execute_macro (its resolved action inherits the stamp and is gated on its own) and lose only
# code execution and control of the table.
MODEL_BLOCKED_ACTIONS = {"execute_js", "pause_game", "resume_game"}
MODEL_ALLOWED_ACTIONS = set(ACTION_SCHEMAS) - MODEL_BLOCKED_ACTIONS


def stamp_model_origin(actions, source="model_turn"):
    """Mark LLM-emitted actions with their provenance so the dispatcher gates them.

    source="player_turn" for a reply to a player message (PLAYER_ALLOWED_ACTIONS),
    "model_turn" for turns the model starts itself (MODEL_ALLOWED_ACTIONS). Stamps in
    place; returns the list for chaining.
    """
    actions = [] if actions is None else actions
    for action in actions:
        if isinstance(action, dict):
            action["source"] = source
    return actions
