"""Campaign lifecycle endpoints: scan, build, deploy, start, restart, teardown,
asset regeneration, enrichment, analyze/optimize, plus session end.

Moved verbatim from main.py (Phase 1 of the modular architecture split);
request/response models live here too — they are used by no other module.
"""

import logging
import os
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from api.deps import (
    ApiError,
    AppState,
    ErrorResponse,
    broadcast_state_update,
    get_app_state,
    require_foundry,
)
from campaign.prologue import campaign_has_prior_play
from campaign.vault import CampaignStore
from config import settings
from state.models import GameMode
from utils.path_safety import resolve_within_roots
from utils.tasks import spawn

logger = logging.getLogger("ai-gm")

router = APIRouter(tags=["campaign"])

# Campaigns with a deploy running now (see deploy_campaign_endpoint).
_deploys_in_progress: set = set()


def _deployed_count(items: list) -> int:
    """Entries that exist in the world: created now, or linked to a document confirmed present.
    Failed entries are not counted."""
    return sum(1 for item in items if item.get("status") in ("created", "linked"))


async def _select_playwright_world(campaign_name: str, state: AppState) -> str | None:
    """Foundry serves one world at a time, so verify the served world instead of launching one.

    The engine logs in to the world Foundry is already serving, and refuses to run if that
    is not the campaign's linked world.
    """
    from campaign.obsidian_sync import get_campaign_world, link_world_to_campaign

    if not state.foundry_client.is_connected:
        if not await state.foundry_client.connect(max_retries=3):
            return f"Could not log into Foundry for campaign '{campaign_name}': {state.foundry_client._last_connect_error}"
    result = await state.foundry_client.execute_js(
        "return {title: game.world?.title ?? '', id: game.world?.id ?? ''};"
    )
    current = result.get("result") or {}
    if not current.get("title") and not current.get("id"):
        return "The playwright session did not report an active Foundry world."
    state.connected_world = current
    state.linked_campaign = ""
    state.foundry_client.linked_campaign = ""
    linked = get_campaign_world(campaign_name) or {}
    want_name = linked.get("world_name") or ""
    want_id = linked.get("world_id") or ""
    if not want_name and not want_id:
        link_world_to_campaign(campaign_name, current.get("title") or "", current.get("id") or "")
        logger.info("Linked Foundry world '%s' to campaign '%s'", current.get("title"), campaign_name)
    elif want_id and current.get("id") != want_id and current.get("title") == want_name:
        raise ApiError(
            f"Campaign '{campaign_name}' requires world ID '{want_id}', not '{current.get('id')}'.",
            "CAMPAIGN_WORLD_MISMATCH", 409,
        )
    elif (current.get("id") != want_id if want_id else current.get("title") != want_name):
        return (
            f"Foundry is serving '{current.get('title')}', but campaign '{campaign_name}' is linked to "
            f"'{want_name}'. Switch worlds in Foundry and start the campaign again."
        )
    state.linked_campaign = campaign_name
    state.foundry_client.linked_campaign = campaign_name
    return None


async def _select_campaign_world(campaign_name: str, state: AppState) -> str | None:
    """Open the Foundry world linked to the campaign before operating on it.

    The engine never starts a Foundry world. It logs in to the world Foundry is
    already serving, and refuses if that is not the campaign's linked world.
    See _select_playwright_world.
    """
    if not state.foundry_client:
        return "Foundry session manager is unavailable"
    return await _select_playwright_world(campaign_name, state)


class CampaignCreate(BaseModel):
    name: str
    vault_files: List[str] = Field(default_factory=list)
    description: str = ""


@router.post("/api/campaign/load", response_model=dict)
async def load_campaign(campaign: CampaignCreate, state: AppState = Depends(get_app_state)):

    """Load or create a new campaign with its own vault subfolder."""
    if not state.campaign_loader:
        return {
            "status": "error",
            "error": "Campaign loader not initialized",
            "name": campaign.name,
            "folder": "",
            "loaded_files": [],
        }

    result = await state.campaign_loader.load_custom_campaign(
        campaign.name, campaign.vault_files
    )
    return {
        "status": "ok",
        "name": campaign.name,
        "folder": result.get("folder", ""),
        "loaded_files": result.get("linked_files", []),
    }


class CampaignScanRequest(BaseModel):
    """Request body for scanning a FoundryVTT world."""
    world_name: Optional[str] = None


class CampaignScanResponse(BaseModel):
    status: str
    scan_id: str
    world: Dict[str, Any] = Field(default_factory=dict)
    scenes: List[Dict[str, Any]] = Field(default_factory=list)
    actors: List[Dict[str, Any]] = Field(default_factory=list)
    items: List[Dict[str, Any]] = Field(default_factory=list)
    journal: List[Dict[str, Any]] = Field(default_factory=list)
    quests: List[Dict[str, Any]] = Field(default_factory=list)
    modules: List[Dict[str, Any]] = Field(default_factory=list)
    capabilities: Dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None


class CampaignBuildRequest(BaseModel):
    """Request body for building a new campaign."""
    name: str
    description: str = ""
    theme: str = ""
    seed_ideas: str = ""
    scale: str = ""
    level_range: str = "1-5"
    vault_files: List[str] = Field(default_factory=list)
    foundry_world_name: Optional[str] = None
    generate_prologue: bool = True
    character_concept: str = ""
    character_name: str = ""
    character_user_id: Optional[str] = None


class CampaignExtendRequest(BaseModel):
    """Request body for extending an existing campaign with a new arc."""
    campaign_name: str
    current_level: int = 1


class CampaignTeardownRequest(BaseModel):
    """Request body for removing campaign content from FoundryVTT."""
    campaign_name: str


class CampaignTeardownResponse(BaseModel):
    status: str
    campaign_name: str
    deleted: Dict[str, Any] = Field(default_factory=dict)
    errors: List[str] = Field(default_factory=list)


class CampaignExtendResponse(BaseModel):
    status: str
    campaign_name: str
    arc_number: int = 0
    arc_title: str = ""
    steps_completed: List[Dict[str, Any]] = Field(default_factory=list)
    arc_data: Optional[Dict[str, Any]] = None
    assets: Dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None


class CampaignImportRequest(BaseModel):
    """Request body for importing a published campaign folder."""
    source_path: str
    campaign_name: str
    foundry_world_name: Optional[str] = None
    level_range: str = "1-5"
    journal_pack: Optional[str] = None


class CampaignBuildResponse(BaseModel):
    status: str
    campaign_id: str
    campaign_name: str
    steps_completed: List[Dict[str, Any]] = Field(default_factory=list)
    scan_data: Optional[Dict[str, Any]] = None
    generated_data: Optional[Dict[str, Any]] = None
    maps_generated: Dict[str, Any] = Field(default_factory=dict)
    progress: int = 0
    total_steps: int = 0
    error: Optional[str] = None
    ready_to_start: bool = False
    import_summary: Optional[Dict[str, Any]] = None
    player_character: Optional[Dict[str, Any]] = None


async def _attach_world(
    state: AppState,
    *,
    campaign_name: str,
    foundry_world_name: Optional[str] = None,
) -> tuple[Optional[Dict[str, str]], Optional[CampaignBuildResponse]]:
    """Resolve the live Foundry world for a campaign build/import.

    Attaches to the world Foundry is serving. The AI-GM does not create Foundry
    worlds: create and open the world in Foundry first (docs/getting-started/installation.md).

    Returns:
        (paired_world, error_response)
        *error_response* is non-None when the world could not be resolved.
    """
    if not state.foundry_client:
        return None, CampaignBuildResponse(
            status="error",
            campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
            campaign_name=campaign_name,
            error="Foundry session manager is unavailable",
        )
    if not state.foundry_client.is_connected:
        if not await state.foundry_client.connect(max_retries=3):
            return None, CampaignBuildResponse(
                status="error",
                campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
                campaign_name=campaign_name,
                error=f"Could not log into Foundry: {state.foundry_client._last_connect_error}",
            )
    world_result = await state.foundry_client.execute_js(
        "return {title: game.world?.title ?? '', id: game.world?.id ?? ''};"
    )
    world = world_result.get("result") or {}
    if not world.get("title") and not world.get("id"):
        return None, CampaignBuildResponse(
            status="error",
            campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
            campaign_name=campaign_name,
            error="Foundry did not report an active world. Open the world in Foundry and build again.",
        )
    target_world = foundry_world_name or ""
    if target_world and target_world not in (world.get("title"), world.get("id")):
        return None, CampaignBuildResponse(
            status="error",
            campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
            campaign_name=campaign_name,
            error=(
                f"Foundry is serving '{world.get('title')}', not '{target_world}'. "
                "Open the named world in Foundry and build again."
            ),
        )
    paired_world = {"title": world.get("title") or "", "id": world.get("id") or ""}
    logger.info("Building campaign '%s' in paired world '%s'", campaign_name, paired_world["title"])

    return paired_world, None


