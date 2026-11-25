# SPDX-FileCopyrightText: Kevin Stenzel
# SPDX-License-Identifier: GPL-3.0-or-later
"""Digest-pinned image updates with health-check driven auto-rollback.

Updating a running proxy at a school is risky: a bad image means every client
loses internet. So an update always records the previous (known-good) image,
applies the new one, waits for the container to become *healthy*, and rolls
back automatically if it does not.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable

from . import activity
from .docker_service import FILTER_LABEL
from .docker_service import DockerService
from .models import Instance
from .reconciler import Reconciler
from .store import Store

audit = logging.getLogger("lmnsquid.audit")


class Updater:
    """Perform health-gated, auto-rolling image updates for an instance."""

    def __init__(
        self,
        store: Store,
        docker: DockerService,
        reconciler: Reconciler,
        health_timeout: float = 90.0,
        poll_interval: float = 3.0,
        uses_filter: Callable[[str], bool] | None = None,
    ) -> None:
        self.store = store
        # whether an instance's filter settings need the category filter of the image
        self.uses_filter = uses_filter or (lambda _name: False)
        self.docker = docker
        self.reconciler = reconciler
        self.health_timeout = health_timeout
        self.poll_interval = poll_interval

    def _prev_file(self, name: str) -> Path:
        # Lives beside the yaml files; Store.list() only globs *.yaml so this is ignored there.
        return self.store.path / f"{name}.prev"

    def update(self, name: str, new_image: str) -> dict[str, Any]:
        """Update ``name`` to ``new_image``; auto-rollback if it does not turn healthy."""
        inst = self.store.get(name)
        if inst is None:
            raise KeyError(name)

        previous_image = inst.image
        self._prev_file(name).write_text(previous_image, encoding="utf-8")
        audit.info("update start name=%s from=%s to=%s", name, previous_image, new_image)

        try:
            self.reconciler.apply(inst.model_copy(update={"image": new_image}))
        except Exception as exc:
            # apply() rewrote the store but could not bring the new image up (e.g. it is
            # unpullable or the container never turns healthy). ensure_running already
            # put the previous container back; re-applying `inst` pins the store to the
            # known-good image again (a no-op for the container, it already matches).
            # Broad catch on purpose: no failure here may leave the school pinned to a
            # broken image.
            audit.warning(
                "update apply failed name=%s (%s) -> rollback to %s", name, exc, previous_image
            )
            self.reconciler.apply(inst)  # inst still carries previous_image
            return {
                "name": name,
                "updated": False,
                "rolled_back_to": previous_image,
                "failed_image": new_image,
                "error": str(exc),
            }
        if self._wait_healthy(name):
            audit.info("update ok name=%s image=%s", name, new_image)
            return {
                "name": name,
                "updated": True,
                "image": new_image,
                "previous_image": previous_image,
            }

        # Not healthy in time -> restore the known-good image.
        audit.warning("update unhealthy name=%s -> rollback to %s", name, previous_image)
        self.reconciler.apply(inst)  # inst still carries previous_image
        return {
            "name": name,
            "updated": False,
            "rolled_back_to": previous_image,
            "failed_image": new_image,
        }

    def update_all(self, target_image: str) -> list[dict[str, Any]]:
        """Update every stored instance to ``target_image``, each with its own
        health-gated auto-rollback. Instances already on the target are skipped
        so a no-op run (e.g. a ``.deb`` upgrade whose default did not move) does
        not needlessly recreate any container."""
        results: list[dict[str, Any]] = []
        target = self.docker.image_info(target_image)
        for inst in self.store.list():
            if inst.image == target_image:
                results.append({"name": inst.name, "updated": False, "skipped": True})
                continue
            reason = self._keep_reason(inst, target)
            if reason:
                audit.warning(
                    "update-all keeps name=%s on image=%s (target %s): %s",
                    inst.name,
                    inst.image,
                    target_image,
                    reason,
                )
                results.append(
                    {
                        "name": inst.name,
                        "updated": False,
                        "kept": True,
                        "image": inst.image,
                        "target": target_image,
                        "reason": reason,
                    }
                )
                continue
            try:
                results.append(self.update(inst.name, target_image))
            except Exception as exc:
                # One instance failing (even during its own rollback) must not abort
                # the whole batch — record it and carry on to the rest.
                audit.error("update-all failed name=%s (%s)", inst.name, exc)
                results.append({"name": inst.name, "updated": False, "error": str(exc)})
        return results

    def _keep_reason(self, inst: Instance, target: dict[str, Any] | None) -> str | None:
        """Why update-all must leave ``inst`` on its image, or ``None``.

        A package upgrade runs update-all onto the maintained default image (postinst). That
        default is bumped by a separate release step; until then it may be older than what an
        instance runs, or lack what the instance uses. update-all never downgrades: an older
        image, or one without the category filter (filter in use) or without the activity
        log receiver (log on), is not applied; ``lmnsquid update NAME IMAGE`` still is."""
        if target is None:
            return None  # cannot inspect it: update() pulls and rolls back on its own
        labels = target.get("labels") or {}
        if self.uses_filter(inst.name) and not labels.get(FILTER_LABEL):
            return "the target image has no category filter, which this instance uses"
        if inst.activity_log_enabled and not labels.get(activity.ACTIVITY_LABEL):
            return "the target image has no activity log, which is on for this instance"
        current = self.docker.image_info(inst.image, pull=False)
        if current is None:
            return None
        for label, what in (
            (FILTER_LABEL, "category filter"),
            (activity.ACTIVITY_LABEL, "activity log"),
        ):
            have, get = _version(current["labels"].get(label)), _version(labels.get(label))
            if have is not None and (get is None or get < have):
                return f"the target image has an older {what} (version {get}, instance {have})"
        if (
            current.get("created")
            and target.get("created")
            and target["created"] < current["created"]
        ):
            return (
                f"the target image is older than the instance's "
                f"({target['created'][:19]} < {current['created'][:19]})"
            )
        return None

    def rollback(self, name: str) -> dict[str, Any]:
        """Revert ``name`` to the image recorded before the last update."""
        inst = self.store.get(name)
        if inst is None:
            raise KeyError(name)
        prev_file = self._prev_file(name)
        if not prev_file.is_file():
            raise FileNotFoundError(f"no previous image recorded for {name}")
        previous_image = prev_file.read_text(encoding="utf-8").strip()
        audit.info("rollback name=%s to=%s", name, previous_image)
        self.reconciler.apply(inst.model_copy(update={"image": previous_image}))
        return {"name": name, "rolled_back_to": previous_image}

    def _wait_healthy(self, name: str) -> bool:
        deadline = time.monotonic() + self.health_timeout
        while True:
            st = self.docker.status(name)
            health = st.get("health")
            if health == "healthy":
                return True
            if health == "unhealthy":
                return False
            # Exists but crashed/exited: no healthcheck will ever pass -> fail fast.
            if st.get("exists") and not st.get("running") and health is None:
                return False
            if time.monotonic() >= deadline:
                return False
            time.sleep(self.poll_interval)


def _version(value: Any) -> int | None:
    """A capability label's value as a number (``"2"`` -> 2); ``None`` when absent."""
    try:
        return int(str(value)) if value not in (None, "") else None
    except ValueError:
        return 1
