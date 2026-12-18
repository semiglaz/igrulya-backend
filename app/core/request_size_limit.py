"""ASGI middleware that caps request bodies before multipart parsing."""

from starlette.types import ASGIApp, Message, Receive, Scope, Send


MAX_REQUEST_BODY_BYTES = 105 * 1024 * 1024
_TOO_LARGE_BODY = b'{"detail":"Request body too large"}'


class RequestBodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, max_body_size: int = MAX_REQUEST_BODY_BYTES):
        self.app = app
        self.max_body_size = max_body_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = next(
            (value for name, value in scope.get("headers", []) if name.lower() == b"content-length"),
            None,
        )
        if content_length is not None:
            try:
                declared_size = int(content_length)
            except ValueError:
                declared_size = 0
            if declared_size > self.max_body_size:
                await self._send_too_large(send)
                return

        received_size = 0
        body_too_large = False

        async def limited_receive() -> Message:
            nonlocal received_size, body_too_large
            message = await receive()
            if message["type"] == "http.request":
                received_size += len(message.get("body", b""))
                if received_size > self.max_body_size:
                    body_too_large = True
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if not body_too_large:
                await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not body_too_large:
                raise
        if body_too_large:
            await self._send_too_large(send)

    @staticmethod
    async def _send_too_large(send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(_TOO_LARGE_BODY)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _TOO_LARGE_BODY})