class CampaignStartRequest(BaseModel):
    """Request body for starting/continuing a campaign session."""
    campaign_name: str
    continue_from_last: bool = False


class CampaignStartResponse(BaseModel):
    status: str
    session_id: str
    campaign_name: str
    current_scene: str = ""
    active_actors: int = 0
    message: str = ""
    error: Optional[str] = None


class SessionEndRequest(BaseModel):
    """Request body for ending a session prematurely."""
    reason: str = "GM ended session"


class SessionEndResponse(BaseModel):
    status: str
    session_id: str
    campaign_name: str
    summary: str = ""
    message: str = ""
    error: Optional[str] = None


class CampaignListResponse(BaseModel):
    campaigns: List[Dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None


class CampaignDeployRequest(BaseModel):
    """Request to deploy an existing campaign to FoundryVTT."""
    campaign_name: str


class CampaignDeployResponse(BaseModel):
    """Response from campaign deployment."""
    status: str
    campaign_name: str
    scenes_deployed: int = 0
    npcs_deployed: int = 0
    journal_entries_deployed: int = 0
    quest_logs_deployed: int = 0
    loot_tables_deployed: int = 0
    # Names of NPCs and encounter actors still showing generic or missing art; None if the check failed.
    art_missing: Optional[List[str]] = None
    error: Optional[str] = None


class CampaignRegenerateAssetsRequest(BaseModel):
    """Request to regenerate maps/portraits for an existing campaign."""
    campaign_name: str
    attach_to_foundry: bool = True
    attach_only: bool = False      # push the images already on disk, generate nothing


class CampaignRegenerateAssetsResponse(BaseModel):
    """Response from asset regeneration."""
    status: str
    campaign_name: str
    maps_generated: int = 0
    portraits_generated: int = 0
    scenes_attached: int = 0
    portraits_attached: int = 0
    errors: List[str] = Field(default_factory=list)
    error: Optional[str] = None


# --- Campaign Wizard Endpoints ---

@router.post("/api/campaign/scan", response_model=CampaignScanResponse)
async def scan_world_endpoint(request: CampaignScanRequest, state: AppState = Depends(get_app_state)):

    """Scan the connected FoundryVTT world and catalog all resources.

    This endpoint performs a comprehensive scan of:
    - World structure and metadata
    - All scenes (maps) with token counts and lighting
    - All actors (NPCs, monsters, PCs)
    - All items/equipment
    - Journal entries
    - Active quests/encounters
    - Available modules/add-ons and their capabilities
    """
    if not state.foundry_client or not state.foundry_client.is_connected:
        return CampaignScanResponse(
            status="error",
            scan_id=f"scan-{uuid.uuid4().hex[:8]}",
            error="Not connected to FoundryVTT",
        )

    try:
        logger.info(f"Scanning FoundryVTT world: {request.world_name or 'unknown'}")

        # Step 1: Run full world scan
        scan_data = await state.foundry_client.scan_world()

        # Step 2: Analyze capabilities from scan
        capabilities = await state.foundry_client.discover_addon_capabilities(scan_data)

        response = CampaignScanResponse(
            status="ok",
            scan_id=f"scan-{uuid.uuid4().hex[:8]}",
            world=scan_data.get("world", {}),
            scenes=scan_data.get("scenes", []),
            actors=scan_data.get("actors", []),
            items=scan_data.get("items", []),
            journal=scan_data.get("journal", []),
            quests=scan_data.get("quests", []),
            modules=scan_data.get("modules", []),
            capabilities=capabilities,
        )

        logger.info(
            f"World scan complete: {len(response.scenes)} scenes, "
            f"{len(response.actors)} actors, {len(response.items)} items, "
            f"{len(response.modules)} modules"
        )
        return response

    except Exception as e:
        logger.exception("World scan failed")
        return CampaignScanResponse(
            status="error",
            scan_id=f"scan-{uuid.uuid4().hex[:8]}",
            error=type(e).__name__,
        )


@router.post("/api/campaign/build", response_model=CampaignBuildResponse)
async def build_campaign_endpoint(request: CampaignBuildRequest, state: AppState = Depends(get_app_state)):

    """Generate a new campaign from structured campaign info.

    Pipeline:
    1. Construct prompt from name, description, theme, seed_ideas, scale
    2. LLM generates structured campaign data (NPCs, locations, quests, arcs)
    3. Campaign saved to Obsidian vault
    4. ComfyUI generates map images for locations
    5. Returns full campaign structure and manifest
    6. Scan FoundryVTT world for existing resources
    7. Generate maps via oMLX Z-Image-Turbo (fallback ComfyUI)
    """
    from campaign.orchestrator import CampaignOrchestrator
    import httpx

    llm_client = httpx.AsyncClient(timeout=300)
    try:
        paired_world, err = await _attach_world(
            state,
            campaign_name=request.name,
            foundry_world_name=request.foundry_world_name,
        )
        if err is not None:
            return err

        # Build the full prompt from all user inputs
        # An LLM prompt, not SQL. Keep the wording: build resume compares the exact text.
        # nosemgrep: python.django.security.injection.tainted-sql-string.tainted-sql-string
        full_prompt = f"Create a D&D 5e campaign named '{request.name}'."
        if request.description:
            full_prompt += f"\n\nTheme: {request.description}"
        if request.theme:
            full_prompt += f"\n\nTheme setting: {request.theme}"
        if request.seed_ideas:
            full_prompt += f"\n\nSeed ideas from user: {request.seed_ideas}"
        if request.scale:
            full_prompt += f"\n\nCampaign scale: {request.scale}"
        if request.level_range and request.level_range != "1-5":
            full_prompt += f"\n\nLevel range: {request.level_range}"

        orch = CampaignOrchestrator()
        existed_before = CampaignStore(request.name).exists

        result = await orch.build_campaign(
            prompt=full_prompt,
            campaign_name=request.name,
            llm_client=llm_client,
            foundry_client=state.foundry_client if state.foundry_client and state.foundry_client.is_connected else None,
            vault_path=settings.campaign_vault_path,
            comfyui_url=settings.comfyui_url,
            omlx_url=getattr(settings, "omlx_base_url", None) or getattr(settings, "omlx_url", None),
            omlx_model=getattr(settings, "omlx_model", "Z-Image-Turbo"),
            omlx_api_key=getattr(settings, "omlx_api_key", None),
            on_progress=None,
            level_range=request.level_range or "1-5",
        )

        # Character creation is deliberately after campaign deployment: the
        # world must already be connected, and Foundry must remain the
        # authority for dnd5e defaults/derived values.
        player_character = None
        if (
            request.character_concept.strip()
            and result.get("status") in {"ok", "success", "complete"}
            and state.foundry_client
            and state.foundry_client.is_connected
        ):
            from foundry.character import character_from_concept
            player_character = await state.foundry_client.create_player_character(
                character_from_concept(request.character_concept, request.character_name or "Adventurer"),
                request.character_user_id,
            )
            result["player_character"] = player_character

        if result.get("status") in {"ok", "success", "complete"} and not existed_before:
            await _clear_campaign_db_state(state, request.name)

        if paired_world and result.get("status") in {"ok", "success", "complete"}:
            from campaign.obsidian_sync import link_world_to_campaign

            link_name = paired_world["title"]
            link_id = paired_world["id"]
            if not link_world_to_campaign(request.name, link_name, link_id):
                return CampaignBuildResponse(
                    status="error",
                    campaign_id=result.get("campaign_id", f"campaign-{uuid.uuid4().hex[:8]}"),
                    campaign_name=request.name,
                    error="Campaign was built, but its Foundry world link could not be saved",
                    ready_to_start=False,
                )

        # Map orchestrator result to our response model
        assets = result.get("assets") or {}
        return CampaignBuildResponse(
            status=result.get("status", "error"),
            campaign_id=result.get("campaign_id", f"campaign-{uuid.uuid4().hex[:8]}"),
            campaign_name=request.name,
            steps_completed=result.get("steps_completed", []),
            scan_data=result.get("scan_data"),
            generated_data=result.get("generated_data"),
            maps_generated=assets,
            progress=result.get("progress", 0),
            total_steps=result.get("total_steps", 5),
            error=result.get("error"),
            ready_to_start=result.get("ready_to_start", result.get("status") in ("success", "complete")),
            player_character=player_character,
        )
    except Exception as e:
        logger.exception("Campaign build failed")
        return CampaignBuildResponse(
            status="error",
            campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
            campaign_name=request.name,
            error=type(e).__name__,
            ready_to_start=False,
        )
    finally:
        await llm_client.aclose()


@router.post("/api/campaign/import", response_model=CampaignBuildResponse)
async def import_campaign_endpoint(request: CampaignImportRequest, state: AppState = Depends(get_app_state)):
    """Import a published campaign folder and deploy it through the build pipeline.

    Validates the source path, delegates to CampaignOrchestrator.import_campaign,
    and links the resulting campaign to a Foundry world (same pattern as build).
    """
    from campaign.orchestrator import CampaignOrchestrator
    import httpx
    from pathlib import Path as _Path

    # The folder is read and sent to the LLM, so it must sit under an allowed
    # source root (same rule as /api/campaign/enrich). One message for "missing"
    # and "outside" so it can't be used to probe the filesystem or echo paths.
    resolved = resolve_within_roots(request.source_path, settings.source_roots)
    src = _Path(resolved) if resolved else None
    if src is None or not src.is_dir():
        return CampaignBuildResponse(
            status="error",
            campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
            campaign_name=request.campaign_name,
            error="Source folder not found, or outside the allowed source folders (see SOURCE_ROOTS)",
        )

    llm_client = httpx.AsyncClient(timeout=300)
    try:
        paired_world, err = await _attach_world(
            state,
            campaign_name=request.campaign_name,
            foundry_world_name=request.foundry_world_name,
        )
        if err is not None:
            return err

        # Run the import
        orch = CampaignOrchestrator()
        existed_before = CampaignStore(request.campaign_name).exists
        result = await orch.import_campaign(
            source_path=str(src),
            campaign_name=request.campaign_name,
            llm_client=llm_client,
            foundry_client=state.foundry_client if state.foundry_client and state.foundry_client.is_connected else None,
            vault_path=settings.campaign_vault_path,
            comfyui_url=settings.comfyui_url,
            omlx_url=getattr(settings, "omlx_base_url", None) or getattr(settings, "omlx_url", None),
            omlx_api_key=getattr(settings, "omlx_api_key", None),
            on_progress=None,
            level_range=request.level_range or "1-5",
            journal_pack=request.journal_pack,
        )

        if result.get("status") in {"ok", "success", "complete"} and not existed_before:
            await _clear_campaign_db_state(state, request.campaign_name)

        # Link world to campaign on success
        if paired_world and result.get("status") in {"ok", "success", "complete"}:
            from campaign.obsidian_sync import link_world_to_campaign
            link_name = paired_world["title"]
            link_id = paired_world["id"]
            if not link_world_to_campaign(request.campaign_name, link_name, link_id):
                return CampaignBuildResponse(
                    status="error",
                    campaign_id=result.get("campaign_id", f"campaign-{uuid.uuid4().hex[:8]}"),
                    campaign_name=request.campaign_name,
                    error="Campaign was imported, but its Foundry world link could not be saved",
                    ready_to_start=False,
                )

        assets = result.get("assets") or {}
        return CampaignBuildResponse(
            status=result.get("status", "error"),
            campaign_id=result.get("campaign_id", f"campaign-{uuid.uuid4().hex[:8]}"),
            campaign_name=request.campaign_name,
            steps_completed=result.get("steps_completed", result.get("steps", [])),
            scan_data=result.get("scan_data"),
            generated_data=result.get("generated_data"),
            maps_generated=assets,
            progress=result.get("progress", 0),
            total_steps=result.get("total_steps", 5),
            error=result.get("error"),
            ready_to_start=result.get("ready_to_start", result.get("status") in ("success", "complete")),
            import_summary=result.get("import_summary"),
        )
    except Exception as e:
        logger.exception("Campaign import failed")
        return CampaignBuildResponse(
            status="error",
            campaign_id=f"campaign-{uuid.uuid4().hex[:8]}",
            campaign_name=request.campaign_name,
            error=type(e).__name__,
            ready_to_start=False,
        )
    finally:
        await llm_client.aclose()


@router.post("/api/campaign/extend", response_model=CampaignExtendResponse)
async def extend_campaign_endpoint(request: CampaignExtendRequest, state: AppState = Depends(get_app_state)):
    """Extend an existing campaign with a new story arc.

    Loads the existing campaign, generates the next arc's scenes/NPCs/encounters
    via LLM (scaled to the party's current level), and deploys the new content
    into FoundryVTT alongside what already exists.
    """
    from campaign.orchestrator import CampaignOrchestrator
    import httpx

    llm_client = httpx.AsyncClient(timeout=300)
    try:
        world_error = await _select_campaign_world(request.campaign_name, state)
        if world_error:
            return CampaignExtendResponse(
                status="error", campaign_name=request.campaign_name, error=world_error,
            )
        orch = CampaignOrchestrator()
        result = await orch.extend_campaign_arc(
            campaign_name=request.campaign_name,
            current_level=request.current_level,
            llm_client=llm_client,
            foundry_client=state.foundry_client if state.foundry_client and state.foundry_client.is_connected else None,
            vault_path=settings.campaign_vault_path,
            comfyui_url=settings.comfyui_url,
            omlx_url=getattr(settings, "omlx_base_url", None) or getattr(settings, "omlx_url", None),
            omlx_api_key=getattr(settings, "omlx_api_key", None),
            on_progress=None,
        )
        return CampaignExtendResponse(
            status=result.get("status", "error"),
            campaign_name=request.campaign_name,
            arc_number=result.get("arc_number", 0),
            arc_title=result.get("arc_title", ""),
            steps_completed=result.get("steps", []),
            arc_data=result.get("arc_data"),
            assets=result.get("assets", {}),
            error=result.get("error"),
        )
    except Exception as e:
        logger.exception("Campaign arc extension failed")
        return CampaignExtendResponse(
            status="error",
            campaign_name=request.campaign_name,
            error=type(e).__name__,
        )
    finally:
        await llm_client.aclose()


@router.post("/api/campaign/teardown", response_model=CampaignTeardownResponse)
async def teardown_campaign_endpoint(request: CampaignTeardownRequest, state: AppState = Depends(get_app_state)):
    """Remove all AI-GM-created content for a campaign from the connected FoundryVTT world.

    Deletes every Scene, Actor, JournalEntry, RollTable, and Playlist that
    has a flags["ai-gm"] marker (set by the deployment pipeline), plus a
    UUID-based fallback pass using the stored deployment state.

    The Obsidian vault and local campaign_assets files are NOT touched.
    """
    from campaign.orchestrator import CampaignOrchestrator

    world_error = await _select_campaign_world(request.campaign_name, state)
    if world_error:
        return CampaignTeardownResponse(
            status="error", campaign_name=request.campaign_name, errors=[world_error],
        )
    if not state.foundry_client or not state.foundry_client.is_connected:
        return CampaignTeardownResponse(
            status="error",
            campaign_name=request.campaign_name,
            errors=["Not connected to FoundryVTT — open the world in Foundry first"],
        )

    try:
        orch = CampaignOrchestrator()
        result = await orch.teardown_campaign(
            campaign_name=request.campaign_name,
            foundry_client=state.foundry_client,
        )
        return CampaignTeardownResponse(
            status=result.get("status", "ok"),
            campaign_name=request.campaign_name,
            deleted=result.get("deleted", {}),
            errors=result.get("errors", []),
        )
    except Exception as e:
        logger.exception("Campaign teardown failed")
        return CampaignTeardownResponse(
            status="error",
            campaign_name=request.campaign_name,
            errors=[type(e).__name__],
        )


async def _deploy_campaign_to_world(campaign_name: str, state: AppState) -> Dict[str, Any]:
    """Deploy a vault campaign to the connected world with assets and walls restored.

    Full redeploy pipeline shared by the deploy and restart endpoints:
    1. Re-upload local maps/portraits so background_src/portrait_src resolve
       (idempotent: same Foundry path + filename each time).
    2. Scan the world so module-specific flags (Item Piles, Midi QOL, patrol,
       soundscapes, …) are applied — previously skipped on redeploy.
    3. Deploy all entities.
    4. Enrich scenes: walls, doors, lights, sounds, fog/vision config.
    5. Persist deployment state and updated asset references.

    Raises FileNotFoundError if the campaign isn't in the vault.
    """
    from campaign.orchestrator import CampaignOrchestrator

    store = CampaignStore(campaign_name)
    campaign_data = await store.load()

    orch = CampaignOrchestrator()
    safe_name = store.safe_name
    asset_output_dir = store.maps_dir

    # ── 1. Restore assets ──
    if asset_output_dir.exists():
        map_upload = await orch.upload_maps_to_foundry(
            campaign_data, state.foundry_client, asset_output_dir, safe_name
        )
        portrait_upload = await orch.upload_portraits_to_foundry(
            campaign_data, state.foundry_client, asset_output_dir, safe_name
        )
        logger.info(
            f"[Deploy] Asset restore: {map_upload.get('uploaded', 0)} maps, "
            f"{portrait_upload.get('uploaded', 0)} portraits re-uploaded"
        )

    # ── 2. Scan for active modules so addon flags apply on redeploy too ──
    scan_result = None
    try:
        scan_result = await orch.scan_foundry_world(state.foundry_client)
    except Exception as e:
        logger.warning(f"[Deploy] World scan failed (module flags skipped): {e}")

    # ── 3. Deploy entities ──
    deployment_result = await orch.deploy_to_foundry(
        campaign_data,
        state.foundry_client,
        {"maps": [], "portraits": []},
        scan_result=scan_result,
    )

    # ── 4. Walls, lights, sounds, scene config ──
    try:
        enrich_summary = await orch.enrich_scenes(
            campaign_data, state.foundry_client, deployment_result
        )
        deployment_result["scene_enrichment"] = enrich_summary
        logger.info(f"[Deploy] Enrichment: {enrich_summary}")
    except Exception as e:
        logger.warning(f"[Deploy] Scene enrichment failed: {e}")

    # ── 5. Persist deployment state + asset references ──
    try:
        await store.save_deployment(deployment_result)
        # background_src/portrait_src may have been (re)computed — keep them.
        await store.save(campaign_data)
    except Exception as e:
        logger.warning(f"[Deploy] Failed to persist deployment state: {e}")

    return deployment_result


@router.post("/api/campaign/deploy", response_model=CampaignDeployResponse)
async def deploy_campaign_endpoint(request: CampaignDeployRequest, state: AppState = Depends(get_app_state)):

    """Deploy an existing campaign from the vault to FoundryVTT.

    Loads the campaign JSON from the Obsidian vault, restores maps and
    portraits, deploys all entities, and places walls/lights/sounds.
    """
    # A second deploy of the same campaign would run every step again, duplicating walls and
    # encounters, so refuse it while the first is still running.
    if request.campaign_name in _deploys_in_progress:
        return CampaignDeployResponse(
            status="error",
            campaign_name=request.campaign_name,
            error=f"A deploy of '{request.campaign_name}' is already running. Wait for it to finish.",
        )
    _deploys_in_progress.add(request.campaign_name)
    try:
        logger.info(f"Deploying campaign: {request.campaign_name}")

        world_error = await _select_campaign_world(request.campaign_name, state)
        if world_error:
            return CampaignDeployResponse(
                status="error", campaign_name=request.campaign_name, error=world_error,
            )

        if not state.foundry_client or not state.foundry_client.is_connected:
            return CampaignDeployResponse(
                status="error",
                campaign_name=request.campaign_name,
                error="Not connected to FoundryVTT",
            )

        # WARNING: Clicking "Start" multiple times will create duplicates.
        # Use "Continue" after the first deployment to avoid re-deploying.
        # To start fresh, use /api/campaign/restart.
        deployment_result = await _deploy_campaign_to_world(request.campaign_name, state)

        return CampaignDeployResponse(
            status=deployment_result.get("status", "error"),
            campaign_name=request.campaign_name,
            scenes_deployed=_deployed_count(deployment_result.get("scenes", [])),
            npcs_deployed=_deployed_count(deployment_result.get("npcs", [])),
            journal_entries_deployed=_deployed_count(deployment_result.get("journal_entries", [])),
            quest_logs_deployed=_deployed_count(deployment_result.get("quest_logs", [])),
            loot_tables_deployed=_deployed_count(deployment_result.get("loot_tables", [])),
            art_missing=deployment_result.get("art_missing"),
        )

    except FileNotFoundError as e:
        return CampaignDeployResponse(
            status="error",
            campaign_name=request.campaign_name,
            error=type(e).__name__,
        )
    except Exception as e:
        logger.exception(f"Campaign deployment failed: {request.campaign_name}")
        return CampaignDeployResponse(
            status="error",
            campaign_name=request.campaign_name,
            error=type(e).__name__,
        )
    finally:
        _deploys_in_progress.discard(request.campaign_name)


@router.post("/api/campaign/regenerate-assets", response_model=CampaignRegenerateAssetsResponse)
async def regenerate_assets_endpoint(
    request: CampaignRegenerateAssetsRequest, state: AppState = Depends(get_app_state)
):
    """Regenerate maps/portraits for an existing campaign without re-running the LLM.

    Generates fresh images with the current (improved) SDXL workflow, persists them
    to the vault, and — when Foundry is connected — uploads each map and attaches it
    as the background of the matching scene (updating existing scenes by name).
    """
    from campaign.orchestrator import CampaignOrchestrator

    try:
        logger.info(f"Regenerating assets for campaign: {request.campaign_name}")
        if request.attach_to_foundry:
            world_error = await _select_campaign_world(request.campaign_name, state)
            if world_error:
                return CampaignRegenerateAssetsResponse(
                    status="error", campaign_name=request.campaign_name, error=world_error,
                )
        orch = CampaignOrchestrator()
        result = await orch.regenerate_assets_for_campaign(
            campaign_name=request.campaign_name,
            foundry_client=state.foundry_client,
            attach_to_foundry=request.attach_to_foundry,
            attach_only=request.attach_only,
        )
        return CampaignRegenerateAssetsResponse(
            status=result.get("status", "error"),
            campaign_name=request.campaign_name,
            maps_generated=result.get("maps_generated", 0),
            portraits_generated=result.get("portraits_generated", 0),
            scenes_attached=result.get("scenes_attached", 0),
            portraits_attached=result.get("portraits_attached", 0),
            errors=result.get("errors", []),
        )
    except Exception as e:
        logger.exception(f"Asset regeneration failed: {request.campaign_name}")
        return CampaignRegenerateAssetsResponse(
            status="error",
            campaign_name=request.campaign_name,
            error=type(e).__name__,
        )


class CampaignRestartRequest(BaseModel):
    """Request to fully restart a campaign from the beginning."""
    campaign_name: str


@router.post("/api/campaign/restart", response_model=dict)
async def restart_campaign_endpoint(request: CampaignRestartRequest, state: AppState = Depends(get_app_state)):
    if state.session_transition.locked():
        raise ApiError("A session change is in progress.", "SESSION_BUSY", 409)
    async with state.session_transition:
        return await _restart_campaign(request, state)


async def _restart_campaign(request, state):
    """Completely restart a campaign from the beginning.

    Removes the campaign's content from the FoundryVTT world and redeploys it
    fresh from the vault, then wipes what play recorded (sessions, conversations,
    events, NPC goals) and resets the game state. Use /api/campaign/start
    afterwards to begin the new first session.

    Nothing is touched until the campaign is known to load and its world
    documents are backed up. History is wiped last, so a failed restart puts the
    world back and leaves the old game playable.
    """
    from campaign.orchestrator import CampaignOrchestrator
    from campaign.restart_backup import deploy_failures, discard_backup, restore_backup, take_backup

    name = request.campaign_name
    if name in _deploys_in_progress:
        raise ApiError(f"A deploy or restart of '{name}' is already running. Wait for it to finish.",
                       "DEPLOY_IN_PROGRESS", 409)
    _deploys_in_progress.add(name)
    try:
        world_error = await _select_campaign_world(name, state)
        if world_error:
            return JSONResponse(
                status_code=503,
                content=ErrorResponse(status="error", error=world_error, code="FOUNDRY_UNAVAILABLE").model_dump(),
            )
        require_foundry(state)

        # 1. Prove the campaign can be redeployed, and save what is about to go
        store = CampaignStore(name)
        campaign_data = await store.load()
        if not campaign_data.get("scenes") and not campaign_data.get("npcs"):
            raise ApiError(f"Campaign '{name}' has no scenes or NPCs to redeploy.", "CAMPAIGN_INVALID", 422)
        # Flag-based teardown acts on the whole world. Never run it when
        # another campaign is registered against the same Foundry world.
        from campaign.obsidian_sync import list_campaigns
        world = state.connected_world or {}
        for other in list_campaigns():
            if other.get("name") == name:
                continue
            shared = (other["world_id"] == world.get("id") if other.get("world_id") else
                      other.get("world_name") and other["world_name"] == world.get("title"))
            if shared:
                raise ApiError("Another campaign shares this world. Restart requires a dedicated world.",
                               "SHARED_WORLD", 409)

        listener_was_running = bool(state.chat_listener and state.chat_listener._running)
        if listener_was_running:
            await state.chat_listener.pause()
        try:
            backup = await take_backup(store, state.foundry_client)
        except Exception:
            if listener_was_running:
                await state.chat_listener.resume()
            raise
        logger.info(f"Restarting campaign from scratch: {name}")

        tracker = state.state_tracker
        prior_state = None
        try:
            # 3. Replace the world content (assets restored, walls placed)
            teardown = await CampaignOrchestrator().teardown_campaign(name, state.foundry_client)
            if teardown.get("errors"):
                raise RuntimeError(f"Teardown incomplete: {teardown['errors']}")
            deployment = await _deploy_campaign_to_world(name, state)
            failed = deploy_failures(deployment)
            if failed:
                raise RuntimeError(f"Deploy incomplete: {failed}")

            # 4. Reset game state. Switching campaign first files another
            # campaign's live state away instead of overwriting it.
            if tracker:
                prior_state = tracker.state
                if prior_state.campaign and prior_state.campaign != name:
                    await tracker.set_campaign(name)
                await tracker.reset(campaign=name)

            # 5. Wipe the history. Last, because it is the one step with no undo.
            active = await state.db.get_active_session()
            sessions_deleted = await state.db.delete_campaign_history(name)
        except Exception as e:
            logger.exception(f"Campaign restart failed, rolling back: {name}")
            try:
                await restore_backup(backup, state.foundry_client)
                if prior_state is not None:
                    tracker._state = prior_state
                    await tracker.save()
            except Exception:
                logger.exception(f"[Restart] Rollback failed; backup kept at {backup['path']}")
                outcome = (f"The previous world could not be fully restored; its backup is "
                           f"{backup['path'].name} in the campaign's assets folder. Session history was kept.")
            else:
                discard_backup(backup)
                if listener_was_running:
                    await state.chat_listener.resume()
                outcome = "The previous game was restored."
            return JSONResponse(
                status_code=500,
                content=ErrorResponse(
                    status="error", error=f"Restart failed ({type(e).__name__}). {outcome}", code="RESTART_FAILED",
                ).model_dump(),
            )

        # The restart is done; nothing below may undo it or report it as failed.
        discard_backup(backup)
        try:
            if active:
                await state.db.close_session(active)
            if state.npc_registry:
                # "/gm start session" reuses the live registry, old goals included.
                state.npc_registry.clear()
                if state.campaign_loader and state.campaign_loader.current_campaign_name == name:
                    state.campaign_loader.register_vault_npcs(state.npc_registry)
        except Exception:
            logger.exception(f"[Restart] Could not clear the old session of '{name}' from memory")

        # Reset the prologue replay flag on the freshly deployed journal so a
        # restarted campaign can replay its introduction from the beginning.
        if state.foundry_client and state.foundry_client.is_connected:
            try:
                from campaign.prologue import reset_prologue_shown
                await reset_prologue_shown(state.foundry_client)
            except Exception as _prologue_reset_error:
                logger.debug(f"[Restart] Could not reset prologue replay flag: {_prologue_reset_error}")

        await broadcast_state_update({
            "type": "campaign_restarted",
            "campaign_name": name,
        })

        return {
            "status": "restarted",
            "campaign_name": name,
            "sessions_deleted": sessions_deleted,
            "teardown": teardown.get("deleted", {}),
            "scenes_deployed": len(deployment.get("scenes", [])),
            "npcs_deployed": len(deployment.get("npcs", [])),
            "enrichment": deployment.get("scene_enrichment", {}),
            "message": "Campaign restarted — use Start Session to begin from the opening scene.",
        }
    except FileNotFoundError as e:
        return JSONResponse(
            status_code=404,
            content=ErrorResponse(status="error", error=type(e).__name__, code="CAMPAIGN_NOT_FOUND").model_dump(),
        )
    except ApiError:
        # require_foundry's 503: let the app handler set the status rather than
        # reporting a disconnected Foundry as RESTART_FAILED (500).
        raise
    except Exception as e:
        logger.exception(f"Campaign restart failed: {name}")
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(status="error", error=type(e).__name__, code="RESTART_FAILED").model_dump(),
        )
    finally:
        _deploys_in_progress.discard(name)


