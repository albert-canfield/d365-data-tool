"""With several environments, pages without ?profile= use the last one chosen, never
Production by default."""

from __future__ import annotations

from d365tool.config import Profile, save_profiles
from d365tool.ui import shell
from d365tool.ui.app import UI


def two_envs():
    save_profiles(
        {
            "contoso-prod": Profile(url="https://contoso.crm.dynamics.com"),
            "contoso-uat": Profile(url="https://contoso-uat.crm.dynamics.com"),
        }
    )
    shell.set_env_type("contoso-prod", "Production")


def test_production_is_not_the_default(home):
    two_envs()
    name, _ = UI().resolve(None)
    assert name == "contoso-uat"


def test_the_last_environment_chosen_is_remembered(home):
    two_envs()
    shell.remember_env("contoso-prod")
    assert UI().resolve(None)[0] == "contoso-prod"
    assert UI().resolve("contoso-uat")[0] == "contoso-uat"


def test_only_production_is_still_usable(home):
    save_profiles({"contoso-prod": Profile(url="https://contoso.crm.dynamics.com")})
    shell.set_env_type("contoso-prod", "Production")
    assert UI().resolve(None)[0] == "contoso-prod"


def test_pages_remember_the_switcher_choice(home, client):
    two_envs()
    assert client.get("/jobs?profile=contoso-prod").status_code == 200
    assert (
        shell.pick_default_env(
            {
                "contoso-prod": Profile(url="https://contoso.crm.dynamics.com"),
                "contoso-uat": Profile(url="https://contoso-uat.crm.dynamics.com"),
            }
        )
        == "contoso-prod"
    )
    page = client.get("/jobs").text
    assert "Several profiles exist" not in page
