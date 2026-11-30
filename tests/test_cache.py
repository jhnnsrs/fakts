import datetime
import glob
import os
from pathlib import Path

import pytest

from fakts import Fakts
from fakts.cache.file import CacheFile, FileCache
from fakts.cache.nocache import NoCache
from fakts.grants.hard import HardFaktsGrant
from fakts.models import (
    ActiveFakts,
    Alias,
    AuthFakt,
    Instance,
    Manifest,
    Requirement,
    SelfFakt,
)

from .helpers import make_fakts_value

TESTS_FOLDER = str(os.path.dirname(os.path.abspath(__file__)))


def test_cache() -> None:
    grant = HardFaktsGrant(
        fakts=ActiveFakts(
            self=SelfFakt(
                deployment_name="test_deployment",
                alias=Alias(id="test", host="localhost", port=8000, path="/test"),
            ),
            auth=AuthFakt(
                client_id="test_client_id",
                refresh_token="test_refresh_token",
                token_endpoint="http://localhost:8000/token",
                report_endpoint="http://localhost:8000/report",
            ),
            instances={
                "test": Instance(
                    service="test_service",
                    identifier="test_instance",
                    aliases=[
                        Alias(
                            id="test",
                            host="localhost",
                            port=8000,
                            path="/test",
                        )
                    ],
                )
            },
        )
    )

    fakts = Fakts(
        grant=grant,
        cache=FileCache(),
        manifest=Manifest(
            version="0.1.0",
            identifier="test_manifest",
            scopes=["openid", "profile", "email"],
            logo="http://localhost:8000/logo.png",
            requirements=[Requirement(key="test", service="test_service")],
        ),
    )

    with fakts:
        alias = fakts.get_alias("test", omit_challenge=True, omit_report=True)
        assert alias is not None


# --------------------------------------------------------------------------- #
# FileCache edge cases (isolated via tmp_path)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_filecache_roundtrip(tmp_path: Path) -> None:
    cache_file = str(tmp_path / "cache.json")
    cache = FileCache(cache_file=cache_file)
    value = make_fakts_value()

    await cache.aset(value)
    loaded = await cache.aload()

    assert loaded is not None
    assert loaded == value


@pytest.mark.asyncio
async def test_filecache_missing_file_returns_none(tmp_path: Path) -> None:
    cache = FileCache(cache_file=str(tmp_path / "does-not-exist.json"))
    assert await cache.aload() is None


@pytest.mark.asyncio
async def test_filecache_hash_mismatch_invalidates(tmp_path: Path) -> None:
    cache_file = str(tmp_path / "cache.json")
    await FileCache(cache_file=cache_file, hash="v1").aset(make_fakts_value())

    # A different hash means the cached config is for a different app/config.
    assert await FileCache(cache_file=cache_file, hash="v2").aload() is None
    # Same hash still loads.
    assert await FileCache(cache_file=cache_file, hash="v1").aload() is not None


@pytest.mark.asyncio
async def test_a_hash_mismatch_says_what_changed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cache_file = str(tmp_path / "cache.json")
    saved = Manifest(identifier="app", version="1", requirements=[])
    current = Manifest(
        identifier="app",
        version="1",
        requirements=[Requirement(key="rekuest", service="live.arkitekt.rekuest")],
    )
    await FileCache(
        cache_file=cache_file, hash=saved.hash(), fields=saved.login_fields()
    ).aset(make_fakts_value())

    with caplog.at_level("WARNING", logger="fakts.cache.file"):
        await FileCache(
            cache_file=cache_file, hash=current.hash(), fields=current.login_fields()
        ).aload()

    assert "requirements (+rekuest)" in caplog.text


@pytest.mark.asyncio
async def test_filecache_expiry_returns_none(tmp_path: Path) -> None:
    cache_file = str(tmp_path / "cache.json")
    # Hand-write a cache file created well in the past.
    stale = CacheFile(
        fakts=make_fakts_value(),
        created=datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=3600),
        hash="",
    )
    Path(cache_file).write_text(stale.model_dump_json())  # noqa: ASYNC240 -- test setup writing its own tmp file; nothing else runs on the loop

    cache = FileCache(cache_file=cache_file, expires_in=60)
    assert await cache.aload() is None


@pytest.mark.asyncio
async def test_filecache_corrupt_file_returns_none(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache.json"
    cache_file.write_text("{ this is not valid json")

    cache = FileCache(cache_file=str(cache_file))
    # Corrupt cache must be treated as a miss, never raise.
    assert await cache.aload() is None


@pytest.mark.asyncio
async def test_filecache_invalid_schema_returns_none(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache.json"
    cache_file.write_text('{"unexpected": "shape"}')

    cache = FileCache(cache_file=str(cache_file))
    assert await cache.aload() is None


@pytest.mark.asyncio
async def test_filecache_areset_removes_file(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache.json"
    cache = FileCache(cache_file=str(cache_file))
    await cache.aset(make_fakts_value())
    assert cache_file.exists()

    await cache.areset()
    assert not cache_file.exists()
    # Resetting again on a missing file must not raise.
    await cache.areset()


@pytest.mark.asyncio
async def test_filecache_aset_is_atomic_no_tmp_left(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache.json"
    cache = FileCache(cache_file=str(cache_file))
    await cache.aset(make_fakts_value())

    leftover = glob.glob(str(tmp_path / "*.tmp"))
    assert leftover == [], "Atomic write must not leave a temp file behind"


# --------------------------------------------------------------------------- #
# NoCache
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_nocache_never_persists() -> None:
    cache = NoCache()
    assert await cache.aload() is None
    # set / reset are no-ops and must not raise
    await cache.aset(make_fakts_value())
    await cache.areset()
    assert await cache.aload() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["[]", '"a string"', "42", "null", "{", "\xff\xfe"])
async def test_filecache_non_object_json_is_a_miss_not_a_crash(
    tmp_path: Path, content: str
) -> None:
    """A corrupt cache must never break startup, whatever JSON (or not) it holds."""
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(content, encoding="latin-1")
    cache = FileCache(cache_file=str(cache_file), hash="h")

    assert await cache.aload() is None


@pytest.mark.asyncio
async def test_filecache_expiry_reads_a_naive_timestamp_as_local_time(
    tmp_path: Path,
) -> None:
    """Caches written before UTC stamping carry naive local times."""
    import datetime
    import json

    cache_file = tmp_path / "cache.json"
    cache = FileCache(cache_file=str(cache_file), hash="h", expires_in=3600)
    await cache.aset(make_fakts_value())

    data = json.loads(cache_file.read_text())
    data["created"] = datetime.datetime.now().isoformat()  # noqa: DTZ005 -- naive local time on purpose: the format old caches carry
    cache_file.write_text(json.dumps(data))
    assert await cache.aload() is not None

    # Naive local time on purpose, as above.
    two_hours_ago = datetime.datetime.now() - datetime.timedelta(hours=2)  # noqa: DTZ005
    data["created"] = two_hours_ago.isoformat()
    cache_file.write_text(json.dumps(data))
    assert await cache.aload() is None
