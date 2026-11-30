"""The login hash is pinned: a changed hash sends every app back through the device-code login.

Digests from fakts 6.9.0, when prose (app and requirement descriptions, logo)
left the hash.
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
        "hash": "818113612d9822711ff0ddea63ca3ea14bc9ab202caa3313698dbec09f7fc8c8",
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
        "hash": "c1496c657f1e2985c4e47a4e05299e90d5e5d56194729fbbf06c22809c90a245",
    },
    {
        "manifest": {
            "identifier": "app",
            "version": "0.0.1",
            "scopes": [],
            "requirements": None,
            "public_sources": None,
        },
        "hash": "89cc149d1d943a521769be867e878fb4510f1f4d839c56df382236298c3c7223",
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


def test_prose_does_not_move_the_hash() -> None:
    manifest = VECTORS[1]["manifest"]
    reworded = {
        **manifest,
        "description": "reworded",
        "logo": "http://other",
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
