"""Private validation rooms: projects only named people can open, that accept real (anonymised) notes, and that are
deleted on an end date.

Configured on the server, never in the page: NDIM_PRIVATE_WORKSPACES is JSON, for example
  {"validation-cookstoves": {"members": ["a@example.org"], "until": "2026-12-31", "title": "Validation · Cookstoves"}}

- Who may open a room comes from the verified Cloudflare Access login (identity.py), not from the shared access key.
  Everyone else gets 404 for anything in the room, and the room is left out of the project list.
- The check sits in engine_store.folder, which journeys, chats and experiments all go through, and in a path check
  for every /workspaces/<room>/... route.
- Real notes are accepted in a room even where the rest of the hosted engine is synthetic-only.
- On the end date the nightly job (/srv/ndim/scrap.sh) deletes the room; a member can also delete it at once with
  DELETE /engine/private/{room}. Either way a certificate with counts and hashes (no text) is written to the data
  folder's deletion log. Nightly backups leave rooms out, so no copy outlives the room.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil

from fastapi import APIRouter, HTTPException

from . import identity
from .storage import app_paths

router = APIRouter(prefix='/engine/private', tags=['private-rooms'])
ROOM_PATH = re.compile(r'^/(?:engine/|agent/)?workspaces/([^/]+)(?:/|$)')


def rooms() -> dict:
    try:
        data = json.loads(os.getenv('NDIM_PRIVATE_WORKSPACES') or '{}')
    except ValueError:
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def is_room(workspace: str | None) -> bool:
    return bool(workspace) and workspace in rooms()


def may_enter(workspace: str) -> bool:
    room = rooms().get(workspace)
    if room is None:
        return True
    email = identity.current_email.get()
    return bool(email) and email in [m.strip().lower() for m in room.get('members', [])]


def require(workspace: str):
    """404 (not 403: the room's existence is not disclosed) for anyone not on the room's list."""
    if not may_enter(workspace):
        raise HTTPException(404, 'Project not found')


def refusal_for_path(path: str):
    m = ROOM_PATH.match(path)
    return None if not m or may_enter(m.group(1)) else (404, 'Project not found')


def visible(rows: list[dict]) -> list[dict]:
    return [{**row, **({'private_room': rooms()[row['workspace_id']]} if is_room(row.get('workspace_id')) else {})}
            for row in rows if may_enter(row.get('workspace_id', ''))]


def _room_dir(workspace: str):
    return app_paths()['workspaces'] / workspace


def scrap(workspace: str, by: str) -> dict:
    """Delete everything in a room and write a certificate without any note text."""
    folder = _room_dir(workspace)
    files, notes, journeys = 0, 0, 0
    digest = hashlib.sha256()
    if folder.exists():
        for path in sorted(folder.rglob('*')):
            if path.is_file():
                files += 1
                digest.update(path.read_bytes())
                if path.parent.name == 'engine-journeys' and path.suffix == '.json':
                    journeys += 1
                    try:
                        notes += len(json.loads(path.read_text(encoding='utf-8')).get('records', []))
                    except (OSError, ValueError):
                        pass
        shutil.rmtree(folder)
    certificate = {'type': 'private_room_scrapped', 'workspace_id': workspace, 'by': by,
                   'at': dt.datetime.now(dt.timezone.utc).isoformat(), 'files_deleted': files, 'analyses_deleted': journeys,
                   'notes_deleted': notes, 'content_sha256': digest.hexdigest(),
                   'note': 'All notes, transcripts, analyses, chats and recipes in this room were deleted. No text is kept.'}
    log = app_paths()['data'] / 'deletions.jsonl'
    with log.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(certificate) + '\n')
    return certificate


@router.get('/{workspace}')
def room_status(workspace: str):
    require(workspace)
    room = rooms().get(workspace)
    if not room:
        raise HTTPException(404, 'Project not found')
    return {'workspace_id': workspace, 'title': room.get('title'), 'members': room.get('members', []), 'until': room.get('until')}


@router.delete('/{workspace}')
def scrap_now(workspace: str):
    require(workspace)
    if not is_room(workspace):
        raise HTTPException(404, 'Project not found')
    return scrap(workspace, identity.current_email.get() or 'unknown')


def expired(today: dt.date | None = None) -> list[str]:
    today = today or dt.date.today()
    out = []
    for name, room in rooms().items():
        try:
            if dt.date.fromisoformat(room.get('until', '')) < today:
                out.append(name)
        except ValueError:
            continue
    return out


if __name__ == '__main__':  # nightly: python -m app.private_rooms  (deletes rooms past their end date)
    for name in expired():
        if _room_dir(name).exists():
            print(json.dumps(scrap(name, 'scheduled end date')))