@router.post("/api/campaign/start", response_model=CampaignStartResponse)
async def start_campaign_endpoint(request: CampaignStartRequest, state: AppState = Depends(get_app_state)):
    if state.session_transition.locked() or request.campaign_name in _deploys_in_progress:
        raise ApiError("Wait for the current campaign change to finish.", "SESSION_BUSY", 409)
    async with state.session_transition:
        listener = state.chat_listener
        if listener:
            listener.preparing_session = True
        try:
            return await _start_campaign(request, state)
        finally:
            if listener:
                listener.preparing_session = False


_has_prior_play = campaign_has_prior_play


def _has_running_combat_loop(listener) -> bool:
    loop = getattr(listener, "_combat_loop", None) if listener else None
    return bool(loop and getattr(loop, "is_running", False) is True)


def _is_stale_combat_state(tracker, listener) -> bool:
    if not tracker or _has_running_combat_loop(listener):
        return False
    cur = getattr(tracker, "state", None)
    if cur is None:
        return False
    mode = getattr(cur, "mode", None)
    in_combat = getattr(getattr(cur, "combat", None), "in_combat", False) is True
    return mode in (GameMode.COMBAT, GameMode.COMBAT.value) or in_combat


async def _clear_stale_combat_state(tracker) -> None:
    if callable(getattr(tracker, "set_combat_mode", None)):
        await tracker.set_combat_mode(in_combat=False)
    else:
        await tracker.set_mode(GameMode.EXPLORATION)


