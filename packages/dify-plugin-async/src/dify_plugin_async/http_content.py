import httpx2


def decode_requests_content(response: httpx2.Response, raw: bytes) -> str | bytes:
    """Apply the charset defaults of the SDK's Requests-based endpoints."""
    encoding = response.charset_encoding
    if not encoding:
        media_type = response.headers.get("content-type", "").partition(";")[0].lower()
        if media_type.startswith("text/"):
            encoding = "iso-8859-1"
        elif "application/json" in media_type:
            encoding = "utf-8"
    if encoding:
        try:
            return raw.decode(encoding, errors="replace")
        except LookupError:
            pass
    # json.loads recognizes UTF-8/16/32 in an unlabelled JSON document.
    return raw
