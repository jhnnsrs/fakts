"""Settings change neither the wire nor the login hash of an app that declares none."""

from arkitekt_spec import Setting

from fakts.models import Manifest


def test_settings_leave_apps_without_them_unchanged() -> None:
    plain = Manifest(identifier="a", version="1")
    assert "settings" not in plain.wire()
    assert "settings" not in plain.login_fields()

    asks = Manifest(
        identifier="a", version="1", settings=[Setting(key="k", secret=True)]
    )
    assert asks.wire()["settings"][0]["key"] == "k"
    assert asks.hash() != plain.hash()
