"""The login hash is pinned: a changed hash sends every app back through the device-code login.

Digests from fakts' own Manifest before it was built on the spec; the second moved
when requirement descriptions left the hash.
"""

from typing import Any, TypedDict

import pytest
from arkitekt_spec import AppManifest, Requirement

from fakts.models import Manifest
from fakts.models import Requirement as FaktsRequirement


class HashVector(TypedDict):
    manifest: dict[str, Any]
    """Manifest(**manifest): keyword arguments, as JSON would give them."""
    hash: str


VECTORS: list[HashVector] = [
    {
        "manifest": {
            "identifier": "starmist",
            "version": "0.1.0",
            "scopes": ["openid"],
        },
        "hash": "c3253e77a90f97c4675523590ba0febcc2c9375174b7ddbb9ef7e21412512cfa",
    },
    {
        "manifest": {
            "identifier": "com.x",
            "version": "1.2.3",
            "scopes": ["read", "openid"],
            "logo": "http://l",
            "description": "What it is",
            "requirements": [
                {
                    "key": "rekuest",
                    "service": "live.arkitekt.rekuest",
                    "optional": False,
                    "description": "r",
                },
                {"key": "mikro", "service": "live.arkitekt.mikro", "optional": True},
            ],
            "device_id": "dev-1",
            "public_sources": [{"kind": "github", "url": "https://github.com/x/y"}],
        },
        "hash": "2fc4354e33b74ea915a75dad8b53724909a5add1dfc28c578406fd0a1895f456",
    },
    {
        "manifest": {
            "identifier": "app",
            "version": "0.0.1",
            "scopes": [],
            "requirements": None,
            "public_sources": None,
        },
        "hash": "cd432252e48177d2b07f85ee36f3296595f8ac55eb269f92a91567d951b3f802",
    },
]


@pytest.mark.parametrize("vector", VECTORS)
def test_the_hash_is_what_it_was_before_the_spec(vector: HashVector) -> None:
    assert Manifest(**vector["manifest"]).hash() == vector["hash"]


def test_the_spec_identity_fields_do_not_move_the_hash() -> None:
    base = VECTORS[0]["manifest"]
    assert (
        Manifest(**base, author="someone", entrypoint="main:api").hash()
        == VECTORS[0]["hash"]
    )


def test_a_requirement_description_does_not_move_the_hash() -> None:
    manifest = VECTORS[1]["manifest"]
    reworded = {
        **manifest,
        "requirements": [
            {**r, "description": "reworded"} for r in manifest["requirements"]
        ],
    }
    assert Manifest(**reworded).hash() == VECTORS[1]["hash"]


def test_the_login_manifest_is_the_spec_manifest() -> None:
    assert issubclass(Manifest, AppManifest)
    assert FaktsRequirement is Requirement


def test_a_misspelled_field_is_still_refused() -> None:
    with pytest.raises(ValueError):
        Manifest(identifier="a", version="1", scopes=[], authr="x")


def test_a_field_the_spec_adds_to_requirements_later_does_not_move_the_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirements used to be hashed whole, so a new spec field would have
    changed every app's hash -- one forced login for everyone."""
    manifest = Manifest(**VECTORS[1]["manifest"])
    real_dump = Manifest.model_dump

    def dump_with_a_new_field(
        self: Manifest, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        dumped = real_dump(self, *args, **kwargs)
        for entry in dumped.get("requirements") or []:
            entry["added_in_a_later_spec"] = "anything"
        for entry in dumped.get("public_sources") or []:
            entry["added_in_a_later_spec"] = "anything"
        return dumped

    monkeypatch.setattr(Manifest, "model_dump", dump_with_a_new_field)
    assert manifest.hash() == VECTORS[1]["hash"]
