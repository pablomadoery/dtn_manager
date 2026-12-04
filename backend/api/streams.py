"""Video streaming API: create/stop/delete streams, live + replay HLS, uploads."""

import asyncio
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from backend.services.video import StreamConfig, VideoStreamService

router = APIRouter(prefix="/api/streams", tags=["streams"])

HLS_TYPE = "application/vnd.apple.mpegurl"
NO_CACHE = {"Cache-Control": "no-cache, no-store"}


def get_video(request: Request) -> VideoStreamService:
    svc = getattr(request.app.state, "video", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Video service not initialized")
    return svc


class StreamCreateRequest(BaseModel):
    src: int
    dst: int
    source: Literal["testsrc", "file"] = "testsrc"
    pattern: Literal["testsrc2", "testsrc", "smptehdbars", "smptebars",
                     "rgbtestsrc", "mandelbrot", "life"] = "testsrc2"
    upload_id: Optional[str] = None
    loop: bool = True
    resolution: Literal["320x180", "640x360", "854x480", "1280x720"] = "640x360"
    fps: int = Field(15, ge=1, le=30)
    bitrate_kbps: int = Field(400, ge=50, le=4000)
    segment_seconds: float = Field(2.0, ge=0.5, le=10)
    duration_seconds: int = Field(120, ge=0)
    ttl_seconds: int = Field(600, ge=5, le=86400)
    priority: int = Field(1, ge=0, le=2)
    audio: bool = False
    playout_delay_seconds: Optional[float] = Field(None, ge=0, le=600)
    auto_route: bool = True


# ── Uploads (declared before /{sid} routes) ──────────────────────

@router.get("/uploads")
def list_uploads(video: VideoStreamService = Depends(get_video)):
    return video.uploads.list()


MULTIPART_OVERHEAD = 1 << 20


@router.post("/uploads")
async def upload_video(request: Request, video: VideoStreamService = Depends(get_video)):
    """Upload a source video (multipart field ``file``).

    The size cap is checked on Content-Length BEFORE the body is parsed:
    Starlette spools the whole multipart file to a temporary file first, so a
    check while copying it would only fire after the disk had filled."""
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        raise HTTPException(status_code=411, detail="Content-Length required")
    if int(length) > video.uploads.max_bytes + MULTIPART_OVERHEAD:
        raise HTTPException(status_code=413, detail=(
            f"Video exceeds the upload limit of {video.uploads.max_bytes // (1024 * 1024)} MB"))
    form = await request.form(max_files=1, max_fields=4)
    try:
        file = form.get("file")
        if file is None or isinstance(file, str):
            raise HTTPException(status_code=422, detail="multipart field 'file' is required")
        return await video.uploads.save(file)
    finally:
        await form.close()


@router.delete("/uploads/{upload_id}")
def delete_upload(upload_id: str, video: VideoStreamService = Depends(get_video)):
    video.uploads.delete(upload_id)
    return {"status": "deleted", "id": upload_id}


# ── Streams ──────────────────────────────────────────────────────

@router.get("")
def list_streams(video: VideoStreamService = Depends(get_video)):
    return video.list()


@router.post("")
async def create_stream(req: StreamCreateRequest,
                        video: VideoStreamService = Depends(get_video)):
    cfg = StreamConfig(**req.model_dump())
    stream = await asyncio.to_thread(video.create, cfg)
    return video.to_dict(stream)


@router.get("/{sid:int}")
def get_stream(sid: int, video: VideoStreamService = Depends(get_video)):
    return video.to_dict(video.get(sid))


@router.post("/{sid:int}/stop")
async def stop_stream(sid: int, video: VideoStreamService = Depends(get_video)):
    stream = await asyncio.to_thread(video.stop, sid)
    return video.to_dict(stream)


@router.delete("/{sid:int}")
async def delete_stream(sid: int, video: VideoStreamService = Depends(get_video)):
    await asyncio.to_thread(video.delete, sid)
    return {"status": "deleted", "id": sid}


@router.get("/{sid:int}/live.m3u8")
def live_playlist(sid: int, video: VideoStreamService = Depends(get_video)):
    text = video.live_playlist(sid)
    if text is None:
        raise HTTPException(status_code=404, detail="No segment has been received yet")
    return Response(text, media_type=HLS_TYPE, headers=NO_CACHE)


@router.get("/{sid:int}/replay.m3u8")
def replay_playlist(sid: int, video: VideoStreamService = Depends(get_video)):
    text = video.replay_playlist(sid)
    if text is None:
        raise HTTPException(status_code=404, detail="No segment has been received yet")
    return Response(text, media_type=HLS_TYPE, headers=NO_CACHE)


@router.get("/{sid:int}/segments/{seq:int}.ts")
def get_segment(sid: int, seq: int, video: VideoStreamService = Depends(get_video)):
    path = video.segment_file(sid, seq)
    return FileResponse(path, media_type="video/mp2t",
                        headers={"Cache-Control": "public, max-age=3600"})


@router.get("/{sid:int}/recording.ts")
def download_recording(sid: int, video: VideoStreamService = Depends(get_video)):
    files = video.recording_files(sid)
    if not files:
        raise HTTPException(status_code=404, detail="Nothing has been received yet")

    def chunks():
        # MPEG-TS segments concatenate into one valid TS file.
        for f in files:
            with open(f, "rb") as fh:
                while True:
                    block = fh.read(1 << 16)
                    if not block:
                        break
                    yield block

    return StreamingResponse(
        chunks(), media_type="video/mp2t",
        headers={"Content-Disposition": f'attachment; filename="dtn_stream_{sid}.ts"'})
