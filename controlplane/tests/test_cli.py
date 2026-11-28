# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""CLI (Typer) tests: drive the API via a TestClient-backed httpx client (fake docker)."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from lmnsquid import cli

runner = CliRunner()


@pytest.fixture
def patch_client(monkeypatch: pytest.MonkeyPatch, app: Any, token: str) -> None:
    """Make cli._get_client() return a fresh authenticated TestClient for `app`."""

    def factory() -> TestClient:
        tc = TestClient(app)
        tc.headers.update({"Authorization": f"Bearer {token}"})
        return tc

    monkeypatch.setattr(cli, "_get_client", factory)


def test_cli_full_lifecycle(patch_client: None, instance_data: dict[str, Any]) -> None:
    r = runner.invoke(
        cli.app,
        [
            "create",
            "--school",
            instance_data["school"],
            "--role",
            instance_data["role"],
            "--ad-group",
            instance_data["ad_group"],
            "--realm",
            instance_data["realm"],
            "--visible-hostname",
            instance_data["visible_hostname"],
            "--image",
            instance_data["image"],
            "--keytab-secret",
            instance_data["keytab_secret"],
        ],
    )
    assert r.exit_code == 0, r.output

    assert "default-school-teachers" in runner.invoke(cli.app, ["list"]).output
    assert runner.invoke(cli.app, ["status", "default-school-teachers"]).exit_code == 0
    assert runner.invoke(cli.app, ["stop", "default-school-teachers"]).exit_code == 0
    assert runner.invoke(cli.app, ["start", "default-school-teachers"]).exit_code == 0

    r = runner.invoke(
        cli.app,
        ["update", "default-school-teachers", "ghcr.io/example/lmnsquid:v2"],
    )
    assert r.exit_code == 0 and '"updated": true' in r.output

    assert runner.invoke(cli.app, ["rm", "default-school-teachers"]).exit_code == 0


def test_cli_show_missing_is_error(patch_client: None) -> None:
    r = runner.invoke(cli.app, ["show", "does-not-exist"])
    assert r.exit_code == 1


def test_cli_health_no_auth(monkeypatch: pytest.MonkeyPatch, app: Any) -> None:
    monkeypatch.setattr(cli, "_get_client", lambda: TestClient(app))
    r = runner.invoke(cli.app, ["health"])
    assert r.exit_code == 0
    assert "ok" in r.output


def test_cli_create_defaults_image_and_multi_subnet(
    patch_client: None, instance_data: dict[str, Any]
) -> None:
    from lmnsquid.models import DEFAULT_IMAGE

    r = runner.invoke(
        cli.app,
        [
            "create",
            "--school",
            "s2",
            "--role",
            "students",
            "--ad-group",
            "students",
            "--realm",
            instance_data["realm"],
            "--visible-hostname",
            "proxy2.example.lan",
            "--keytab-secret",
            instance_data["keytab_secret"],
            "--internet-group",
            "internet",
            "--internet-group",
            "msg-internet",
            "--school-subnets",
            "10.1.0.0/16",
            "--school-subnets",
            "10.2.0.0/16",
        ],
    )
    assert r.exit_code == 0, r.output

    show = runner.invoke(cli.app, ["show", "s2-students"]).output
    assert DEFAULT_IMAGE in show  # image defaulted (no --image given)
    assert "10.1.0.0/16 10.2.0.0/16" in show  # subnets joined space-separated
    assert '"internet_group": "internet:msg-internet"' in show  # all schools' internet groups (OR)

    # update without an explicit image -> maintained default, still succeeds
    assert runner.invoke(cli.app, ["update", "s2-students"]).exit_code == 0
    assert runner.invoke(cli.app, ["rm", "s2-students"]).exit_code == 0