async def _clear_campaign_db_state(state: AppState, campaign_name: str) -> None:
    """Remove recorded play/state for a deleted or freshly recreated campaign."""
    if state.db:
        try:
            active = await state.db.get_active_session_info()
            if isinstance(active, dict) and active.get("campaign") == campaign_name:
                if state.chat_listener and getattr(state.chat_listener, "_running", False) is True:
                    await state.chat_listener.pause()
                if active.get("session_id"):
                    await state.db.close_session(active["session_id"])
        except Exception as exc:
            logger.debug(f"[Campaign] Could not close active session for '{campaign_name}': {exc}")
        delete_history = getattr(state.db, "delete_campaign_history", None)
        if callable(delete_history):
            try:
                await delete_history(campaign_name)
            except Exception as exc:
                logger.warning(f"[Campaign] Could not delete DB history for '{campaign_name}': {exc}")
    tracker = getattr(state, "state_tracker", None)
    tracker_state = getattr(tracker, "state", None)
    if (
        tracker
        and isinstance(getattr(tracker_state, "campaign", None), str)
        and tracker_state.campaign == campaign_name
        and callable(getattr(tracker, "reset", None))
    ):
        try:
            await tracker.reset(campaign="")
        except Exception as exc:
            logger.debug(f"[Campaign] Could not reset state tracker for '{campaign_name}': {exc}")


