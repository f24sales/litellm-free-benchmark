"""Authenticated gallery shared with the MCP tools."""
from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from .api_docs import Gallery, PreviewStatus
from .rpc import call

router = APIRouter(prefix="/api/renderings", tags=["Renderings"])


@router.get("", responses={200: {"model": list[Gallery]}})
def renderings(name: str | None = None, cand: str | None = None):
    """List the latest complete galleries. Use a view ID and revision to fetch a PNG."""
    return JSONResponse(call("list_renderings", name=name, cand=cand),
                        headers={"Cache-Control": "private, no-store"})


@router.get("/{name}/{cand}/{view}", response_class=Response, responses={
    200: {"description": "Rendered view", "content": {
        "image/png": {"schema": {"type": "string", "format": "binary"}}}},
    404: {"description": "No image for this view"},
    409: {"description": "Revision changed. Reload the gallery before requesting a new set."},
})
def rendering(name: str, cand: str, view: str, revision: str | None = None):
    """Download a view. Supply the revision to keep all views on the same snapshot."""
    data = call("get_rendering", name=name, cand=cand, view=view, revision=revision)
    return Response(data, media_type="image/png", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })


@router.get("/{name}/{cand}", responses={200: {"model": PreviewStatus}})
def status(name: str, cand: str):
    """Check whether the saved scene or ground plan is newer than its renderings."""
    return call("render_status", name=name, cand=cand)


@router.post("/{name}/{cand}", responses={
    200: {"model": PreviewStatus},
    409: {"description": "Another preview is rendering"},
})
def refresh(name: str, cand: str):
    """Render a new saved scene or ground plan only. Check GET on this path until rendering finishes."""
    return call("render_now", name=name, cand=cand)
