"""The self-improvement API (P5a Task 2: the bucket list; Task 8 adds more).
Mounted inside `api_router`, so every route has its login and same-origin
guards."""

import asyncio

from fastapi import APIRouter
from pydantic import BaseModel, Field

from switchboard.core.runs import RunManager
from switchboard.improve import bucket

MAX_BYTES = 200_000


class BucketOut(BaseModel):
    text: str
    added: list[str] = []
    unchanged: int = 0
    removed: list[str] = []
    refused: list[str] = []


class BucketIn(BaseModel):
    text: str = Field(max_length=MAX_BYTES)


def improve_router(manager: RunManager) -> APIRouter:
    router = APIRouter(prefix="/improve")
    core = manager.core
    config = manager.config
    path = bucket.bucket_path(config)

    @router.get("/bucket", response_model=BucketOut)
    async def get_bucket() -> BucketOut:
        return BucketOut(text=await asyncio.to_thread(bucket.read, path))

    @router.put("/bucket", response_model=BucketOut)
    async def put_bucket(body: BucketIn) -> BucketOut:
        await asyncio.to_thread(bucket.write, path, body.text)
        res = bucket.sync(core, config, path)  # the event loop owns the db
        return BucketOut(text=bucket.read(path), **vars(res))

    return router