async def _start_campaign(request, state):

    """Start (or continue) a campaign session.

    If continue_from_last is True, loads the previous session's state.
    Otherwise, creates a fresh session and loads the campaign context.
    """
    from api.world_pause import set_world_pause

    created = None
    try:
        world_error = await _select_campaign_world(request.campaign_name, state)
        if world_error:
            return CampaignStartResponse(
                status="error", session_id="", campaign_name=request.campaign_name, error=world_error,
            )
        require_foundry(state)
        # Resolve the world BEFORE creating a session. This check can reject
        # the start, and running it afterwards left an orphan active session
        # behind every time it did — which is why lifespan closes a stale
        # session at boot.
        # Persist the world↔campaign association only on first association. Once
        # a campaign has a world, starting it in another world is an error: an
        # extension must never silently move a campaign to a different world.
        if request.campaign_name and state.foundry_client:
            try:
                from campaign.obsidian_sync import get_campaign_world, link_world_to_campaign
                _wjs = "return {title: game.world?.title ?? '', id: game.world?.id ?? ''};"
                _wres = await state.foundry_client.execute_js(_wjs)
                _world = (_wres.get("result") or {}) if isinstance(_wres, dict) else {}
                _wtitle, _wid = _world.get("title", ""), _world.get("id", "")
                _linked = get_campaign_world(request.campaign_name)
                if _linked and (_linked.get("world_id") or _linked.get("world_name")):
                    if ((_linked.get("world_id") and _wid != _linked["world_id"]) or
                            (not _linked.get("world_id") and _linked.get("world_name") != _wtitle)):
                        raise ApiError(
                            f"Campaign '{request.campaign_name}' is associated with Foundry world "
                            f"'{_linked.get('world_name') or _linked.get('world_id')}', not '{_wtitle or _wid}'.",
                            "CAMPAIGN_WORLD_MISMATCH", 409,
                        )
                elif _wtitle or _wid:
                    link_world_to_campaign(request.campaign_name, _wtitle, _wid)
            except Exception as _le:
                if isinstance(_le, ApiError):
                    raise
                logger.debug(f"[WorldMatch] Could not link world to campaign: {_le}")

        # Stop pending turns before swapping campaign context.
        if state.chat_listener and state.chat_listener._running:
            await state.chat_listener.pause()
        await set_world_pause(state.foundry_client, False)
        # Get active session
        active = await state.db.get_active_session_info()
        continuing_active = bool(
            request.continue_from_last and active and active["campaign"] == request.campaign_name
        )
        prior_play = await _has_prior_play(state.db, request.campaign_name)
        resuming = bool(continuing_active or (request.continue_from_last and prior_play))

        if continuing_active:
            # Continue from last active session
            session_id = active["session_id"]
            logger.info(f"Continuing session: {session_id}")
        else:
            # Create new session
            session_id = str(uuid.uuid4())[:8]
            await state.db.create_session(session_id, request.campaign_name)
            created = session_id
            if resuming:
                logger.info(f"Resuming campaign '{request.campaign_name}' in new session: {session_id}")
            else:
                logger.info(f"Created new session: {session_id}")

        # Update state tracker — never leave COMBAT restored without a live combat loop.
        await state.state_tracker.set_campaign(request.campaign_name)
        if _is_stale_combat_state(state.state_tracker, state.chat_listener):
            await _clear_stale_combat_state(state.state_tracker)
        elif created and not resuming:
            await state.state_tracker.set_mode(GameMode.EXPLORATION)
        await state.state_tracker.save()

        # Load campaign vault files into the AI context
        if state.campaign_loader:
            await state.campaign_loader.load(request.campaign_name)
            # NPC names the AI voiced in the previous campaign must not keep
            # suppressing chat in this one — the set is an echo filter, and a
            # stale entry mutes any player who shares that name.
            if state.chat_listener:
                state.chat_listener.reset_ai_speakers()
            logger.info(f"Loaded campaign context for '{request.campaign_name}'")
            if state.npc_registry:
                # Same leak as the speaker set: the registry only ever grew,
                # and register_vault_npcs skips a name already present, so the
                # previous campaign's record kept the name and its personality
                # and relationships went on being injected here.
                state.npc_registry.clear()
                state.campaign_loader.register_vault_npcs(state.npc_registry)

        # Drop the previous campaign's live canon/house-rules pushes and chat
        # history — they outrank the loader's text and would leak into this one.
        if state.llm_manager and hasattr(state.llm_manager, 'reset_campaign_state'):
            state.llm_manager.reset_campaign_state()

        # Invalidate cached system prompt so the LLM picks up the new campaign context
        if state.llm_manager and hasattr(state.llm_manager, 'invalidate_system_prompt'):
            state.llm_manager.invalidate_system_prompt()

        # Reset idle timer and fire a session_start opening so the AI sets up
        # the scene and places tokens rather than waiting for the first player message.
        # Genuine resumes (continuing an active session or resuming a campaign
        # that already has prior play/recap) must not replay the opening.
        if state.chat_listener:
            if not state.chat_listener._running:
                await state.chat_listener.start()
            state.chat_listener._running = True
            # Actors were just (re)deployed — refresh which Foundry user owns
            # which PC before the opening narration/prompt needs it, rather
            # than relying solely on a later scene-change event to catch it.
            await state.chat_listener._update_player_actors()
            await state.chat_listener.prepare_session(session_id, request.campaign_name)
            await state.chat_listener.sync_active_scene()
            state.chat_listener._reset_idle_timer()
            if created and not resuming:
                spawn(state.chat_listener._process_proactive_action(reason="session_start"))

        # Broadcast session start so dashboard updates
        await broadcast_state_update({
            "type": "session_started",
            "session_id": session_id,
            "campaign_name": request.campaign_name,
        })

        return CampaignStartResponse(
            status="started",
            session_id=session_id,
            campaign_name=request.campaign_name,
            message=f"Session {session_id} started for campaign '{request.campaign_name}'.",
        )
    except ApiError:
        # Let the app's handler set the status. Catching this as a generic
        # failure turned require_foundry's 503 and the world-mismatch 409 into
        # HTTP 200 with error="ApiError": a caller checking resp.ok saw
        # success, and the error name said nothing. The admin panel already
        # handles a non-200 and prefers the server's error message.
        raise
    except Exception as e:
        logger.exception("Failed to start campaign")
        if state.chat_listener:
            state.chat_listener._running = False
        if created:
            await state.db.close_session(created)
        return CampaignStartResponse(
            status="error",
            session_id="",
            campaign_name=request.campaign_name,
            error=type(e).__name__,
        )


