"""The self-improvement API (P5a Task 2: the bucket list; Task 8 adds more).
Mounted inside `api_router`, so every route has its login and same-origin
guards."""

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from switchboard.core.runs import RunManager
from switchboard.improve import bucket, scout  # P5a Task 5: scout

MAX_BYTES = 200_000  # of UTF-8, not characters


class BucketOut(BaseModel):
    text: str
    etag: str
    added: list[str] = []
    unchanged: int = 0
    removed: list[str] = []
    refused: list[str] = []


class BucketIn(BaseModel):
    text: str
    etag: str  # the etag of the text the operator opened


# P5a Task 5
class PasteIn(BaseModel):
    text: str


class PasteOut(BaseModel):
    added: int


# end P5a Task 5


def improve_router(manager: RunManager) -> APIRouter:
    router = APIRouter(prefix="/improve")
    core = manager.core
    config = manager.config
    path = bucket.bucket_path(config)
    bucket.cleanup_temp(path)

    @router.get("/bucket", response_model=BucketOut)
    async def get_bucket() -> BucketOut:
        text = await asyncio.to_thread(bucket.read, path)
        return BucketOut(text=text, etag=bucket.etag(text))

    def save(body: BucketIn) -> None:
        if len(body.text.encode("utf-8")) > MAX_BYTES:
            raise HTTPException(422, f"the bucket list is over {MAX_BYTES} bytes")
        with bucket.locked(path):
            if bucket.etag(bucket.read(path)) != body.etag:
                raise HTTPException(
                    409, "the bucket list changed since you opened it"
                )
            bucket.write(path, body.text)

    @router.put("/bucket", response_model=BucketOut)
    async def put_bucket(body: BucketIn) -> BucketOut:
        await asyncio.to_thread(save, body)
        res = bucket.sync(core, config, path)  # the event loop owns the db
        text = bucket.read(path)
        return BucketOut(text=text, etag=bucket.etag(text), **vars(res))

    # P5a Task 5: "Paste ideas" (Grok text) through the same parser as Scout.
    @router.post("/paste", response_model=PasteOut)
    async def paste(body: PasteIn) -> PasteOut:
        if len(body.text.encode("utf-8")) > scout.PASTE_MAX_BYTES:
            raise HTTPException(422, f"over {scout.PASTE_MAX_BYTES} bytes")
        return PasteOut(added=scout.ingest(core, body.text))

    # end P5a Task 5

    return router
