"""Loading the products and prices once, and downloading a backup."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import FileResponse, Response

from app import audit, db, saving
from app.actors import Problem, require
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm, PortalDep

router = APIRouter(prefix="/office/settings")
MOST = 15 * 1024 * 1024


@router.get("/files")
def page(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    return core.page(
        request, "office/setup.html", tab="today", view="files", empty=core.is_empty(conn)
    )


@router.post("/files/load")
def load(
    request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep, form: OfficeForm
) -> Response:
    require(actor, "manage")
    upload = form.get("file")
    content = b"" if upload is None or isinstance(upload, str) else upload.file.read(MOST + 1)
    if not content or len(content) > MOST:
        raise Problem("Pick the setup file. It can be up to 15 MB.")
    words = saving.load_setup(conn, actor, portal.config, content)
    core.use_pictures(request.app)
    return core.go("/office", f"Loaded {words}.")


@router.post("/files/backup")
def backup(
    portal: PortalDep, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, tasks: BackgroundTasks
) -> Response:
    """Only the owner: it holds every store's details."""
    require(actor, "approve")
    place = Path(tempfile.mkdtemp())
    try:
        saved = saving.backup(portal.config, place)
    except BaseException:
        shutil.rmtree(place, ignore_errors=True)
        raise
    with db.tx(conn):
        audit.write(conn, actor, "downloaded", "backup", 0, "Backup downloaded")
    tasks.add_task(shutil.rmtree, place, ignore_errors=True)
    return FileResponse(saved, filename=saved.name, media_type="application/zip", background=tasks)
