"""HTTP compression and revalidation for public assets only."""

from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.staticfiles import StaticFiles


def _accepts_gzip(headers):
    """Starlette's substring check alone would accept gzip;q=0."""
    qualities = {}
    for value in headers.getlist("accept-encoding"):
        for entry in value.lower().split(","):
            coding, _, params = entry.strip().partition(";")
            weight = params.partition("=")[2] if params else "1"
            try:
                qualities[coding.strip()] = float(weight)
            except ValueError:
                qualities[coding.strip()] = 0
    quality = qualities.get("gzip", qualities.get("*", 0))
    return 0 < quality <= 1 and quality >= qualities.get("identity", 0)


class StaticAssets:
    def __init__(self, directory):
        self.files = StaticFiles(directory=directory)
        self.compressed = GZipMiddleware(self.files, minimum_size=1024, compresslevel=4)

    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        handler = self.files
        # Byte ranges refer to the original file, not compressed stream offsets.
        if scope["method"] == "GET" and "range" not in headers and _accepts_gzip(headers):
            scope = dict(scope)
            MutableHeaders(scope=scope)["accept-encoding"] = "gzip"
            handler = self.compressed

        async def send_asset(message):
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                response["cache-control"] = "no-cache"
                response["vary"] = "Accept-Encoding"
                # The same weak validator describes equivalent content across
                # encodings. StaticFiles handles If-None-Match before this step.
                if "etag" in response:
                    response["etag"] = "W/" + response["etag"].removeprefix("W/")
            await send(message)

        await handler(scope, receive, send_asset)
