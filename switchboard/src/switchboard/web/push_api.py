"""086 T8: web push subscriptions (spec §5, R39, R40).

`GET /api/push/config`: `{enabled, vapid_public_key}` (the public key only).
`POST /api/push/subscribe` `{endpoint, keys: {p256dh, auth}}`: 201, or 422
for an endpoint off the push services' hosts or bad keys.
`DELETE /api/push/subscribe` `{endpoint}`: 204 (also when it was not there).

Every route answers 404 while push is off (no `push:` block or no VAPID
key: `web_push.bound` is None). Mounted inside `api_router`: the login and
same-origin guards apply. The endpoint is never echoed back or logged.
"""

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from switchboard.core import web_push
from switchboard.core.service import MAX_ENDPOINT_LENGTH, Core


class PushConfigOut(BaseModel):
    enabled: bool
    vapid_public_key: str


class PushKeysIn(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class PushSubscribeIn(BaseModel):
    endpoint: str = Field(max_length=MAX_ENDPOINT_LENGTH)
    keys: PushKeysIn


class PushSubscribedOut(BaseModel):
    id: str


class PushUnsubscribeIn(BaseModel):
    endpoint: str = Field(max_length=MAX_ENDPOINT_LENGTH)


OFF = "Push is off."
REFUSED = "That endpoint is not a known push service."


def push_router(core: Core) -> APIRouter:
    router = APIRouter()

    def pusher() -> web_push.Pusher:
        p = web_push.bound(core)
        if p is None:
            raise HTTPException(404, OFF)
        return p

    @router.get("/push/config", responses={404: {}})
    async def push_config() -> PushConfigOut:
        return PushConfigOut(enabled=True, vapid_public_key=pusher().public_key)

    @router.post("/push/subscribe", status_code=201, responses={404: {}, 422: {}})
    async def push_subscribe(body: PushSubscribeIn) -> PushSubscribedOut:
        pusher()
        if not web_push.endpoint_allowed(body.endpoint):
            raise HTTPException(422, REFUSED)
        try:
            sub = core.save_push_subscription(
                body.endpoint, body.keys.p256dh, body.keys.auth
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return PushSubscribedOut(id=sub.id)

    @router.delete("/push/subscribe", status_code=204, responses={404: {}})
    async def push_unsubscribe(body: PushUnsubscribeIn) -> Response:
        pusher()
        core.delete_push_subscription(body.endpoint, reason="operator")
        return Response(status_code=204)

    return router
