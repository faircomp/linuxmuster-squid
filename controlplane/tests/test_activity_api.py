# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Activity log API (ADR-023): switching on needs the confirmed notice, the container gets the
spool only while on, every query is audited before it reads, scope by user list, limits,
deletion with the instance, an upgrade changes nothing."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import yaml
from starlette.testclient import TestClient

from lmnsquid import activity
from lmnsquid.config import Settings
from lmnsquid.models import Instance
from lmnsquid.store import Store

NAME = "default-school-teachers"


def _create(client: TestClient, auth: dict[str, str], data: dict[str, Any]) -> None:
    r = client.post("/v1/instances", json=data, headers=auth)
    assert r.status_code == 201, r.text


def _enable(client: TestClient, auth: dict[str, str], **extra: Any) -> Any:
    body = {"enabled": True, "ack_by": "globaladmin", "actor": "globaladmin", **extra}
    return client.put(f"/v1/instances/{NAME}/activity", json=body, headers=auth)


def _seed(settings: Settings, now: int) -> None:
    spool = activity.ensure_spool(settings.activity_spool_dir, NAME)
    (spool / f"act-{now:010d}-aaaa0000-000001.log").write_text(
        f"{now} s1@EX.LAN a.example 200 TCP_TUNNEL 10 -\n"
        f"{now} s2@EX.LAN b.example 403 TCP_DENIED 10 porn\n"
        f"{now} t1@EX.LAN c.example 200 TCP_TUNNEL 10 -\n"
    )
    inst = Store(settings.instances_dir).get(NAME)
    assert inst is not None
    from zoneinfo import ZoneInfo

    activity.collect_instance(
        inst, settings.activity_dir, settings.activity_spool_dir, ZoneInfo("Europe/Berlin")
    )


def _audit_lines(settings: Settings) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted((Path(settings.activity_dir) / "_audit").glob("*.jsonl")):
        out += [json.loads(x) for x in path.read_text().splitlines()]
    return out


def _q(now: int, **extra: Any) -> dict[str, Any]:
    return {
        "since": now - 3600,
        "until": now + 60,
        "audit": {"actor": "lehrer1", "role": "teacher", "scope": "class 5a"},
        **extra,
    }