@router.post("/api/session/end", response_model=SessionEndResponse)
async def end_session_endpoint(request: SessionEndRequest, state: AppState = Depends(get_app_state)):
    async with state.session_transition:
        return await _end_session(request, state)


async def _end_session(request, state):

    """End the current session prematurely.

    This generates a session summary and marks the session as ended.
    Players can use this at any time during gameplay.
    """
    try:
        # Pause the chat listener if running
        if state.chat_listener and state.chat_listener._running:
            state.chat_listener._running = False
            await broadcast_state_update({"type": "ai_paused", "reason": request.reason})

        # Get active session
        session_id = await state.db.get_active_session()
        if not session_id:
            return SessionEndResponse(
                status="no_active_session",
                session_id="",
                campaign_name="",
                message="No active session to end.",
            )

        campaign_name = (await state.db.get_active_session_info() or {}).get("campaign") or ""
        # The same close as "/gm end session": without it this session never
        # reached campaign memory, and the next one opened without a recap.
        summary_text = ""
        if state.chat_listener:
            summary_text = await state.chat_listener.end_session(session_id, campaign_name)
        else:
            await state.db.close_session(session_id)

        # Broadcast end event
        await broadcast_state_update({
            "type": "session_ended",
            "session_id": session_id,
            "reason": request.reason,
            "summary": summary_text,
        })

        return SessionEndResponse(
            status="ended",
            session_id=session_id,
            campaign_name=campaign_name,
            summary=summary_text,
            message=f"Session {session_id} ended. {request.reason}",
        )
    except Exception as e:
        logger.exception("Failed to end session")
        return SessionEndResponse(
            status="error",
            session_id="",
            campaign_name="",
            error=type(e).__name__,
        )


@router.get("/api/campaign/list", response_model=CampaignListResponse)
async def list_campaigns_endpoint(state: AppState = Depends(get_app_state)):

    """List all generated campaigns in the vault."""
    try:
        from campaign.obsidian_sync import list_campaigns
        campaigns = list_campaigns()
        return CampaignListResponse(campaigns=campaigns)
    except Exception as e:
        return CampaignListResponse(
            campaigns=[],
            error=type(e).__name__,
        )


