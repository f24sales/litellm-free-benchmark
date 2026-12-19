"""Authenticated gallery shared with the MCP tools."""
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from .rpc import call

router = APIRouter(prefix="/api/renderings")


@router.get("")
def renderings(name: str | None = None, cand: str | None = None):
    return JSONResponse(call("list_renderings", name=name, cand=cand),
                        headers={"Cache-Control": "private, no-store"})


@router.get("/{name}/{cand}/{view}")
def rendering(name: str, cand: str, view: str, revision: str | None = None):
    data = call("get_rendering", name=name, cand=cand, view=view, revision=revision)
    return Response(data, media_type="image/png", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })


@router.get("/{name}/{cand}")
def status(name: str, cand: str):
    return call("render_status", name=name, cand=cand)


@router.post("/{name}/{cand}")
def refresh(name: str, cand: str):
    return call("render_now", name=name, cand=cand)
