"""Prepare a silent scene clip outside play. Only an explicit --render can incur a charge."""
import argparse
import asyncio
import hashlib
import json
import os
import re
from pathlib import Path

import httpx

from foundry.module_deploy import resolve_modules_path

ENDPOINT = "https://api.ltx.io/v2/text-to-video"
CACHE = Path(__file__).resolve().parents[1] / "campaign_assets" / "ltx"
KINDS = ("arrival", "vision", "memory", "dream")


async def render(prompt, key, client, cache=CACHE):
    payload = dict(prompt=prompt, model="ltx-2-5-pro", resolution="1920x1080",
                   duration=8, fps=24, generate_audio=False)
    ident = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    clip, job = cache / (ident + ".mp4"), cache / (ident + ".job")
    if clip.exists():
        return clip
    if not key:
        raise ValueError("Set LTX_API_KEY in the rendering environment")
    auth = {"Authorization": "Bearer " + key}
    if not job.exists():
        res = await client.post(ENDPOINT, json=payload, headers={**auth, "Idempotency-Key": ident})
        res.raise_for_status()
        job.write_text(res.json()["id"])
    for _ in range(120):
        res = await client.get(f"{ENDPOINT}/{job.read_text()}", headers=auth)
        res.raise_for_status()
        info = res.json()
        if info["status"] == "failed":
            raise RuntimeError("LTX generation failed. Inspect the saved job before resubmitting.")
        if info["status"] == "completed":
            url = info["result"]["video_url"]
            if not url.startswith("https://"):
                raise ValueError("Expected HTTPS video URL")
            video = await client.get(url)
            video.raise_for_status()
            if video.content[4:8] != b"ftyp":
                raise ValueError("LTX returned an invalid MP4")
            tmp = clip.with_suffix(".part")
            tmp.write_bytes(video.content)
            tmp.replace(clip)
            return clip
        await asyncio.sleep(5)
    raise TimeoutError("LTX still processing. Run the same command to resume.")


def install(clip, modules, world, scene, kind):
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", v) for v in (world, scene)) or kind not in KINDS:
        raise ValueError("Invalid world, scene or cinematic kind")
    dest = modules.parent / "ai-gm-cinematic" / world / scene / (kind + ".mp4")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.read_bytes() == clip.read_bytes():
        return dest
    with dest.open("xb") as out:
        out.write(clip.read_bytes())
    return dest


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt", required=True, help="Original description, sent to LTX only with --render")
    parser.add_argument("--render", action="store_true", help="Submit one 8s Pro clip, estimated USD 1.36")
    parser.add_argument("--install", nargs=3, metavar=("WORLD_ID", "SCENE_ID", "KIND"))
    args = parser.parse_args()
    if not args.render:
        print("Preview only. 8 seconds, 1080p, silent, estimated USD 1.36. Add --render to submit.")
        return
    async with httpx.AsyncClient(timeout=90) as client:
        clip = await render(args.prompt, os.getenv("LTX_API_KEY"), client)
    print(clip)
    if args.install:
        from config import settings
        modules = resolve_modules_path(settings.foundry_modules_path)
        if not modules:
            raise RuntimeError("Set FOUNDRY_MODULES_PATH to install locally")
        print(install(clip, modules, *args.install))


if __name__ == "__main__":
    asyncio.run(main())