@router.get("/api/campaign/get/{campaign_name}")
async def get_campaign_endpoint(campaign_name: str, state: AppState = Depends(get_app_state)):

    """Get a specific campaign's data."""
    try:
        from campaign.obsidian_sync import get_campaign_manifest, get_campaign_folder, resolve_vault_path

        vault = resolve_vault_path(settings.campaign_vault_path)
        folder = get_campaign_folder(vault, campaign_name)

        manifest = get_campaign_manifest(folder)
        if manifest:
            # Also load the campaign JSON
            import json
            campaign_file = folder / "campaign.json"
            if campaign_file.exists():
                with open(campaign_file) as f:
                    data = json.load(f)
                manifest["data"] = data

            # Add computed counts for frontend display
            manifest["npc_count"] = len(manifest.get("npcs", []))
            manifest["location_count"] = len(manifest.get("locations", [])) or len(manifest.get("locations_list", [])) or 0
            manifest["quest_count"] = len(manifest.get("quests", [])) or len(manifest.get("quest_logs", [])) or 0
            manifest["journal_entries"] = len(manifest.get("journal_entries", []))

            return manifest
        return JSONResponse(
            status_code=404,
            content=ErrorResponse(
                status="error",
                error=f"Campaign '{campaign_name}' not found",
                code="CAMPAIGN_NOT_FOUND"
            ).model_dump()
        )
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Failed to load campaign: {type(e).__name__}",
                code="CAMPAIGN_LOAD_FAILED"
            ).model_dump()
        )


class CampaignDeleteRequest(BaseModel):
    """Request body for deleting a campaign."""
    name: str


@router.post("/api/campaign/delete", response_model=dict)
async def delete_campaign_endpoint(request: CampaignDeleteRequest, state: AppState = Depends(get_app_state)):
    """Delete a campaign from the vault and clear its recorded DB history."""
    try:
        from campaign.obsidian_sync import delete_campaign
        deleted = await delete_campaign(request.name)
        if deleted:
            await _clear_campaign_db_state(state, request.name)
        return {"status": "deleted" if deleted else "not_found"}
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Failed to delete campaign: {type(e).__name__}",
                code="CAMPAIGN_DELETE_FAILED"
            ).model_dump()
        )


@router.post("/api/campaign/enrich-scenes")
async def enrich_scenes_endpoint(state: AppState = Depends(get_app_state)):
    """Manually trigger enrichment (place walls, lights, sounds) on deployed scenes."""
    require_foundry(state)
    if not state.campaign_loader or not state.campaign_loader.current_campaign_name:
        raise ApiError("No campaign currently loaded", "NO_CAMPAIGN_LOADED", 400)

    campaign_name = state.campaign_loader.current_campaign_name
    store = CampaignStore(campaign_name)
    campaign_data = await store.load()
    deployment = await store.load_deployment()
    if not deployment:
        raise ApiError(f"Deployment state not found for {campaign_name}", "DEPLOYMENT_NOT_FOUND", 404)

    try:
        # Run enrichment
        from campaign.orchestrator import CampaignOrchestrator

        orchestrator = CampaignOrchestrator()
        result = await orchestrator.enrich_scenes(
            campaign_data=campaign_data,
            foundry_client=state.foundry_client,
            deployment=deployment,
            on_progress=lambda msg, **kw: logger.info(f"[Enrich] {msg}")
        )

        return {
            "status": "ok",
            "message": "Enrichment complete",
            "enriched": result.get("enriched", 0),
            "skipped": result.get("skipped", 0),
            "errors": result.get("errors", [])
        }
    except Exception as e:
        logger.error(f"Enrichment error: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Enrichment failed: {type(e).__name__}",
                code="ENRICHMENT_FAILED"
            ).model_dump()
        )


class OptimizeCampaignRequest(BaseModel):
    """Request to analyze and optimize a campaign."""
    campaign_name: str


@router.post("/api/campaign/analyze-and-optimize")
async def analyze_and_optimize_campaign(request: OptimizeCampaignRequest, state: AppState = Depends(get_app_state)):
    """Analyze campaign and generate module-based optimization recommendations."""
    if not request.campaign_name:
        raise ApiError("Campaign name required", "NO_CAMPAIGN_PROVIDED", 400)

    world_error = await _select_campaign_world(request.campaign_name, state)
    if world_error:
        raise ApiError(world_error, "FOUNDRY_UNAVAILABLE", 503)
    require_foundry(state)

    store = CampaignStore(request.campaign_name)
    campaign_data = await store.load()

    try:
        # Analyze locally (fast, no LLM) and APPLY the enhancements directly:
        # walls, doors, lights, sounds, and fog/vision config on deployed
        # scenes. The previous implementation spent 30+ minutes of LLM calls
        # (module discovery, synergy mapping, story enrichment) producing a
        # report that was never applied to Foundry.
        from campaign.analyzer import CampaignAnalyzer
        from campaign.orchestrator import CampaignOrchestrator

        analyzer = CampaignAnalyzer()
        analysis = await analyzer.analyze_campaign(campaign_data)

        orch = CampaignOrchestrator()
        scan = await orch.scan_foundry_world(state.foundry_client)
        active_modules = scan.get("active_modules", {})

        # Apply scene enrichment to everything this campaign has deployed
        enrich_summary = {"enriched": 0, "skipped": 0, "errors": ["not deployed yet — deploy the campaign first"]}
        deployment = await store.load_deployment()
        if deployment:
            enrich_summary = await orch.enrich_scenes(
                campaign_data, state.foundry_client, deployment
            )

        recommendations = [{
            "priority": "high",
            "category": "Applied",
            "count": enrich_summary.get("enriched", 0),
            "action": (
                f"Enriched {enrich_summary.get('enriched', 0)} scene(s) with walls, "
                f"lights, sounds, and fog/vision config ({enrich_summary.get('skipped', 0)} skipped)"
            ),
            "details": enrich_summary.get("errors", [])[:3],
        }]
        for gap in analysis.get("immersion_gaps", [])[:3]:
            recommendations.append({
                "priority": "medium",
                "category": "Immersion Gap",
                "count": 1,
                "action": gap if isinstance(gap, str) else str(gap),
                "details": [],
            })

        return {
            "status": "complete",
            "campaign_name": request.campaign_name,
            "analysis": {
                "scene_count": len(analysis.get("scenes", [])),
                "encounter_count": len(analysis.get("encounters", [])),
                "npc_count": len(analysis.get("npcs", [])),
                "narrative_arcs": len(analysis.get("narrative_arcs", [])),
                "drama_analysis": analysis.get("pacing", {}),
                "immersion_gaps_identified": len(analysis.get("immersion_gaps", [])),
            },
            "modules": {
                "total_installed": len(active_modules),
                "enabled": len(active_modules),
                "modules_list": [
                    {
                        "id": mid,
                        "name": info.get("title", mid),
                        "enabled": True,
                        "capabilities": [],
                        "narrative_uses": [],
                    }
                    for mid, info in active_modules.items()
                ],
            },
            "applied": {
                "scenes_enriched": enrich_summary.get("enriched", 0),
                "scenes_skipped": enrich_summary.get("skipped", 0),
                "errors": enrich_summary.get("errors", []),
            },
            "synergies": {
                "scene_synergies": enrich_summary.get("enriched", 0),
                "encounter_synergies": 0,
                "npc_synergies": 0,
                "immersion_gap_fills": 0,
                "details": {},
            },
            "enhancements": {"applied": True},
            "recommendations": recommendations,
        }

    except Exception as e:
        logger.error(f"Campaign optimization error: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Campaign optimization failed: {type(e).__name__}",
                code="OPTIMIZATION_FAILED"
            ).model_dump()
        )


class OptimizeSceneRequest(BaseModel):
    """Request to optimize a newly created scene."""
    scene: dict
    campaign_name: Optional[str] = None


class OptimizeEncounterRequest(BaseModel):
    """Request to optimize a newly created encounter."""
    encounter: dict
    campaign_name: Optional[str] = None


class OptimizeQuestRequest(BaseModel):
    """Request to optimize a newly created quest."""
    quest: dict
    campaign_name: Optional[str] = None