def test_cli_update_all(patch_client: None, instance_data: dict[str, Any]) -> None:
    from lmnsquid.models import DEFAULT_IMAGE

    # instance created on a NON-default image
    runner.invoke(
        cli.app,
        [
            "create",
            "--school",
            instance_data["school"],
            "--role",
            instance_data["role"],
            "--ad-group",
            instance_data["ad_group"],
            "--realm",
            instance_data["realm"],
            "--visible-hostname",
            instance_data["visible_hostname"],
            "--keytab-secret",
            instance_data["keytab_secret"],
            "--image",
            "ghcr.io/example/lmnsquid:v1",
        ],
    )
    r = runner.invoke(cli.app, ["update-all"])
    assert r.exit_code == 0, r.output
    assert DEFAULT_IMAGE in runner.invoke(cli.app, ["show", "default-school-teachers"]).output


def test_cli_update_all_names_kept_instances(
    patch_client: None, instance_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """update-all that leaves an instance on its image says so and exits 1 (the package's
    postinst then shows the line in the apt output; cold recheck N1)."""
    from lmnsquid.updater import Updater

    def kept(self: Updater, target: str) -> list[dict[str, Any]]:
        return [
            {"name": "s-students", "updated": False, "kept": True, "image": "x:new",
             "target": target, "reason": "the target image has no activity log"}
        ]  # fmt: skip

    monkeypatch.setattr(Updater, "update_all", kept)
    r = runner.invoke(cli.app, ["update-all"])
    assert r.exit_code == 1
    assert "s-students kept on its image x:new: the target image has no activity log" in r.output


def test_cli_edit_and_version(patch_client: None, instance_data: dict[str, Any]) -> None:
    runner.invoke(
        cli.app,
        [
            "create",
            "--school",
            instance_data["school"],
            "--role",
            instance_data["role"],
            "--ad-group",
            instance_data["ad_group"],
            "--realm",
            instance_data["realm"],
            "--visible-hostname",
            instance_data["visible_hostname"],
            "--keytab-secret",
            instance_data["keytab_secret"],
        ],
    )
    # switch to a global role group + add both schools' internet groups, without rm/create
    r = runner.invoke(
        cli.app,
        [
            "edit",
            "default-school-teachers",
            "--ad-group",
            "role-teacher",
            "--internet-group",
            "internet",
            "--internet-group",
            "msg-internet",
        ],
    )
    assert r.exit_code == 0, r.output
    show = runner.invoke(cli.app, ["show", "default-school-teachers"]).output
    assert '"ad_group": "role-teacher"' in show
    assert '"internet_group": "internet:msg-internet"' in show

    # edit with no options is an error
    assert runner.invoke(cli.app, ["edit", "default-school-teachers"]).exit_code == 1

    v = runner.invoke(cli.app, ["version"])
    assert v.exit_code == 0 and "version" in v.output


def test_cli_filter_catalog_and_allowlist(
    patch_client: None,
    client: Any,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Any,
) -> None:
    import json as _json
    from pathlib import Path

    client.post("/v1/instances", json=instance_data, headers=auth_headers)
    name = "default-school-teachers"
    r = runner.invoke(cli.app, ["filter", name, "profile", "students"])
    assert r.exit_code == 0, r.output
    data = _json.loads((Path(settings.blocklists_dir) / name / "filter.json").read_text())
    assert "porn" in data["categories"] and data["safesearch"]["youtube"] == "strict"
    r = runner.invoke(
        cli.app,
        ["filter", name, "set", "--add", "games", "--remove", "dating", "--youtube", "moderate"],
    )
    assert r.exit_code == 0, r.output
    data = _json.loads((Path(settings.blocklists_dir) / name / "filter.json").read_text())
    assert "games" in data["categories"] and "dating" not in data["categories"]
    assert data["safesearch"]["youtube"] == "moderate" and data["safesearch"]["google"] is True
    r = runner.invoke(
        cli.app,
        [
            "filter",
            name,
            "schedule",
            "games",
            "--days",
            "mo,tu",
            "--from",
            "08:00",
            "--to",
            "13:00",
        ],
    )
    assert r.exit_code == 0, r.output
    data = _json.loads((Path(settings.blocklists_dir) / name / "filter.json").read_text())
    assert data["schedules"]["games"][0]["start"] == "08:00"
    assert runner.invoke(cli.app, ["filter", name, "unschedule", "games"]).exit_code == 0
    r = runner.invoke(cli.app, ["filter", name, "set", "--variant", "ads=pro", "--add", "ads"])
    assert r.exit_code == 0, r.output
    data = _json.loads((Path(settings.blocklists_dir) / name / "filter.json").read_text())
    assert data["variants"] == {"ads": "pro"}
    assert runner.invoke(cli.app, ["filter", name, "set", "--variant", "ads"]).exit_code == 2
    # profile preview: what changes, nothing written
    before = (Path(settings.blocklists_dir) / name / "filter.json").read_text()
    r = runner.invoke(cli.app, ["filter", name, "profile", "teachers", "--dry-run"])
    assert r.exit_code == 0, r.output
    diff = _json.loads(r.output)
    assert "porn" in diff["categories_off"] and "scam" not in diff["categories_off"]
    assert diff["safesearch"]["youtube"] == ["moderate", "off"]
    assert (Path(settings.blocklists_dir) / name / "filter.json").read_text() == before
    # own categories and sources
    own = ["catalog", "own"]
    assert (
        runner.invoke(cli.app, [*own, "add-category", "own_x", "--label", "Eigene"]).exit_code == 0
    )
    r = runner.invoke(
        cli.app, [*own, "domains", "own_x", "--add", "a.example", "--add", "b.example"]
    )
    assert r.exit_code == 0 and "a.example" in r.output
    r = runner.invoke(cli.app, [*own, "domains", "own_x", "--remove", "a.example"])
    assert '"a.example"' not in r.output
    r = runner.invoke(
        cli.app,
        [
            *own,
            "add-source",
            "own-l",
            "--url",
            "https://l.example/x",
            "--category",
            "own_x",
            "--license",
            "CC0",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "own-l" in runner.invoke(cli.app, [*own, "show"]).output
    assert runner.invoke(cli.app, [*own, "remove-source", "own-l"]).exit_code == 0
    assert runner.invoke(cli.app, [*own, "remove-category", "own_x"]).exit_code == 0
    r = runner.invoke(cli.app, ["catalog", "categories"])
    assert r.exit_code == 0 and "Werbung und Tracking" in r.output and "* light" in r.output
    assert runner.invoke(cli.app, ["filter", name, "profile", "nope"]).exit_code == 1
    assert runner.invoke(cli.app, ["filter", name, "set", "--add", "nope"]).exit_code == 1
    assert runner.invoke(cli.app, ["filter", name, "set", "--none"]).exit_code == 0
    r = runner.invoke(cli.app, ["filter", name, "lookup", "example.org"])
    assert r.exit_code == 0 and '"rule": "none"' in r.output
    assert runner.invoke(cli.app, ["filter", name, "show"]).exit_code == 0
    assert runner.invoke(cli.app, ["filter", name, "stats"]).exit_code == 0
    assert runner.invoke(cli.app, ["allowlist", name, "add", "wiki.example"]).exit_code == 0
    assert ".wiki.example" in runner.invoke(cli.app, ["allowlist", name, "list"]).output
    assert runner.invoke(cli.app, ["allowlist", name, "reload"]).exit_code == 0
    assert runner.invoke(cli.app, ["allowlist", name, "remove", "wiki.example"]).exit_code == 0
    r = runner.invoke(cli.app, ["catalog", "status"])
    assert r.exit_code == 0 and '"available": false' in r.output
    assert runner.invoke(cli.app, ["catalog", "lookup", "a.example"]).exit_code == 0


def test_errors_are_readable_lines() -> None:
    pydantic = (
        '{"detail": [{"type": "value_error", "loc": ["body", "schedules", "social", 0], '
        '"msg": "Value error, start must be before end", "input": {}}]}'
    )
    assert cli.error_lines(422, pydantic) == [
        "error 422: schedules.social.0: start must be before end"
    ]
    assert cli.error_lines(422, '{"detail": "unknown categories: nope"}') == [
        "error 422: unknown categories: nope"
    ]
    assert cli.error_lines(502, "Bad Gateway") == ["error 502: Bad Gateway"]


def test_cli_shows_422_without_raw_json(
    patch_client: None, client: Any, auth_headers: dict[str, str], instance_data: dict[str, Any]
) -> None:
    client.post("/v1/instances", json=instance_data, headers=auth_headers)
    r = runner.invoke(cli.app, ["filter", "default-school-teachers", "set", "--add", "nope"])
    assert r.exit_code == 1 and "error 422: unknown categories: nope" in r.output
    assert '{"detail"' not in r.output


def test_cli_prints_the_warnings(
    patch_client: None, client: Any, auth_headers: dict[str, str], instance_data: dict[str, Any]
) -> None:
    client.post("/v1/instances", json=instance_data, headers=auth_headers)
    r = runner.invoke(
        cli.app,
        ["filter", "default-school-teachers", "set", "--add", "ads", "--variant", "ads=pro"],
    )
    assert r.exit_code == 0, r.output
    assert "warning: Werbung und Tracking (Pro):" in r.output


def test_cli_activity(
    patch_client: None,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    instance_data: dict[str, Any],
) -> None:
    """Enable with the confirmation, query (audited as the CLI user), disable with deletion."""
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    name = f"{instance_data['school']}-{instance_data['role']}"
    with cli._get_client() as c:
        assert c.post("/v1/instances", json=instance_data).status_code == 201
    r = runner.invoke(cli.app, ["activity", "enable", name])
    assert r.exit_code != 0, "the confirmation is required"
    r = runner.invoke(
        cli.app, ["activity", "enable", name, "--ack-by", "admin", "--retention-days", "3"]
    )
    assert r.exit_code == 0, r.output
    assert '"retention_days": 3' in r.output
    r = runner.invoke(cli.app, ["activity", "users", "--range", "7d", "--scope", "check"])
    assert r.exit_code == 0 and '"total": 0' in r.output, r.output
    r = runner.invoke(cli.app, ["activity", "timeline", "s1", "--minute", "--range", "hour"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["activity", "day", "s1"])
    assert r.exit_code == 0 and '"totals"' in r.output, r.output
    r = runner.invoke(cli.app, ["activity", "blocked", "--range", "7d"])
    assert r.exit_code == 0 and '"domains"' in r.output, r.output
    r = runner.invoke(
        cli.app, ["activity", "timeline", "s1", "--minute", "--range", "hour", "--domain", "a.b"]
    )
    assert r.exit_code == 0, r.output
    r = runner.invoke(cli.app, ["activity", "export", "--range", "hour"])
    assert r.exit_code == 0 and r.output.startswith("time,user,domain"), r.output
    r = runner.invoke(cli.app, ["activity", "users", "--range", "year"])
    assert r.exit_code != 0
    r = runner.invoke(cli.app, ["activity", "audit"])
    assert r.exit_code == 0 and '"scope": "check"' in r.output and '"actor": "cli:' in r.output
    r = runner.invoke(cli.app, ["activity", "retention", name, "10"])
    assert r.exit_code == 0 and '"retention_days": 10' in r.output
    r = runner.invoke(cli.app, ["activity", "disable", name, "--delete-data"])
    assert r.exit_code == 0 and '"enabled": false' in r.output


def test_activity_range_today_starts_at_local_midnight() -> None:
    import datetime
    from zoneinfo import ZoneInfo

    start, end = cli.activity_range("today", None, None, "Europe/Berlin")
    local = datetime.datetime.fromtimestamp(start, ZoneInfo("Europe/Berlin"))
    assert (local.hour, local.minute) == (0, 0) and end > start
    assert cli.activity_range("hour", 5, 10, "UTC") == (5, 10)