def test_off_by_default_and_no_change_to_the_container(
    client: TestClient, auth_headers: dict[str, str], instance_data: dict[str, Any], docker: Any
) -> None:
    _create(client, auth_headers, instance_data)
    r = client.get(f"/v1/instances/{NAME}/activity", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["enabled"] is False and r.json()["retention_days"] == 7
    assert "ACTIVITY_LOG_ENABLED" not in docker.containers[NAME]["env"]


def test_upgrade_reads_old_definitions_unchanged(settings: Settings, instance_data: dict) -> None:
    Path(settings.instances_dir).mkdir(parents=True)
    (Path(settings.instances_dir) / f"{NAME}.yaml").write_text(yaml.safe_dump(instance_data))
    inst = Store(settings.instances_dir).get(NAME)
    assert inst is not None and inst.activity_log_enabled is False


def test_switching_on_needs_the_confirmed_notice(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    docker: Any,
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    r = client.put(f"/v1/instances/{NAME}/activity", json={"enabled": True}, headers=auth_headers)
    assert r.status_code == 422
    assert "privacy notice" in r.text
    # a definition sent with the flag but without the notice is refused as well
    bad = {**instance_data, "role": "students", "activity_log_enabled": True}
    assert client.post("/v1/instances", json=bad, headers=auth_headers).status_code == 422
    r = _enable(client, auth_headers, retention_days=14)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] and body["ack_by"] == "globaladmin" and body["ack_at"]
    assert body["retention_days"] == 14
    assert docker.containers[NAME]["env"]["ACTIVITY_LOG_ENABLED"] == "1"
    assert [e["action"] for e in _audit_lines(settings)] == ["settings"]


def test_retention_change_does_not_replace_the_container(
    client: TestClient, auth_headers: dict[str, str], instance_data: dict[str, Any], docker: Any
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    calls = len(docker.ensure_calls)
    r = client.put(
        f"/v1/instances/{NAME}/activity",
        json={"enabled": True, "retention_days": 30},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["retention_days"] == 30
    assert len(docker.ensure_calls) == calls
    assert r.json()["ack_by"] == "globaladmin", "the first confirmation is kept"
    r = client.put(
        f"/v1/instances/{NAME}/activity",
        json={"enabled": True, "retention_days": 366},
        headers=auth_headers,
    )
    assert r.status_code == 422


def test_switching_off_can_delete_the_data(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    docker: Any,
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    now = int(time.time())
    _seed(settings, now)
    assert activity.usage(settings.activity_dir, settings.activity_spool_dir, NAME)["days"] == 1
    r = client.put(
        f"/v1/instances/{NAME}/activity",
        json={"enabled": False, "delete_data": True},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["deleted_days"] == 1
    assert "ACTIVITY_LOG_ENABLED" not in docker.containers[NAME]["env"]
    assert activity.usage(settings.activity_dir, settings.activity_spool_dir, NAME)["days"] == 0


def test_queries_are_scoped_and_audited(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    now = int(time.time())
    _seed(settings, now)
    r = client.post("/v1/activity/users", json=_q(now, users=["s1", "s2"]), headers=auth_headers)
    assert r.status_code == 200, r.text
    assert {u["user"] for u in r.json()["users"]} == {"s1", "s2"}
    r = client.post("/v1/activity/domains", json=_q(now, users=["s1", "s2"]), headers=auth_headers)
    assert "c.example" not in {d["domain"] for d in r.json()["domains"]}
    r = client.post(
        "/v1/activity/search", json=_q(now, users=["s1"], domain="example"), headers=auth_headers
    )
    assert [u["user"] for u in r.json()["users"]] == ["s1"]
    r = client.post(
        "/v1/activity/timeline", json=_q(now, users=["s1"], user="t1"), headers=auth_headers
    )
    assert r.status_code == 403
    r = client.post(
        "/v1/activity/timeline",
        json=_q(now, users=["s1"], user="s1", resolution="minute"),
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["rows"][0]["domain"] == "a.example"
    r = client.post("/v1/activity/export", json=_q(now, users=["s2"]), headers=auth_headers)
    assert r.status_code == 200 and "b.example" in r.text and "a.example" not in r.text
    lines = [e for e in _audit_lines(settings) if e["action"] != "settings"]
    assert [e["action"] for e in lines] == ["users", "domains", "search", "timeline", "export"]
    assert all(e["actor"] == "lehrer1" and e["scope"] == "class 5a" for e in lines)
    assert lines[0]["users"] == ["s1", "s2"] and lines[2]["domain"] == "example"
    assert lines[3]["user"] == "s1"
    audit = client.get("/v1/activity/audit", params={"actor": "lehrer1"}, headers=auth_headers)
    assert audit.status_code == 200 and audit.json()["total"] == 5
    assert audit.json()["entries"][0]["action"] == "export", "newest first"


def test_unwritable_audit_log_refuses_the_query(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    Path(settings.activity_dir).mkdir(parents=True, exist_ok=True)
    (Path(settings.activity_dir) / "_audit").write_text("not a directory")
    r = client.post("/v1/activity/users", json=_q(int(time.time())), headers=auth_headers)
    assert r.status_code == 503


def test_query_input_is_checked(
    client: TestClient, auth_headers: dict[str, str], instance_data: dict[str, Any]
) -> None:
    _create(client, auth_headers, instance_data)
    now = int(time.time())
    assert (
        client.post(
            "/v1/activity/users", json={"since": now - 60, "until": now}, headers=auth_headers
        ).status_code
        == 422
    )  # no audit
    assert (
        client.post(
            "/v1/activity/users", json=_q(now, users=["../x"]), headers=auth_headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/activity/users", json=_q(now, instances=["nope-x"]), headers=auth_headers
        ).status_code
        == 404
    )
    r = client.post(
        "/v1/activity/users", json={**_q(now), "since": now - 400 * 86400}, headers=auth_headers
    )
    assert r.status_code == 422 and "range too long" in r.text
    bad_actor = _q(now)
    bad_actor["audit"]["actor"] = "x\ny"
    assert (
        client.post("/v1/activity/users", json=bad_actor, headers=auth_headers).status_code == 422
    )


def test_without_token_nothing(client: TestClient) -> None:
    assert client.post("/v1/activity/users", json={}).status_code == 401
    assert (
        client.get("/v1/activity/audit", headers={"Authorization": "Bearer x"}).status_code == 403
    )


def test_deleting_the_instance_deletes_its_activity(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    _seed(settings, int(time.time()))
    r = client.delete(f"/v1/instances/{NAME}", params={"keep_logs": True}, headers=auth_headers)
    assert r.status_code == 204
    assert not (Path(settings.activity_dir) / NAME).exists()
    assert not (Path(settings.activity_spool_dir) / NAME).exists()


def test_patch_cannot_switch_it_on(
    client: TestClient, auth_headers: dict[str, str], instance_data: dict[str, Any], docker: Any
) -> None:
    _create(client, auth_headers, instance_data)
    r = client.patch(
        f"/v1/instances/{NAME}", json={"activity_log_enabled": True}, headers=auth_headers
    )
    assert r.status_code == 200
    assert "ACTIVITY_LOG_ENABLED" not in docker.containers[NAME]["env"]


def test_spec_gets_the_spool_only_while_on(tmp_path: Path) -> None:
    from test_docker_service import _inst, _service

    ds = _service(tmp_path)
    ds.activity_spool_dir = str(tmp_path / "spool")
    off = ds.spec_for(_inst())
    assert len(off["volumes"]) == 5 and "ACTIVITY_LOG_ENABLED" not in off["environment"]
    on = ds.spec_for(_inst(activity_log_enabled=True, activity_ack_by="a", activity_ack_at="b"))
    assert on["environment"]["ACTIVITY_LOG_ENABLED"] == "1"
    assert on["volumes"][str(tmp_path / "spool" / "s-teachers")] == {
        "bind": "/var/log/lmnsquid-activity",
        "mode": "rw",
    }
    # retention and the confirmation are not part of the container
    assert ds.fingerprint(on) == ds.fingerprint(
        ds.spec_for(
            _inst(
                activity_log_enabled=True,
                activity_ack_by="x",
                activity_ack_at="y",
                activity_retention_days=30,
            )
        )
    )
    assert ds.fingerprint(off) == ds.fingerprint(
        ds.spec_for(
            Instance(
                **{
                    **_inst().model_dump(exclude={"name", "container_name"}),
                    "activity_retention_days": 99,
                }
            )
        )
    )


def test_a_failed_switch_on_changes_nothing_and_says_why(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    docker: Any,
    store: Store,
) -> None:
    """Lab 2026-11-25 (A1): the definition said "on" after a 500 and switching on again did
    nothing. Now the definition is written only after the container step succeeded."""
    _create(client, auth_headers, instance_data)
    real = docker.ensure_running

    def failing(inst: Instance) -> Any:
        if inst.activity_log_enabled:
            raise RuntimeError("container did not become healthy")
        return real(inst)

    docker.ensure_running = failing
    r = _enable(client, auth_headers)
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail["code"] == "apply_failed" and "not changed" in detail["message"]
    stored = store.get(NAME)
    assert stored is not None and not stored.activity_log_enabled and stored.activity_ack_by is None
    docker.ensure_running = real
    assert _enable(client, auth_headers).status_code == 200
    assert docker.containers[NAME]["env"]["ACTIVITY_LOG_ENABLED"] == "1"


def test_switching_on_again_applies_a_definition_the_container_lacks(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    docker: Any,
    store: Store,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    # a container that lost the log (an older failure, a manual docker run)
    docker.containers[NAME]["env"].pop("ACTIVITY_LOG_ENABLED")
    calls = len(docker.ensure_calls)
    assert _enable(client, auth_headers).status_code == 200
    assert len(docker.ensure_calls) == calls + 1
    assert docker.containers[NAME]["env"]["ACTIVITY_LOG_ENABLED"] == "1"
    # already as defined: nothing replaced
    assert _enable(client, auth_headers).status_code == 200
    assert len(docker.ensure_calls) == calls + 1


def test_switching_off_removes_the_empty_spool(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    spool = Path(settings.activity_spool_dir) / NAME
    assert spool.is_dir() and oct(spool.stat().st_mode & 0o7777) == "0o1733"
    r = client.put(f"/v1/instances/{NAME}/activity", json={"enabled": False}, headers=auth_headers)
    assert r.status_code == 200
    assert not spool.exists()


def test_light_overview_for_the_views(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    _seed(settings, int(time.time()))
    r = client.get("/v1/activity", params={"usage": "false"}, headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["lesson_hours"] == ["07:45", "16:00"]
    inst = body["instances"][0]
    assert inst["days"] == 1 and inst["oldest"] and "usage" not in inst
    assert "category_labels" in body and "background_categories" in body


def test_day_query_is_audited_and_revalidated(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    now = int(time.time())
    _seed(settings, now)
    import datetime as dt
    from zoneinfo import ZoneInfo

    day = dt.datetime.fromtimestamp(now, ZoneInfo("Europe/Berlin")).date().isoformat()
    body = {
        "user": "s2",
        "day": day,
        "users": ["s1", "s2"],
        "audit": {"actor": "lehrer1", "role": "teacher", "scope": "user s2"},
    }
    r = client.post("/v1/activity/day", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["totals"]["blocked"] == 1 and data["domains"][0]["domain"] == "b.example"
    etag = r.headers["etag"]
    again = client.post(
        "/v1/activity/day", json=body, headers={**auth_headers, "If-None-Match": etag}
    )
    assert again.status_code == 304
    lines = [e for e in _audit_lines(settings) if e["action"] == "day"]
    assert len(lines) == 2, "the 304 is audited as well"
    assert lines[0]["user"] == "s2" and lines[0]["actor"] == "lehrer1"
    out = client.post("/v1/activity/day", json={**body, "user": "t1"}, headers=auth_headers)
    assert out.status_code == 403 and out.json()["detail"]["code"] == "not_in_scope"


def test_blocked_and_drill_down_endpoints(
    client: TestClient,
    auth_headers: dict[str, str],
    instance_data: dict[str, Any],
    settings: Settings,
) -> None:
    _create(client, auth_headers, instance_data)
    _enable(client, auth_headers)
    now = int(time.time())
    _seed(settings, now)
    r = client.post("/v1/activity/blocked", json=_q(now, users=["s1", "s2"]), headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["domains"] == [
        {"domain": "b.example", "blocked": 1, "users": 1, "category": "porn"}
    ]
    r = client.post(
        "/v1/activity/timeline",
        json=_q(now, users=["s1"], user="s1", resolution="minute", domain="a.example"),
        headers=auth_headers,
    )
    assert r.status_code == 200 and [x["domain"] for x in r.json()["rows"]] == ["a.example"]
    assert [e for e in _audit_lines(settings) if e.get("domain") == "a.example"]


def test_limit_errors_carry_a_code(
    client: TestClient, auth_headers: dict[str, str], instance_data: dict[str, Any]
) -> None:
    _create(client, auth_headers, instance_data)
    now = int(time.time())
    r = client.post(
        "/v1/activity/users", json={**_q(now), "since": now - 400 * 86400}, headers=auth_headers
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "range_too_long"
