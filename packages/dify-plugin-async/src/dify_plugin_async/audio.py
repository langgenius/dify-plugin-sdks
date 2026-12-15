from binascii import unhexlify
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from functools import partial
from io import BytesIO
from tempfile import NamedTemporaryFile
from typing import IO

from .workers import close_in_worker, run_blocking

_EBML_HEADER = b"\x1a\x45\xdf\xa3"
_EBML_DOC_TYPE = 0x4282
_MAX_ELEMENT_ID_BYTES = 4
_AUDIO_HEADER_BYTES = 8192
_HEX_CHUNK_CHARS = 2 * 1024 * 1024
_AUDIO_SIGNATURES = {b"fLaC": ".flac", b"OggS": ".ogg"}
_MP4_BRANDS = {
    b"M4A ": ".m4a",
    b"isom": ".mp4",
    b"iso2": ".mp4",
    b"mp41": ".mp4",
    b"mp42": ".mp4",
}


def _ebml_integer(source: BytesIO, *, identifier: bool = False) -> int:
    first = source.read(1)
    if not first or not first[0]:
        raise ValueError
    width = 9 - first[0].bit_length()
    remaining = source.read(width - 1)
    if len(remaining) != width - 1 or (identifier and width > _MAX_ELEMENT_ID_BYTES):
        raise ValueError
    raw = int.from_bytes(first + remaining)
    if identifier:
        return raw
    data_bits = (1 << (7 * width)) - 1
    size = raw & data_bits
    if size == data_bits:  # Unknown-sized elements do not identify a container.
        raise ValueError
    return size


def _ebml_doctype(header: bytes) -> bytes:
    source = BytesIO(header[len(_EBML_HEADER) :])
    # Restrict the search to direct children of the declared EBML header.
    children = BytesIO(source.read(_ebml_integer(source)))
    while True:
        element = _ebml_integer(children, identifier=True)
        size = _ebml_integer(children)
        value = children.read(size)
        if len(value) != size:
            raise ValueError
        if element == _EBML_DOC_TYPE:
            return value.partition(b"\0")[0]


def _audio_suffix(header: bytes) -> str:
    if header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return ".wav"
    if suffix := _AUDIO_SIGNATURES.get(header[:4]):
        return suffix
    if header[4:8] == b"ftyp":
        return _MP4_BRANDS.get(header[8:12], ".mp3")
    if header.startswith(_EBML_HEADER):
        try:
            if _ebml_doctype(header) == b"webm":
                return ".webm"
        except ValueError:
            return ".mp3"
    return ".mp3"


@asynccontextmanager
async def open_audio_file[T: IO[bytes]](
    opener: Callable[[], T],
) -> AsyncGenerator[T, None]:
    owned: T | None = None

    def acquire() -> T:
        nonlocal owned
        # Cancellation can discard the worker result after the file was opened.
        owned = opener()
        return owned

    try:
        yield await run_blocking(acquire, wait_on_cancel=True)
    finally:
        if owned is not None:
            await close_in_worker(owned.close)


def _write_hex(file: IO[bytes], encoded: str) -> None:
    file.write(unhexlify(encoded))


@asynccontextmanager
async def speech_file(encoded: str) -> AsyncGenerator[IO[bytes], None]:
    """Materialize the daemon's hex audio as a seekable file for a speech hook."""
    if len(encoded) % 2 or not encoded.isascii():
        unhexlify(encoded)  # Keep the decoder's error type for malformed input.
    suffix = _audio_suffix(unhexlify(encoded[: _AUDIO_HEADER_BYTES * 2]))
    async with open_audio_file(partial(NamedTemporaryFile, suffix=suffix)) as temp:
        file = temp.file
        for start in range(0, len(encoded), _HEX_CHUNK_CHARS):
            await run_blocking(
                partial(_write_hex, file, encoded[start : start + _HEX_CHUNK_CHARS]),
                wait_on_cancel=True,
            )
        del encoded
        await run_blocking(partial(file.seek, 0), wait_on_cancel=True)
        yield file
