# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""FastAPI application factory for the linuxmuster-squid control plane."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
import time
from importlib.metadata import version as dist_version
from typing import Any

from docker.errors import DockerException
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from . import activity, activity_api, activity_query
from . import catalog as catalog_mod
from .blocklist import Blocklist, noauth_list
from .config import Settings
from .docker_service import DockerService, KeytabMissing, keytab_problem
from .customlists import CustomError, CustomStore, OwnCategory, OwnSource
from .filters import FilterSettings, FilterStore, allowed_list, explain, parse_stats
from .filters import summary as filter_summary
from .blocklist import normalize_domain
from .models import (
    DEFAULT_IMAGE,
    BlocklistEntry,
    Instance,
    InstancePatch,
    NoauthEntry,
    UpdateRequest,
)
from .reconciler import Reconciler
from .secrets import MAX_BYTES as SECRET_MAX_BYTES
from .secrets import SecretError, describe_secret, write_secret
from .security import make_verify_token
from .store import Store
from .updater import Updater

audit = logging.getLogger("lmnsquid.audit")

# {name} path param flows into Store filenames + docker names; require a safe school-role name.
_NAME_PARAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,62}$")


def spawn_catalog_update() -> None:
    """Start ``lmnsquid-catalog update`` detached (it takes about a minute, ADR-022).

    The build takes its own lock and writes its result to ``status.json`` of the cache
    directory, which ``GET /v1/catalog`` reports; its output goes to the journal.
    """
    subprocess.Popen(
        [sys.executable, "-m", "lmnsquid.catalog", "update"],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def create_app(
    settings: Settings,
    store: Store,
    reconciler: Reconciler,
    docker: DockerService,
    updater: Updater,
) -> FastAPI:
    """Build the FastAPI app wiring routes to the store, reconciler and docker service."""
    verify = make_verify_token(settings)
    blocklist = Blocklist(settings.blocklists_dir)
    noauth = noauth_list(settings.blocklists_dir)
    allowed = allowed_list(settings.blocklists_dir)
    filters = FilterStore(settings.blocklists_dir, settings.filter_timezone)
    catalog_paths = catalog_mod.paths_from_settings(settings)
    app = FastAPI(title="linuxmuster-squid control plane")
    # Replaceable in tests: starts the catalog build in the background.
    app.state.spawn_catalog_update = spawn_catalog_update

    @app.exception_handler(DockerException)
    async def _docker_unreachable(_request: Request, exc: DockerException) -> JSONResponse:
        # Docker daemon down / Engine-API error -> 503 with a clear detail, not a raw 500.
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": f"docker daemon unreachable: {exc}"},
        )

    @app.exception_handler(KeytabMissing)
    async def _keytab_missing(_request: Request, exc: KeytabMissing) -> JSONResponse:
        # No container was made; a create/edit has stored the definition all the same.
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    auth = [Depends(verify)]

    def _require(name: str) -> Instance:
        if not _NAME_PARAM_RE.match(name):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="invalid instance name",
            )
        inst = store.get(name)
        if inst is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"instance {name!r} not found",
            )
        return inst

    def _apply(inst: Instance) -> dict[str, Any]:
        """Apply ``inst``; report a container that refuses to come up legibly.

        ``ensure_running`` keeps/restores the previous container and raises with the
        reason — pass that on instead of a bare "Internal Server Error".
        """
        try:
            return reconciler.apply(inst)
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc

    def _catalog_config() -> catalog_mod.Config:
        try:
            return catalog_paths.config()
        except (catalog_mod.CatalogError, OSError, ValueError, KeyError, TypeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"catalog configuration unusable ({settings.catalog_config}): {exc}",
            ) from exc

    def _catalog_brief() -> dict[str, Any]:
        info = catalog_mod.status(catalog_paths)
        return {
            "available": info["available"],
            "old": info.get("old", False),
            "problems_old": info.get("problems_old", False),
            "error": info.get("error"),
        }

    def _status(inst: Instance, catalog_brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """Container state plus what keeps the definition from running (additive fields).

        ``problem`` is ``"keytab"`` (with ``problem_detail``) when the keytab is not a usable
        file in secrets_dir, else ``None``. ``filter`` summarises the category filter.
        """
        result = docker.status(inst.name)
        problem = keytab_problem(docker.secrets_dir, inst.keytab_secret)
        result["problem"] = "keytab" if problem else None
        result["problem_detail"] = problem
        result["filter"] = filter_summary(
            filters.read(inst.name), catalog_brief or _catalog_brief(), time.time()
        )
        flt = result["filter"]
        if flt["configured"] and flt["categories"] and result.get("filter_capable") is False:
            # e.g. after a rollback or the update-all to an older pinned image: nothing filters
            flt["problem"] = "image_without_filter"
            flt["problem_detail"] = result.get("image")
        return result

    def _apply_filter(name: str) -> dict[str, Any]:
        """Make the running squid use the written filter files now (reconfigure, which also
        empties squid's cache of helper answers, measured with squid 6.14)."""
        catalog_mod.write_protected(catalog_paths.catalog_dir, settings.protected_file)
        try:
            if not docker.filter_active(name):
                return {
                    "applied": False,
                    "reason": "image",
                    "detail": f"the data-plane image of {name!r} has no category filter yet; "
                    "the settings are stored and take effect once the instance runs an image "
                    "with it (lmnsquid update)",
                }
            result = docker.reload(name)
        except LookupError as exc:
            return {
                "applied": False,
                "reason": "not_running",
                "detail": f"{exc}; the settings take effect when it starts",
            }
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc
        return {"applied": True, "notices": result.get("notices", [])}

    def _warnings(config: catalog_mod.Config, body: FilterSettings) -> list[dict[str, str]]:
        """The warnings the WebUI shows for what is switched on: expert categories and strict
        variants (one per category, both texts when both apply)."""
        out: list[dict[str, str]] = []
        for cat_id in body.categories:
            cat = config.category(cat_id) or {}
            texts = [" ".join(str(cat.get("warning") or "").split())]
            chosen = body.variants.get(cat_id) or config.default_variant(cat_id)
            variant: dict[str, Any] = next(
                (v for v in cat.get("variants") or [] if v["id"] == chosen), {}
            )
            texts.append(" ".join(str(variant.get("warning") or "").split()))
            text = " ".join(t for t in texts if t)
            if text:
                label = cat.get("label", cat_id)
                if variant.get("label") and not variant.get("default"):
                    label = f"{label} ({variant['label']})"
                out.append({"category": cat_id, "label": label, "warning": text})
        return out

    def _filter_view(name: str) -> dict[str, Any]:
        data = filters.read(name)
        now = time.time()
        zone = (data or {}).get("timezone") or filters.timezone
        return {
            "name": name,
            "configured": data is not None,
            "broken": bool(data and data.get("broken")),
            # the zone the schedules are evaluated in (read-only; config.yml filter_timezone)
            "settings": {**filters.settings(name).model_dump(), "timezone": zone},
            "timezone": zone,
            "summary": filter_summary(data, _catalog_brief(), now),
        }

    def _ensure(inst: Instance) -> dict[str, Any]:
        """Create (or re-create) the container of a stored definition, health-gated."""
        try:
            return docker.ensure_running(inst)
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc

    def _check_log_params(tail: int, grep: str | None) -> None:
        if not 1 <= tail <= 10000:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="tail must be between 1 and 10000",
            )
        if grep is not None and len(grep) > 200:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="grep pattern too long (max 200 chars)",
            )

    # ------------------------------------------------------------------ health
    @app.get("/v1/health")
    async def health() -> dict[str, str]:
        # "tls" only when a TLS listener is configured: "ok" or "failed: <reason>" (the
        # loopback API keeps running when the TLS listener cannot, see main.serve_all).
        tls = getattr(app.state, "tls", None)
        return {"status": "ok", "tls": tls} if tls else {"status": "ok"}

    @app.get("/v1/version", dependencies=auth)
    async def version() -> dict[str, str]:
        # The installed package carries the debian/changelog version (setup.py), so
        # this is exactly what `dpkg -s linuxmuster-squid` says.
        return {"version": dist_version("lmnsquid")}

    # NOTE: the endpoints below do blocking docker-py / health-poll work; they are
    # plain `def` so FastAPI runs them in a threadpool instead of stalling the event
    # loop (an `update-all` can otherwise hold it for minutes and hang /v1/health).
    @app.post("/v1/reconcile", dependencies=auth)
    def reconcile() -> dict[str, Any]:
        """Re-apply every stored instance (reconverge drift / restore on a fresh host).

        Always 200 with every instance's status; ``failed`` lists the names whose
        container could not be brought up (their entries carry ``error``).
        """
        audit.info("reconcile all instances")
        results = reconciler.reconcile_all()
        failed = [r["name"] for r in results if "error" in r]
        if failed:
            audit.warning("reconcile failed for %s", ", ".join(failed))
        return {"reconciled": results, "failed": failed}

    @app.post("/v1/update-all", dependencies=auth)
    def update_all() -> dict[str, Any]:
        """Lift every instance onto the maintained default image (per-instance rollback)."""
        audit.info("update-all to default image=%s", DEFAULT_IMAGE)
        return {"results": updater.update_all(DEFAULT_IMAGE)}

    @app.get("/v1/status", dependencies=auth)
    def all_status() -> list[dict[str, Any]]:
        """Container state of every stored instance in one call (overview of the WebUI plugin)."""
        brief = _catalog_brief()
        return [_status(inst, brief) for inst in store.list()]

    @app.get("/v1/schema", dependencies=auth)
    async def schema() -> dict[str, Any]:
        """JSON schema of the instance model (fields, types, defaults), for client-side forms.

        Validation stays here: a client shows the 422 this API answers per field.
        """
        return {
            "instance": Instance.model_json_schema(),
            "instance_patch": InstancePatch.model_json_schema(),
            "filter_settings": FilterSettings.model_json_schema(),
            "own_category": OwnCategory.model_json_schema(),
            "own_source": OwnSource.model_json_schema(),
        }

    # ------------------------------------------------- category catalog (ADR-022)
    @app.get("/v1/catalog", dependencies=auth)
    def get_catalog() -> dict[str, Any]:
        """Catalog state (age, sizes, last run), categories with groups, sources, licences,
        and the profiles."""
        # the zone of the schedules, in which clients show the server's times too
        return {
            **catalog_mod.status(catalog_paths, _catalog_config()),
            "timezone": filters.timezone,
        }

    @app.post("/v1/catalog/update", dependencies=auth, status_code=status.HTTP_202_ACCEPTED)
    def update_catalog() -> dict[str, Any]:
        """Start a catalog build in the background; ``GET /v1/catalog`` shows its result."""
        if catalog_mod.is_building(catalog_paths.cache_dir):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="a catalog build is already running"
            )
        audit.info("catalog update started")
        app.state.spawn_catalog_update()
        return {"started": True}

    @app.get("/v1/catalog/lookup", dependencies=auth)
    def catalog_lookup(domain: str) -> dict[str, Any]:
        """The categories and sources that list ``domain`` (or a parent of it)."""
        config = _catalog_config()
        labels = {c["id"]: c["label"] for c in config.categories}
        host = _domain_param(domain)
        result = explain(
            host,
            None,
            filters.lists.root / "-none-",
            catalog_paths.catalog_dir,
            labels,
            time.time(),
        )
        return {k: result[k] for k in ("host", "listed_in", "sources")}

    # ------------------------------------------- the admin's own sources and categories
    custom = CustomStore(settings.catalog_custom, settings.catalog_dir, settings.catalog_config)

    def _custom(call: Any, *args: Any) -> Any:
        try:
            return call(*args)
        except CustomError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    @app.get("/v1/catalog/custom", dependencies=auth)
    def get_custom() -> dict[str, Any]:
        """Own sources and own categories (with the number of hand-entered domains)."""
        data = _custom(custom.read)
        for cat in data["categories"]:
            cat["domains"] = len(_custom(custom.domains, cat["id"]))
        return data

    @app.post("/v1/catalog/custom/categories", dependencies=auth)
    def add_own_category(body: OwnCategory) -> dict[str, Any]:
        entry = _custom(custom.add_category, body)
        audit.info("own category add id=%s", body.id)
        return entry

    @app.delete(
        "/v1/catalog/custom/categories/{cat_id}",
        dependencies=auth,
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def remove_own_category(cat_id: str) -> None:
        """Remove it with its list and its own sources; instances that use it ignore it."""
        _custom(custom.remove_category, cat_id)
        audit.info("own category remove id=%s", cat_id)

    @app.get("/v1/catalog/custom/categories/{cat_id}/domains", dependencies=auth)
    def get_own_domains(cat_id: str) -> dict[str, Any]:
        return {"id": cat_id, "domains": _custom(custom.domains, cat_id)}

    @app.put("/v1/catalog/custom/categories/{cat_id}/domains", dependencies=auth)
    def put_own_domains(cat_id: str, body: dict[str, list[str]]) -> dict[str, Any]:
        """Replace the hand-entered list; effective after up to ~60 s (squid's answer cache) on
        every instance that uses the category (no catalog build, no reload)."""
        domains = _custom(custom.set_domains, cat_id, body.get("domains") or [])
        audit.info("own category domains id=%s count=%d", cat_id, len(domains))
        return {"id": cat_id, "domains": domains}

    @app.post("/v1/catalog/custom/sources", dependencies=auth)
    def add_own_source(body: OwnSource) -> dict[str, Any]:
        """A list on the internet for a category; downloaded and checked at the next catalog
        update, which this starts when a catalog exists."""
        if not _catalog_config().category(body.category):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"unknown category {body.category!r}",
            )
        entry = _custom(custom.add_source, body)
        audit.info("own source add id=%s url=%s category=%s", body.id, body.url, body.category)
        started = False
        if (catalog_paths.catalog_dir / catalog_mod.CURRENT).exists() and not (
            catalog_mod.is_building(catalog_paths.cache_dir)
        ):
            app.state.spawn_catalog_update()
            started = True
        return {**entry, "catalog_update_started": started}

    @app.delete(
        "/v1/catalog/custom/sources/{src_id}",
        dependencies=auth,
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def remove_own_source(src_id: str) -> None:
        _custom(custom.remove_source, src_id)
        catalog_mod.forget_source(catalog_paths, src_id)
        audit.info("own source remove id=%s", src_id)

    # ---------------------------------------------------- write-only secrets (ADR-020)
    @app.put(
        "/v1/secrets/{name}",
        dependencies=auth,
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def put_secret(name: str, request: Request) -> Response:
        """Write the keytab ``name`` into secrets_dir (raw body, 0600). Never readable back.

        Instances using it pick it up on their next (re)start: the container entrypoint
        copies the mounted file at start.
        """
        # The limit while reading, not after: a client cannot make us buffer a large body.
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > SECRET_MAX_BYTES:
            raise HTTPException(
                status_code=413, detail=f"secret larger than {SECRET_MAX_BYTES} bytes"
            )
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > SECRET_MAX_BYTES:
                raise HTTPException(
                    status_code=413, detail=f"secret larger than {SECRET_MAX_BYTES} bytes"
                )
            chunks.append(chunk)
        body = b"".join(chunks)
        try:
            write_secret(settings.secrets_dir, name, body)
        except SecretError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        audit.info("secret written name=%s bytes=%d", name, len(body))
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/v1/secrets/{name}", dependencies=auth)
    async def get_secret(name: str) -> dict[str, Any]:
        """Only whether the secret exists and its mtime, never the content."""
        try:
            return describe_secret(settings.secrets_dir, name)
        except SecretError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    # --------------------------------------------------------------- instances
    @app.post(
        "/v1/instances",
        dependencies=auth,
        status_code=status.HTTP_201_CREATED,
    )
    def create_instance(inst: Instance) -> dict[str, Any]:
        result = _apply(inst)
        audit.info("create instance name=%s image=%s", inst.name, inst.image)
        return {"instance": inst, "status": result}

    @app.get("/v1/instances", dependencies=auth)
    async def list_instances() -> list[Instance]:
        return store.list()

    @app.get("/v1/instances/{name}", dependencies=auth)
    async def get_instance(name: str) -> Instance:
        return _require(name)

    @app.patch("/v1/instances/{name}", dependencies=auth)
    def patch_instance(name: str, patch: InstancePatch) -> dict[str, Any]:
        existing = _require(name)
        updates = patch.model_dump(exclude_unset=True)
        # Re-validate the merged instance through Instance validators; school/role
        # are not in InstancePatch, so the identity/name stays immutable.
        try:
            merged = Instance.model_validate(
                {**existing.model_dump(exclude={"name", "container_name"}), **updates}
            )
        except ValidationError as exc:
            # A 422 naming the field, like a bad POST body (it was a bare 500 before).
            raise RequestValidationError(
                exc.errors(include_url=False, include_context=False)
            ) from exc
        result = _apply(merged)
        audit.info(
            "patch instance name=%s fields=%s",
            merged.name,
            sorted(updates.keys()),
        )
        return {"instance": merged, "status": result}

    @app.delete(
        "/v1/instances/{name}",
        dependencies=auth,
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def delete_instance(name: str, keep_logs: bool = False) -> None:
        """Remove the instance: container, cache + log volumes, blocklist, definition.

        ``keep_logs=true`` retains the access-log volume ``lmnsquid-logs-<name>``.
        """
        _require(name)
        reconciler.remove(name, keep_logs=keep_logs)
        # The activity log's day files and spool go with the instance, also with keep_logs
        # (they are derived from the access log, which keep_logs is about; ADR-023).
        activity.purge_instance(settings.activity_dir, settings.activity_spool_dir, name)
        audit.info("delete instance name=%s keep_logs=%s", name, keep_logs)

    # ---------------------------------------------------------------- blocklist
    @app.get("/v1/instances/{name}/blocklist", dependencies=auth)
    async def get_blocklist(name: str) -> dict[str, Any]:
        _require(name)
        return {"name": name, "domains": blocklist.read(name)}

    @app.post("/v1/instances/{name}/blocklist", dependencies=auth)
    async def add_blocked_domain(name: str, entry: BlocklistEntry) -> dict[str, Any]:
        """Block ``entry.domain`` and its subdomains (takes effect after ``reload``)."""
        _require(name)
        domains = blocklist.add(name, entry.domain)
        audit.info("blocklist add name=%s domain=%s", name, entry.domain)
        return {"name": name, "domains": domains}

    @app.delete("/v1/instances/{name}/blocklist/{domain}", dependencies=auth)
    async def remove_blocked_domain(name: str, domain: str) -> dict[str, Any]:
        _require(name)
        try:
            domains = blocklist.remove(name, domain)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{domain!r} is not on the blocklist of {name!r}",
            ) from exc
        audit.info("blocklist remove name=%s domain=%s", name, domain)
        return {"name": name, "domains": domains}

    @app.post("/v1/instances/{name}/blocklist/reload", dependencies=auth)
    def reload_blocklist(name: str) -> dict[str, Any]:
        """Make the running squid re-read the list (``squid -k reconfigure`` in the container)."""
        _require(name)
        audit.info("blocklist reload name=%s", name)
        try:
            return docker.reload(name)
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc

    # ------------------------------------------- domains without proxy auth (ADR-016)
    @app.get("/v1/instances/{name}/noauth", dependencies=auth)
    async def get_noauth(name: str) -> dict[str, Any]:
        _require(name)
        return {"name": name, "domains": noauth.read(name)}

    @app.post("/v1/instances/{name}/noauth", dependencies=auth)
    async def add_noauth_domain(name: str, entry: NoauthEntry) -> dict[str, Any]:
        """Let ``entry.domain`` and its subdomains through without proxy auth (after ``reload``)."""
        _require(name)
        domains = noauth.add(name, entry.domain)
        audit.info("noauth add name=%s domain=%s", name, entry.domain)
        return {"name": name, "domains": domains}

    @app.delete("/v1/instances/{name}/noauth/{domain}", dependencies=auth)
    async def remove_noauth_domain(name: str, domain: str) -> dict[str, Any]:
        _require(name)
        try:
            domains = noauth.remove(name, domain)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{domain!r} is not on the noauth list of {name!r}",
            ) from exc
        audit.info("noauth remove name=%s domain=%s", name, domain)
        return {"name": name, "domains": domains}

    @app.post("/v1/instances/{name}/noauth/reload", dependencies=auth)
    def reload_noauth(name: str) -> dict[str, Any]:
        """Re-read the lists (lists-sync.sh, ``squid -k reconfigure``), refused if the image
        has no noauth list.

        An image from before ADR-016 has no noauth ACL in its squid.conf and never reads the
        list: answer 409 instead of a silent "reloaded". (A ``noauth.domains`` that appeared
        after the container started is read by this reload.)
        """
        _require(name)
        audit.info("noauth reload name=%s", name)
        try:
            if not docker.noauth_active(name):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"the data-plane image of {name!r} does not support the noauth list, "
                        "so the list has no effect: it needs a linuxmuster-squid release whose "
                        "pinned data-plane image supports it; installing that release moves the "
                        "instances onto that image (update-all), and `lmnsquid update "
                        f"{name}` moves this one if it stayed on its old image"
                    ),
                )
            return docker.reload(name)
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc

    # ------------------------------------------- category filter per instance (ADR-022)
    def _domain_param(domain: str) -> str:
        try:
            return normalize_domain(domain)[1:]
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

    @app.get("/v1/instances/{name}/filter", dependencies=auth)
    def get_filter(name: str) -> dict[str, Any]:
        _require(name)
        return _filter_view(name)

    @app.put("/v1/instances/{name}/filter", dependencies=auth)
    def put_filter(name: str, body: FilterSettings) -> dict[str, Any]:
        """Set categories, schedules and SafeSearch; applied at once to a running instance."""
        _require(name)
        config = _catalog_config()
        unknown = [c for c in body.categories if c not in config.category_ids]
        if unknown:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"unknown categories: {', '.join(unknown)}",
            )
        for cat_id, variant in body.variants.items():
            known = [v["id"] for v in (config.category(cat_id) or {}).get("variants") or []]
            if variant not in known:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"unknown variant {variant!r} of category {cat_id!r}",
                )
        before = filters.read(name) or {}
        same = (
            before
            and not before.get("broken")
            and all(
                before.get(k, {} if k in ("variants", "schedules", "safesearch") else [])
                == (body.model_dump(mode="json")[k])
                for k in ("categories", "variants", "schedules", "safesearch")
            )
        )
        if same:
            # nothing changed: no write, no reconfigure, no catalog update
            return {
                **_filter_view(name),
                "applied": True,
                "unchanged": True,
                "missing_sources": [],
                "catalog_update_started": False,
                "warnings": _warnings(config, body),
            }
        written = filters.write(name, body, config.fail_closed)
        audit.info(
            "filter set name=%s categories=%s safesearch=%s",
            name,
            ",".join(body.categories) or "-",
            body.safesearch.model_dump(),
        )
        # Sources this selection uses that the catalog does not hold yet (a stricter variant,
        # an expert category): the catalog is updated in the background right away.
        missing = catalog_mod.missing_for(catalog_paths, config, written)
        started = False
        if missing and (catalog_paths.catalog_dir / catalog_mod.CURRENT).exists():
            if not catalog_mod.is_building(catalog_paths.cache_dir):
                app.state.spawn_catalog_update()
                started = True
        return {
            **_filter_view(name),
            **_apply_filter(name),
            "missing_sources": missing,
            "catalog_update_started": started,
            "warnings": _warnings(config, body),
        }

    @app.get("/v1/instances/{name}/filter/lookup", dependencies=auth)
    def filter_lookup(name: str, domain: str) -> dict[str, Any]:
        """Why ``domain`` is or is not blocked for this instance ("Warum ist X gesperrt?")."""
        _require(name)
        host = _domain_param(domain)
        labels = {c["id"]: c["label"] for c in _catalog_config().categories}
        return explain(
            host,
            filters.read(name),
            filters.lists.dir_for(name),
            catalog_paths.catalog_dir,
            labels,
            time.time(),
        )

    @app.get("/v1/instances/{name}/filter/stats", dependencies=auth)
    def filter_stats(name: str, days: int = 30) -> dict[str, Any]:
        """Filtered requests per day and category, without users or addresses."""
        _require(name)
        if not 1 <= days <= 3650:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="days must be between 1 and 3650",
            )
        try:
            text = docker.filter_stats(name)
        except LookupError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc
        return {"name": name, **parse_stats(text, days, time.time())}

    # ---------------------------------------------- exceptions (allowed.domains)
    @app.get("/v1/instances/{name}/allowlist", dependencies=auth)
    async def get_allowlist(name: str) -> dict[str, Any]:
        _require(name)
        return {"name": name, "domains": allowed.read(name)}

    @app.post("/v1/instances/{name}/allowlist", dependencies=auth)
    async def add_allowed_domain(name: str, entry: BlocklistEntry) -> dict[str, Any]:
        """Except ``entry.domain`` and its subdomains from blocklist and categories (after
        ``reload``)."""
        _require(name)
        domains = allowed.add(name, entry.domain)
        audit.info("allowlist add name=%s domain=%s", name, entry.domain)
        return {"name": name, "domains": domains}

    @app.delete("/v1/instances/{name}/allowlist/{domain}", dependencies=auth)
    async def remove_allowed_domain(name: str, domain: str) -> dict[str, Any]:
        _require(name)
        try:
            domains = allowed.remove(name, domain)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        except KeyError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{domain!r} is not on the exception list of {name!r}",
            ) from exc
        audit.info("allowlist remove name=%s domain=%s", name, domain)
        return {"name": name, "domains": domains}

    @app.post("/v1/instances/{name}/allowlist/reload", dependencies=auth)
    def reload_allowlist(name: str) -> dict[str, Any]:
        """Apply the exceptions now; 409 when the image does not know them."""
        _require(name)
        audit.info("allowlist reload name=%s", name)
        result = _apply_filter(name)
        if not result["applied"]:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=result["detail"])
        return {"name": name, "reloaded": True, "notices": result["notices"]}

    # ----------------------------------------------------------- lifecycle ops
    # start/restart of an instance WITHOUT a container (never created, its creation failed, e.g.
    # for a missing keytab, or removed by hand) create it from the stored definition, like
    # reconcile does for this one instance; before, start answered 200 and did nothing.
    @app.post("/v1/instances/{name}/start", dependencies=auth)
    def start_instance(name: str) -> dict[str, Any]:
        inst = _require(name)
        audit.info("start instance name=%s", name)
        if not docker.status(name).get("exists"):
            return _ensure(inst)
        if inst.activity_log_enabled:
            # a missing or foreign spool is repaired before the container mounts it again
            # (cold recheck N2)
            activity.ensure_spool(settings.activity_spool_dir, name)
        return docker.start(name)

    @app.post("/v1/instances/{name}/stop", dependencies=auth)
    async def stop_instance(name: str) -> dict[str, Any]:
        _require(name)
        audit.info("stop instance name=%s", name)
        return docker.stop(name)

    @app.post("/v1/instances/{name}/restart", dependencies=auth)
    def restart_instance(name: str) -> dict[str, Any]:
        inst = _require(name)
        audit.info("restart instance name=%s", name)
        if not docker.status(name).get("exists"):
            return _ensure(inst)
        if inst.activity_log_enabled:
            # a missing or foreign spool is repaired before the container mounts it again
            # (cold recheck N2)
            activity.ensure_spool(settings.activity_spool_dir, name)
        return docker.restart(name)

    @app.get("/v1/instances/{name}/status", dependencies=auth)
    def instance_status(name: str) -> dict[str, Any]:
        return _status(_require(name))

    @app.get("/v1/instances/{name}/logs", dependencies=auth)
    async def instance_logs(
        name: str,
        tail: int = 100,
        since: int | None = None,
        until: int | None = None,
        grep: str | None = None,
    ) -> dict[str, str]:
        _require(name)
        _check_log_params(tail, grep)
        return {"logs": docker.logs(name, tail=tail, since=since, until=until, grep=grep)}

    @app.get("/v1/instances/{name}/logs/access", dependencies=auth)
    async def instance_access_logs(
        name: str,
        tail: int = 200,
        since: int | None = None,
        until: int | None = None,
        grep: str | None = None,
    ) -> dict[str, str]:
        """Query the retained (gzip-rotated) access-log history in the log volume."""
        _require(name)
        _check_log_params(tail, grep)
        return {"logs": docker.access_logs(name, since=since, until=until, grep=grep, tail=tail)}

    # ---------------------------------------------------- digest-pinned updates
    @app.post("/v1/instances/{name}/update", dependencies=auth)
    def update_instance(name: str, body: UpdateRequest) -> dict[str, Any]:
        _require(name)
        audit.info("update request name=%s image=%s", name, body.image)
        return updater.update(name, body.image)

    @app.post("/v1/instances/{name}/rollback", dependencies=auth)
    def rollback_instance(name: str) -> dict[str, Any]:
        _require(name)
        audit.info("rollback request name=%s", name)
        try:
            return updater.rollback(name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    activity_api.register(
        app,
        settings,
        store,
        auth,
        _require,
        lambda inst: _ensure(inst),
        lambda n: docker.status(n),
        lambda inst: docker.is_current(inst),
        activity_query.Categorizer(settings.catalog_dir, lambda: catalog_paths.config()),
    )
    return app