@router.post("/api/campaign/auto-optimize-scene")
async def auto_optimize_scene(request: OptimizeSceneRequest, state: AppState = Depends(get_app_state)):
    """Auto-optimize a newly created scene with module enhancements."""
    if not state.campaign_loader or not state.foundry_client or not state.foundry_client.is_connected:
        return JSONResponse(
            status_code=503,
            content=ErrorResponse(
                status="error",
                error="Foundry not connected or campaign loader not ready",
                code="AUTO_OPTIMIZE_NOT_READY"
            ).model_dump()
        )

    try:
        from campaign.auto_optimizer import AutoOptimizer

        campaign_name = request.campaign_name or state.campaign_loader.current_campaign_name
        if not campaign_name:
            return JSONResponse(
                status_code=400,
                content=ErrorResponse(
                    status="error",
                    error="No campaign name provided or loaded",
                    code="NO_CAMPAIGN"
                ).model_dump()
            )

        campaign_data = await CampaignStore(campaign_name).load()

        optimizer = AutoOptimizer(
            llm_manager=state.llm_manager,
            foundry_client=state.foundry_client
        )
        result = await optimizer.optimize_new_scene(request.scene, campaign_data)

        return {
            "status": "optimized",
            "scene": request.scene.get("name"),
            "enhancements": result,
        }

    except Exception as e:
        logger.error(f"Scene auto-optimization error: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Scene auto-optimization failed: {type(e).__name__}",
                code="SCENE_OPTIMIZE_FAILED"
            ).model_dump()
        )


@router.post("/api/campaign/auto-optimize-encounter")
async def auto_optimize_encounter(request: OptimizeEncounterRequest, state: AppState = Depends(get_app_state)):
    """Auto-optimize a newly created encounter with module enhancements."""
    if not state.campaign_loader or not state.foundry_client or not state.foundry_client.is_connected:
        return JSONResponse(
            status_code=503,
            content=ErrorResponse(
                status="error",
                error="Foundry not connected or campaign loader not ready",
                code="AUTO_OPTIMIZE_NOT_READY"
            ).model_dump()
        )

    try:
        from campaign.auto_optimizer import AutoOptimizer

        campaign_name = request.campaign_name or state.campaign_loader.current_campaign_name
        if not campaign_name:
            return JSONResponse(
                status_code=400,
                content=ErrorResponse(
                    status="error",
                    error="No campaign name provided or loaded",
                    code="NO_CAMPAIGN"
                ).model_dump()
            )

        campaign_data = await CampaignStore(campaign_name).load()

        optimizer = AutoOptimizer(
            llm_manager=state.llm_manager,
            foundry_client=state.foundry_client
        )
        result = await optimizer.optimize_new_encounter(request.encounter, campaign_data)

        return {
            "status": "optimized",
            "encounter": request.encounter.get("name"),
            "enhancements": result,
        }

    except Exception as e:
        logger.error(f"Encounter auto-optimization error: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Encounter auto-optimization failed: {type(e).__name__}",
                code="ENCOUNTER_OPTIMIZE_FAILED"
            ).model_dump()
        )


@router.post("/api/campaign/auto-optimize-quest")
async def auto_optimize_quest(request: OptimizeQuestRequest, state: AppState = Depends(get_app_state)):
    """Auto-optimize a newly created quest with narrative enhancements."""
    if not state.campaign_loader or not state.foundry_client or not state.foundry_client.is_connected:
        return JSONResponse(
            status_code=503,
            content=ErrorResponse(
                status="error",
                error="Foundry not connected or campaign loader not ready",
                code="AUTO_OPTIMIZE_NOT_READY"
            ).model_dump()
        )

    try:
        from campaign.auto_optimizer import AutoOptimizer

        campaign_name = request.campaign_name or state.campaign_loader.current_campaign_name
        if not campaign_name:
            return JSONResponse(
                status_code=400,
                content=ErrorResponse(
                    status="error",
                    error="No campaign name provided or loaded",
                    code="NO_CAMPAIGN"
                ).model_dump()
            )

        campaign_data = await CampaignStore(campaign_name).load()

        optimizer = AutoOptimizer(
            llm_manager=state.llm_manager,
            foundry_client=state.foundry_client
        )
        result = await optimizer.optimize_new_quest(request.quest, campaign_data)

        return {
            "status": "optimized",
            "quest": request.quest.get("title"),
            "enhancements": result,
        }

    except Exception as e:
        logger.error(f"Quest auto-optimization error: {e}", exc_info=True)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(
                status="error",
                error=f"Quest auto-optimization failed: {type(e).__name__}",
                code="QUEST_OPTIMIZE_FAILED"
            ).model_dump()
        )


class CampaignEnrichRequest(BaseModel):
    """Request body for folding extra source material into an existing campaign."""
    campaign_name: str
    source_path: Optional[str] = None      # a PDF/.md/.txt file, or a folder of them
    journal_pack: Optional[str] = None     # a Foundry JournalEntry compendium pack
    journal_folder: Optional[str] = None   # a Foundry world journal folder
    force: bool = False                    # redo a source that was already added


class CampaignEnrichResponse(BaseModel):
    status: str
    campaign_name: str
    sources: List[Dict[str, Any]] = Field(default_factory=list)
    skipped: List[str] = Field(default_factory=list)
    maps: List[str] = Field(default_factory=list)
    conflicts: int = 0
    reloaded: bool = False
    error: Optional[str] = None


@router.post("/api/campaign/enrich", response_model=CampaignEnrichResponse)
async def enrich_campaign_endpoint(request: CampaignEnrichRequest, state: AppState = Depends(get_app_state)):
    """Fold additional source material into an existing campaign's world and lore.

    Adds to Worldbuilding/History and to NPCs, locations, factions and
    artifacts without regenerating anything; existing content wins, and
    contradictions are queued for canon review (GET /api/canon/pending).
    """
    from campaign.orchestrator import CampaignOrchestrator
    import httpx

    def fail(error: str) -> CampaignEnrichResponse:
        return CampaignEnrichResponse(status="error", campaign_name=request.campaign_name, error=error)

    if not (request.source_path or request.journal_pack or request.journal_folder):
        return fail("Give a source_path, journal_pack or journal_folder")

    source_path = None
    if request.source_path:
        # The path is user input and its files are read and sent to the LLM, so
        # it must sit under an allowed source root; one message for "missing"
        # and "outside" so this can't be used to probe the filesystem.
        source_path = resolve_within_roots(request.source_path, settings.source_roots)
        if source_path is None or not os.path.exists(source_path):
            return fail("Source path not found, or outside the allowed source folders (see SOURCE_ROOTS)")

    uses_foundry = bool(request.journal_pack or request.journal_folder)
    if uses_foundry:
        world_error = await _select_campaign_world(request.campaign_name, state)
        if world_error:
            return fail(world_error)

    pending: Optional[set] = None

    async def conflict_sink(claim: str, rationale: str, existing: str) -> bool:
        """Queue a conflict for canon review; False if it was not recorded
        (no database, or the same claim is already waiting for review)."""
        nonlocal pending
        if not state.db:
            return False
        if pending is None:
            pending = {(p["campaign"], p["fact"]) for p in await state.db.get_pending_canon_proposals()}
        if (request.campaign_name, claim) in pending:
            return False
        await state.db.create_canon_proposal(
            session_id="enrichment", campaign=request.campaign_name, fact=claim,
            confidence="medium", rationale=rationale, contradiction_note=existing or None)
        pending.add((request.campaign_name, claim))
        return True

    llm_client = httpx.AsyncClient(timeout=300)
    try:
        result = await CampaignOrchestrator().enrich_campaign(
            campaign_name=request.campaign_name,
            llm_client=llm_client,
            source_path=source_path,
            journal_pack=request.journal_pack,
            journal_folder=request.journal_folder,
            foundry_client=state.foundry_client if state.foundry_client and state.foundry_client.is_connected else None,
            vault_path=settings.campaign_vault_path,
            force=request.force,
            conflict_sink=conflict_sink,
        )
        reloaded = False
        loader = state.campaign_loader
        if (result.get("sources") or result.get("maps")) and loader and loader.current_campaign_name == request.campaign_name:
            await loader.reload()
            if state.llm_manager:
                state.llm_manager.refresh_campaign_context()
            reloaded = True
        return CampaignEnrichResponse(
            status=result.get("status", "error"), campaign_name=request.campaign_name,
            sources=result.get("sources", []), skipped=result.get("skipped", []), maps=result.get("maps", []),
            conflicts=result.get("conflicts", 0), reloaded=reloaded, error=result.get("error"))
    except Exception as e:
        logger.exception("Campaign enrichment failed")
        return fail(type(e).__name__)
    finally:
        await llm_client.aclose()
