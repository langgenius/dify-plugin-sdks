"""Check HTTPX2's response cleanup on a live HTTPS connection."""

import asyncio
from collections.abc import AsyncIterator

import httpx2
import pytest

from . import tls_release

https_lab = tls_release.lab


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["cancel", "error"])
async def test_response_context_retries_interrupted_close(
    https_lab: tls_release.Lab, failure: str
) -> None:
    attempts = 0
    started = asyncio.Event()
    async with tls_release.client(https_lab, via_proxy=False) as client:
        async with client.stream("GET", https_lab.origin + "/stream") as response:
            original = response.stream
            assert isinstance(original, httpx2.AsyncByteStream)

            class InterruptedStream(httpx2.AsyncByteStream):
                def __aiter__(self) -> AsyncIterator[bytes]:
                    return original.__aiter__()

                async def aclose(self) -> None:
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        started.set()
                        if failure == "error":
                            msg = "transient close failure"
                            raise OSError(msg)
                        await asyncio.Event().wait()
                    await original.aclose()

            # Interrupt just the first close while the peer still has a body to send.
            response.stream = InterruptedStream()
            first_close = asyncio.create_task(response.aclose())
            await started.wait()
            if failure == "cancel":
                first_close.cancel()
            with pytest.raises(
                asyncio.CancelledError if failure == "cancel" else OSError
            ):
                await first_close
            closed_after_failure = response.is_closed

        # The context calls aclose again before the next request uses the same pool.
        peer_closed = await tls_release.observed_close(https_lab)
        next_response = await tls_release.following(client, https_lab)
        assert (closed_after_failure, attempts, peer_closed, next_response) == (
            False,
            2,
            True,
            tls_release.OK,
        )
