"""Checkpoint-bound restart, with an independent durable admission fence."""

import json
import os
import sqlite3
import threading
from contextlib import ExitStack
from pathlib import Path

from allox.runtime.extensions import ExecutionContribution
from allox.workspace.store import WorkspaceError, validate_id
from allox_recovery_checks.ownership import exclusive_owner
from allox_session_services.runtime import ServiceRuntime, validate_spec

META = "allox.session_service.v1"
BLOCKED = frozenset({"restoring", "failed"})


def _id(kind, value):
    if not isinstance(value, str):
        raise WorkspaceError(f"{kind} requires a string identifier")
    return validate_id(kind, value)


class SessionServicesFeature:
    name = "session-services"
    abi = 1
    rpc_prefixes = ("service.",)

    def __init__(self, *, context, config):
        if context.management_mutation_abi != 1 or not context.cgroups or not context.prepare_execution:
            raise WorkspaceError("Session services require Core mutation, process and network support")
        self.context = context
        self.store = context.store
        self.lock = threading.RLock()
        self.per_session = {}
        self.owner = threading.local()
        self.ownership = ExitStack()
        root = Path(config["root"])
        workspace = self.store.root.resolve()
        if (not root.is_absolute() or any(p.is_symlink() for p in (root, *root.parents))
                or root == workspace or workspace in root.parents):
            raise WorkspaceError("Session service state must be absolute, private and outside workspace")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.stat().st_mode & 0o077:
            raise WorkspaceError("Session service state directory must have private permissions")
        database = root / "services.sqlite3"
        if database.is_symlink() or (database.exists() and not database.is_file()):
            raise WorkspaceError("Session service database must be a regular file")
        try:
            self.ownership.enter_context(exclusive_owner(root / "owner.lock"))
            self.db = sqlite3.connect(database, check_same_thread=False)
            os.chmod(database, 0o600)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("CREATE TABLE IF NOT EXISTS owner (value TEXT PRIMARY KEY)")
            binding = json.dumps([str(workspace), str(context.cgroups.root)])
            rows = self.db.execute("SELECT value FROM owner").fetchall()
            if rows and rows != [(binding,)]:
                raise WorkspaceError("Session service database belongs to a different workspace or cgroup")
            self.db.execute("INSERT OR IGNORE INTO owner VALUES (?)", (binding,))
            self.db.execute("CREATE TABLE IF NOT EXISTS records (agent TEXT, session TEXT, "
                            "kind TEXT, body TEXT, PRIMARY KEY(agent, session, kind))")
            self.db.commit()
            self.runtime = ServiceRuntime(context)
            self.fences = set()
            for agent, session, body in self.db.execute(
                "SELECT agent, session, body FROM records WHERE kind='report'"
            ).fetchall():
                key = (agent, session)
                report = json.loads(body)
                if report["status"] in BLOCKED:
                    self.fences.add(key)
                # No stale instance or stale readiness survives a daemon restart.
                self.runtime.stop(key)
                if report["status"] in {"ready", "starting"}:
                    self._report(key, {**report, "status": "failed",
                                       "reason": "daemon restarted; service must be recovered again"})
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.ownership.close()
            raise

    def _key(self, params):
        return tuple(_id(kind, params.get(kind + "_id")) for kind in ("agent", "session"))

    def _session_lock(self, key):
        with self.lock:
            return self.per_session.setdefault(key, threading.RLock())

    def _get(self, key, kind):
        with self.lock:
            row = self.db.execute("SELECT body FROM records WHERE agent=? AND session=? AND kind=?",
                                  (*key, kind)).fetchone()
        return json.loads(row[0]) if row else None

    def _put(self, key, kind, value):
        self.db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?)",
                        (*key, kind, json.dumps(value, sort_keys=True)))

    def _report(self, key, report, *, set_plan=False, plan=None):
        if report["status"] in BLOCKED:
            self.fences.add(key)
        with self.lock, self.db:
            if set_plan:
                if plan is None:
                    self.db.execute("DELETE FROM records WHERE agent=? AND session=? AND kind='plan'", key)
                else:
                    self._put(key, "plan", plan)
            self._put(key, "report", report)
        if report["status"] not in BLOCKED:
            self.fences.discard(key)

    def assert_session_ready(self, agent_id, session_id):
        key = (agent_id, session_id)
        # Called under the lease-registry lock; never acquire a plugin lock here.
        if key in self.fences and getattr(self.owner, "key", None) != key:
            raise WorkspaceError("Session service recovery pending or failed; session remains fenced")

    def prepare_execution(self, agent_id, session_id):
        return ExecutionContribution()

    def dispatch(self, action, params):
        key = self._key(params)
        with self._session_lock(key):
            self.store.describe(*key)
            if action == "service.status":
                return {"definition": self._get(key, "plan"), "report": self._get(key, "report"),
                        "fenced": key in self.fences, "launcher_pid": self.runtime.status(key)}
            if action not in {"service.configure", "service.start", "service.stop"}:
                raise WorkspaceError(f"unknown action: {action}")
            with self.context.executions.mutation(*key):
                if action == "service.configure":
                    plan = validate_spec(params.get("definition"))
                    with self.lock, self.db:
                        self._put(key, "plan", plan)
                    return {"definition": plan}
                if action == "service.stop":
                    self.runtime.stop(key)
                    report = {"status": "stopped"}
                    self._report(key, report, set_plan=True)
                    return report
                plan = self._get(key, "plan")
                if plan is None:
                    raise WorkspaceError("configure a Session service before starting it")
                self.runtime.stop(key)
                # Crash recovery must know about the process before it can execute.
                with self.lock, self.db:
                    self._put(key, "report", {"status": "starting", "port": plan["port"]})
                try:
                    report = {"status": "ready", **self.runtime.start(key, plan, set())}
                except Exception as exc:
                    self._report(key, {"status": "stopped", "reason": str(exc)[:512]})
                    raise WorkspaceError(f"Session service start failed: {exc}") from exc
                self._report(key, report)
                return report

    def management_mutation(self, action, params, operation):
        if action not in {"checkpoint.create", "session.rollback", "session.rollback_after_runtime_reset"}:
            return operation()
        key = self._key(params)
        with self._session_lock(key):
            current = self._get(key, "plan")
            if action == "checkpoint.create":
                metadata = params.get("metadata")
                if metadata is not None and (not isinstance(metadata, dict) or META in metadata):
                    raise WorkspaceError("invalid checkpoint metadata or reserved Session service key")
                # Core commits the plan in the same index mutation as the snapshot,
                # not in a later write that can be lost on a daemon crash.
                params["metadata"] = {**(metadata or {}), META: current}
                return operation()
            cp = _id("checkpoint", params.get("checkpoint_id"))
            target = next((c for c in self.store.checkpoint_status(*key)["checkpoints"]
                           if c["checkpoint_id"] == cp), None)
            metadata = (target or {}).get("metadata") or {}
            raw = metadata.get(META)
            prior = self._get(key, "report") or {}
            restore_memory = params.get("restore_memory", True)
            if type(restore_memory) is not bool:
                raise WorkspaceError("restore_memory must be a boolean")
            scrub_runtime = params.get("scrub_runtime", True)
            if key in self.fences and prior.get("restore_memory", True) is False:
                if "restore_memory" not in params:
                    raise WorkspaceError("pending service recovery requires an explicit restore_memory policy")
                if not restore_memory and (prior.get("checkpoint_id") != cp
                                           or prior.get("scrub_runtime", True) != scrub_runtime):
                    raise WorkspaceError("preserve retry must match the pending service recovery target and scope")
            elif key in self.fences and not restore_memory:
                raise WorkspaceError("cannot preserve memory across a different unfinished service recovery")
            if current is None and raw is None and key not in self.fences:
                return operation()
            if target is None or META not in metadata or action != "session.rollback":
                raise WorkspaceError("Session service recovery requires a checkpoint with a service plan")
            target_plan = validate_spec(raw) if raw is not None else None
            if params.get("kill_processes") is not True:
                raise WorkspaceError("Session service recovery requires kill_processes=true")
            old_ports = set(prior.get("old_ports_absent", [])) if key in self.fences else set()
            if type(prior.get("port")) is int:
                old_ports.add(prior["port"])
            if target_plan:
                old_ports.discard(target_plan["port"])
            self.owner.key, self.owner.started = key, False
            self.owner.report = {"status": "restoring", "checkpoint_id": cp,
                                 "restore_memory": restore_memory, "scrub_runtime": scrub_runtime,
                                 "old_ports_absent": sorted(old_ports)}
            try:
                result = operation()
                if not self.owner.started or result.get("recovery_checks", {}).get("status") != (
                    "CONSISTENT_WITHIN_SCOPE"
                ):
                    raise WorkspaceError("file/runtime reset verification did not pass")
                self.owner.report = {**self.owner.report, "workspace_verified": True,
                                     "old_service_drained": True}
                self._report(key, self.owner.report)
                if target_plan is None:
                    report = {"status": "stopped", "checkpoint_id": cp, "old_service_drained": True}
                else:
                    ready = self.runtime.start(key, target_plan, old_ports)
                    report = {"status": "ready", "checkpoint_id": cp, "old_service_drained": True,
                              **ready}
                report["restore_memory"] = restore_memory
                report["scrub_runtime"] = scrub_runtime
                self._report(key, report, set_plan=True, plan=target_plan)
                result["service_recovery"] = report
                return result
            except Exception as exc:
                if self.owner.started:
                    self._report(key, {**self.owner.report, "status": "failed",
                                       "reason": str(exc)[:512]})
                    raise WorkspaceError(f"Session service recovery failed; session remains fenced: {exc}") from exc
                raise
            finally:
                self.owner.key, self.owner.started = None, False

    def mutation_started(self, action, params):
        if action != "session.rollback" or getattr(self.owner, "key", None) != self._key(params):
            return
        if not self.owner.started:
            self._report(self.owner.key, self.owner.report)
            self.owner.started = True
            self.runtime.stop(self.owner.key)

    def close(self):
        try:
            for key in list(self.runtime.processes):
                self.runtime.stop(key)
        finally:
            self.db.close()
            self.ownership.close()
