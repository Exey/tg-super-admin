"""Batch-download the stories of users / channels into a chosen folder.

GHOST MODE: this tool never marks anything as viewed. Telegram only records
a story view when a client sends `stories.ReadStories` or
`stories.IncrementStoryViews`; listing stories (`GetPeerStories`,
`GetPinnedStories`, `GetStoriesByID`) and downloading their media do not.
So the owner of a story never sees this account in their viewers list. That
holds for every target — users and channels alike — and there is no switch
to turn it off: the two "view" requests are simply never imported here.

Per target we save both the currently active stories and the ones pinned to
the profile ("all stories" a viewer can get at). Archived stories are only
visible to their owner, so they are out of reach.

Layout: <output>/<username or user_<id>/channel_<id>>/<date>_story_<id>.<ext>
(date first, so a file manager lists them in chronological order)
Re-running is cheap: stories already on disk are skipped, so you can run the
same list daily to catch new ones before they expire.
"""
from __future__ import annotations

import asyncio
import glob
import os
import re

from .common import resolve_entity, retry

TARGET_DELAY = 1.0   # seconds between targets — keeps FloodWait away on long lists
PINNED_PAGE = 100    # page size for pinned stories
BY_ID_CHUNK = 50     # ids per GetStoriesByID call


def parse_targets(text: str) -> list[str]:
    """Split a free-form list (newlines / commas / semicolons / spaces) into
    unique targets, keeping the order they were typed in. `@alice`, `alice`
    and `https://t.me/alice` count as the same target."""
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[\s,;]+", text or ""):
        part = part.strip()
        key = re.sub(r"^(?:https?://)?(?:t\.me/)?@?", "", part, flags=re.I).lower()
        if part and key not in seen:
            seen.add(key)
            out.append(part)
    return out


def _folder_name(entity) -> str:
    """Stable, filesystem-safe folder name: the @username if there is one,
    otherwise the numeric ID (prefixed by kind — user and channel IDs live in
    separate namespaces and can collide)."""
    from telethon.tl.types import User

    username = getattr(entity, "username", None)
    if not username:
        for u in getattr(entity, "usernames", None) or []:
            if getattr(u, "active", False):
                username = u.username
                break
    if username:
        return re.sub(r"[^\w\-.]", "_", username)
    kind = "user" if isinstance(entity, User) else "channel"
    return f"{kind}_{entity.id}"


def _label(entity, raw: str) -> str:
    name = getattr(entity, "title", None) or " ".join(filter(None, [
        getattr(entity, "first_name", None), getattr(entity, "last_name", None),
    ])).strip()
    username = getattr(entity, "username", None)
    return " ".join(filter(None, [name, f"(@{username})" if username else ""])) or raw


async def _fetch_stories(client, ctx, entity) -> dict:
    """Active + pinned stories of one peer, as {story_id: StoryItem}."""
    from telethon import types
    from telethon.tl.functions.stories import (
        GetPeerStoriesRequest, GetPinnedStoriesRequest, GetStoriesByIDRequest,
    )

    items: dict[int, types.StoryItem] = {}
    skipped: list[int] = []

    def take(story_list) -> None:
        for s in story_list or []:
            if isinstance(s, types.StoryItem):
                items[s.id] = s
            elif isinstance(s, types.StoryItemSkipped):
                skipped.append(s.id)  # exists, but Telegram sent only a stub
            # StoryItemDeleted: nothing left to save

    active = await retry(ctx, client, GetPeerStoriesRequest(entity))
    if active is not None:
        take(active.stories.stories)

    offset = 0
    while not ctx.cancelled():
        page = await retry(ctx, client, GetPinnedStoriesRequest(
            entity, offset_id=offset, limit=PINNED_PAGE))
        if page is None or not page.stories:
            break
        take(page.stories)
        if len(page.stories) < PINNED_PAGE:
            break
        next_offset = min(s.id for s in page.stories)
        if offset and next_offset >= offset:
            break  # server ignored the offset — don't loop forever
        offset = next_offset

    missing = [i for i in skipped if i not in items]
    for k in range(0, len(missing), BY_ID_CHUNK):
        if ctx.cancelled():
            break
        full = await retry(ctx, client, GetStoriesByIDRequest(
            entity, id=missing[k:k + BY_ID_CHUNK]))
        if full is not None:
            take(full.stories)
    return items


def _already_saved(folder: str, story_id: int) -> bool:
    base = os.path.join(glob.escape(folder), f"*_story_{story_id}")
    return bool(glob.glob(base) or glob.glob(base + ".*"))


async def _save_story(client, ctx, folder: str, story) -> str | None:
    """Download one story; returns the final path, or None on failure.

    Downloads under a dot-prefixed temp name and renames on success, so a
    crash or a failed download can never leave a half-written file that the
    next run would mistake for a finished one.
    """
    stamp = story.date.astimezone().strftime("%Y-%m-%d_%H-%M-%S") if story.date else "undated"
    final_base = os.path.join(folder, f"{stamp}_story_{story.id}")
    tmp_base = os.path.join(folder, f".tmp_story_{story.id}")
    tmp_path = None
    try:
        tmp_path = await retry(ctx, client.download_media, story.media, file=tmp_base)
        if not tmp_path:
            return None
        final = final_base + os.path.splitext(tmp_path)[1]
        os.replace(tmp_path, final)
        return final
    except Exception as e:  # noqa: BLE001 - reported per story
        ctx.log(f"  ! story {story.id}: download failed: {type(e).__name__}: {e}")
        return None
    finally:
        for leftover in glob.glob(glob.escape(tmp_base) + "*"):
            try:
                os.remove(leftover)
            except OSError:
                pass


async def run_stories_saver(client, p: dict, ctx) -> str:
    """p: targets (list of @username / t.me link / numeric ID), output_folder"""
    targets = list(p["targets"])
    out = p["output_folder"]
    os.makedirs(out, exist_ok=True)
    ctx.log("👻 Ghost mode: stories are downloaded WITHOUT being marked as viewed.")
    ctx.log(f"{len(targets)} target(s) → {out}")

    saved = existing = empty = failed = 0
    for i, raw in enumerate(targets, 1):
        if ctx.cancelled():
            break
        try:
            entity = await resolve_entity(client, raw)
            folder = os.path.join(out, _folder_name(entity))
            ctx.log(f"[{i}/{len(targets)}] {_label(entity, raw)}")
            stories = await _fetch_stories(client, ctx, entity)
            if not stories:
                ctx.log("  no stories")
                empty += 1
            else:
                ctx.log(f"  {len(stories)} stor{'y' if len(stories) == 1 else 'ies'} found")
                os.makedirs(folder, exist_ok=True)
            for sid in sorted(stories):
                if ctx.cancelled():
                    break
                if _already_saved(folder, sid):
                    existing += 1
                    continue
                path = await _save_story(client, ctx, folder, stories[sid])
                if path:
                    saved += 1
                    ctx.log(f"  ✓ {os.path.basename(path)}")
                elif not ctx.cancelled():
                    failed += 1
        except Exception as e:  # noqa: BLE001 - one bad target must not stop the batch
            ctx.log(f"  ! {raw}: {type(e).__name__}: {e}")
            failed += 1
        ctx.progress(i, len(targets))
        if i < len(targets) and not ctx.cancelled():
            await asyncio.sleep(TARGET_DELAY)

    return (f"{saved} saved, {existing} already on disk, "
            f"{empty} target(s) without stories, {failed} failed → {out}")
