from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Protocol

from quant_runtime.adapters.data.markethub import (
    AdapterStorage,
    MarketHubDataAdapter,
    ResolvedSnapshot,
)
from quant_runtime.adapters.data.markethub.futures_model import CanonicalFuturesDataset
from quant_runtime.adapters.discovery.qlib.capsule import (
    build_discovery_capsule,
    capsule_bytes,
)
from quant_runtime.adapters.formal.nautilus.adapter import NautilusWorkspaceAdapter
from quant_runtime.adapters.formal.nautilus.cost_receipt import verify_cost_receipt
from quant_runtime.adapters.formal.nautilus.reporting_input import REPORTING_INPUT_SCHEMA
from quant_runtime.adapters.interface import (
    DiscoveryAdapterResult,
    DiscoveryRunInput,
    FormalAdapterResult,
    FormalRunInput,
)
from quant_runtime.artifacts import canonical_json, sha256_bytes, sha256_value, write_json
from quant_runtime.capabilities import AdapterRegistry, ExecutionPlan, FormalExecution
from quant_runtime.comparison import compare_results
from quant_runtime.materialization import VerifiedPackageMaterializer
from quant_runtime.package import StrategyPackage
from quant_runtime.registry import production_registry
from quant_runtime.sandbox import SandboxRunner
from quant_runtime.sandbox.oci import production_backend
from quant_runtime.sandbox.outcome import bounded_diagnostics, sandbox_outcome, workspace_run_error
from quant_runtime.sandbox.policy import SandboxPolicyError, SandboxPolicyRegistry
from quant_runtime.sandbox.snapshot import (
    build_snapshot_capsule,
    snapshot_capsule_bytes,
)

WORKER_ID = "quant-runtime/0.2.3"
PROVENANCE_PENDING_SCHEMA = "quant-runtime.role-snapshot-provenance-pending.v1"
PROVENANCE_PENDING_NAME = "role_snapshot_provenance.pending.json"
PROVENANCE_PENDING_ROLE = "role-snapshot-provenance-pending"


class SandboxAttemptFailure(RuntimeError):
    def __init__(self, outcome: Mapping[str, Any]) -> None:
        super().__init__("sandbox attempt failed")
        self.outcome = dict(outcome)


class WorkspaceClientPort(Protocol):
    def get_run(self, run_id: str) -> dict[str, Any]: ...
    def read_artifact(self, artifact_uri: str) -> dict[str, Any]: ...
    def verify_artifact(self, artifact_uri: str) -> dict[str, Any]: ...
    def materialize_artifact(self, artifact_uri: str, destination: Path) -> dict[str, Any]: ...
    def publish_role_snapshot_provenance(self, provenance: Mapping[str, Any]) -> dict[str, Any]: ...
    def publish_record(
        self, record: Mapping[str, Any], *, artifacts: tuple[Mapping[str, Any], ...] = ()
    ) -> dict[str, Any]: ...


class WorkspaceWorkerPort(Protocol):
    def start_attempt(self, run_id: str, *, worker_id: str) -> dict[str, Any]: ...
    def bind_run_identity(self, run_id: str, identity: Mapping[str, Any]) -> dict[str, Any]: ...
    def complete_attempt(
        self,
        run_id: str,
        result: Mapping[str, Any],
        *,
        artifacts: tuple[Mapping[str, Any], ...] = (),
    ) -> dict[str, Any]: ...
    def reject_attempt(
        self,
        run_id: str,
        result: Mapping[str, Any],
        *,
        artifacts: tuple[Mapping[str, Any], ...] = (),
    ) -> dict[str, Any]: ...
    def fail_attempt(self, run_id: str, error: Mapping[str, Any]) -> dict[str, Any]: ...


class RuntimeExecutor:
    """Execute one immutable Workspace request and atomically close its current attempt."""

    def __init__(
        self,
        client: WorkspaceClientPort,
        worker: WorkspaceWorkerPort,
        *,
        registry: AdapterRegistry | None = None,
        data_adapter: MarketHubDataAdapter | None = None,
        worker_id: str = WORKER_ID,
        sandbox_backend: Any | None = None,
        sandbox_policy_registry: SandboxPolicyRegistry | None = None,
    ) -> None:
        self.client = client
        self.worker = worker
        self.registry = registry or production_registry()
        self.data_adapter = data_adapter or MarketHubDataAdapter()
        self.worker_id = worker_id
        self.sandbox_backend = sandbox_backend
        self.sandbox_policy_registry = sandbox_policy_registry or SandboxPolicyRegistry()
        self.package_materializer = VerifiedPackageMaterializer(client)
        # A terminal Workspace transition and typed publication are separate public
        # calls. Keep only this executor's just-completed v6 runs eligible for a
        # same-process publication retry; pre-existing completed runs are never
        # backfilled.
        self._pending_v6_provenance: dict[str, tuple[dict[str, Any], StrategyPackage]] = {}

    def execute(self, request_id: str) -> dict[str, Any]:
        run = self.client.get_run(request_id)
        if run["run_id"] != request_id:
            raise ValueError("Workspace returned a different canonical request identity")
        if run["status"] == "completed":
            pending = self._pending_v6_provenance.get(request_id)
            if pending is not None:
                request, package = pending
                self._publish_role_snapshot_provenance(
                    run=run,
                    request=request,
                    package=package,
                )
                self._pending_v6_provenance.pop(request_id, None)
                return self.client.get_run(request_id)
            durable = self._read_durable_v6_provenance(run)
            if durable is not None:
                request, package_hash = durable
                self._publish_role_snapshot_provenance(
                    run=run,
                    request=request,
                    package_hash=package_hash,
                )
                return self.client.get_run(request_id)
            return run
        if run["status"] in {"rejected", "failed", "running"}:
            return run

        started = self.worker.start_attempt(request_id, worker_id=self.worker_id)
        attempt_id = str(started["current_attempt_id"])
        try:
            with TemporaryDirectory(prefix=f"quant-runtime-{attempt_id}-") as temporary:
                root = Path(temporary)
                run = self.client.get_run(request_id)
                package = self.package_materializer.materialize(run["package"], root / "package")
                request = _object(run, "request")
                if _object(request, "strategy_package") != package.package_ref:
                    raise ValueError("hydrated package differs from the immutable run request")
                parameters = _object(request, "parameters")
                execution = _object(request, "execution")
                snapshot_manifest = _object(request, "market_snapshot")
                plan = self.registry.resolve_plan(
                    execution,
                    required=package.requirements,
                    discovery_policy=package.discovery_policy,
                    discovery_implementations=package.implementations("discovery"),
                    formal_implementations=package.implementations("formal"),
                )
                storage = AdapterStorage.create(root / "adapter-state")
                snapshot = self.data_adapter.open_snapshot(
                    snapshot_manifest,
                    storage,
                    materialize_artifact=self._materialize_workspace_artifact,
                )
                package.require_signal_series(snapshot.adjustment)
                identity = self._identity(
                    run,
                    request=request,
                    package=package,
                    parameters=parameters,
                    snapshot=snapshot,
                    plan=plan,
                )
                self.worker.bind_run_identity(request_id, identity)
                result, artifact_specs = self._run_plan(
                    request_id=request_id,
                    attempt_id=attempt_id,
                    package=package,
                    parameters=parameters,
                    snapshot=snapshot,
                    plan=plan,
                    output=root / "output",
                    storage=storage,
                    request_hash=str(run["request_hash"]),
                    identity=identity,
                    package_record=_object(run, "package"),
                    request=request,
                )
                if result["outcome"] == "rejected":
                    return self.worker.reject_attempt(
                        request_id,
                        result,
                        artifacts=artifact_specs,
                    )
                completed = self.worker.complete_attempt(
                    request_id,
                    result,
                    artifacts=artifact_specs,
                )
                if request.get("schema") == "quant-research.workspace-run-request.v6":
                    # The Workspace publisher requires a terminal completed run.  The
                    # v6 cost-receipt guard above runs before completion; this call then
                    # publishes the typed marker from the immutable submitted request.
                    self._pending_v6_provenance[request_id] = (dict(request), package)
                    self._publish_role_snapshot_provenance(
                        run=self.client.get_run(request_id),
                        request=request,
                        package=package,
                    )
                    self._pending_v6_provenance.pop(request_id, None)
                return completed
        except SandboxAttemptFailure as exc:
            return self.worker.fail_attempt(request_id, workspace_run_error(exc.outcome))
        except Exception as exc:
            current = self.client.get_run(request_id)
            if current["status"] in {"completed", "rejected"}:
                raise RuntimeError(
                    "runtime terminal result was stored but its public marker "
                    "could not be published"
                ) from exc
            return self.worker.fail_attempt(
                request_id,
                {
                    "schema": "quant-research.run-error.v1",
                    "code": "runtime_execution_failed",
                    "message": str(exc),
                    "retryable": _retryable(exc),
                    "details": {
                        "attempt_id": attempt_id,
                        "exception_type": type(exc).__name__,
                        "request_id": request_id,
                    },
                },
            )

    def _materialize_workspace_artifact(self, uri: str, destination: Path) -> Path:
        self.client.verify_artifact(uri)
        value = self.client.materialize_artifact(uri, destination)
        return Path(str(value["path"]))

    def _runtime_identity(self, request: Mapping[str, Any]) -> dict[str, str]:
        if request.get("schema") in {
            "quant-research.workspace-run-request.v4",
            "quant-research.workspace-run-request.v5",
            "quant-research.workspace-run-request.v6",
        }:
            profile = _object(request, "sandbox_profile")
            dependency = _object(profile, "dependency_environment")
            image_identity = dependency.get("identity")
            lock_identity = dependency.get("lock_identity")
            if isinstance(image_identity, str) and isinstance(lock_identity, str):
                return {
                    "image_identity": image_identity,
                    "lock_identity": lock_identity,
                }
            if not self._sandbox_backend_is_production():
                return self._legacy_runtime_identity()
            raise ValueError("sandbox dependency environment lacks image and lock identity")
        return self._legacy_runtime_identity()

    def _legacy_runtime_identity(self) -> dict[str, str]:
        return {
            "image_identity": "sha256:" + sha256_value({"worker_id": self.worker_id}),
            "lock_identity": "sha256:"
            + sha256_value({"worker_id": self.worker_id, "runtime": WORKER_ID}),
        }

    def _sandbox_backend_is_production(self) -> bool:
        backend = self.sandbox_backend
        if backend is None:
            return True
        return bool(getattr(backend, "production", True))

    def _identity(
        self,
        run: dict[str, Any],
        *,
        request: dict[str, Any],
        package: StrategyPackage,
        parameters: dict[str, Any],
        snapshot: ResolvedSnapshot,
        plan: ExecutionPlan,
    ) -> dict[str, Any]:
        formal = [
            {
                "formal_id": item.formal_id,
                "adapter": self.registry.profile("formal", item.adapter).identity(),
                "config_hash": sha256_value(item.config),
                "read_semantics": _read_semantics(item),
            }
            for item in plan.formal
        ]
        discovery = (
            {
                "adapter": self.registry.profile(
                    "discovery", str(plan.discovery_adapter)
                ).identity(),
                "config_hash": sha256_value(plan.discovery_config),
            }
            if plan.discovery_adapter is not None
            else None
        )
        identity = {
            "schema": "quant-runtime.identity.v2",
            "request_id": run["run_id"],
            "request_hash": run["request_hash"],
            "runtime": self._runtime_identity(request),
            "strategy_package": package.package_ref,
            "parameters_hash": package.parameters_hash(parameters),
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_mode": snapshot.mode,
            "snapshot_source": snapshot.manifest["source"],
            "snapshot_query": snapshot.manifest["query"],
            "topology": plan.topology,
            "discovery": discovery,
            "formal": formal,
            "data_adapter": {
                "adapter": self.data_adapter.name,
                "adapter_version": snapshot.manifest["source"]["adapter_version"],
            },
        }
        if request.get("schema") in {
            "quant-research.workspace-run-request.v4",
            "quant-research.workspace-run-request.v5",
            "quant-research.workspace-run-request.v6",
        }:
            profile = _object(request, "sandbox_profile")
            conformance = _object(request, "behavioral_conformance")
            identity.update(
                {
                    "schema": "quant-runtime.identity.v3",
                    "sandbox_profile": profile,
                    "sandbox_profile_hash": sha256_value(profile),
                    "behavioral_conformance": conformance,
                    "requested_phases": [
                        *(["discovery"] if plan.discovery_adapter is not None else []),
                        *(f"formal.{item.formal_id}" for item in plan.formal),
                    ],
                    "backend_implementation": _object(profile, "containment").get(
                        "implementation", "unspecified"
                    ),
                    "dependency_environment": _object(profile, "dependency_environment"),
                }
            )
        return identity

    def _run_plan(
        self,
        *,
        request_id: str,
        attempt_id: str,
        package: StrategyPackage,
        parameters: dict[str, Any],
        snapshot: ResolvedSnapshot,
        plan: ExecutionPlan,
        output: Path,
        storage: AdapterStorage,
        request_hash: str,
        identity: dict[str, Any],
        package_record: dict[str, Any],
        request: dict[str, Any],
    ) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
        output.mkdir(parents=True, exist_ok=True)
        discovery_result = None
        discovery_outcome = None
        sandbox_outcomes: dict[str, dict[str, Any]] = {}
        sandboxed = request.get("schema") in {
            "quant-research.workspace-run-request.v4",
            "quant-research.workspace-run-request.v5",
            "quant-research.workspace-run-request.v6",
        }
        profile = _object(request, "sandbox_profile") if sandboxed else None
        try:
            policy = (
                self.sandbox_policy_registry.resolve(package_record, profile or {})
                if sandboxed
                else None
            )
        except SandboxPolicyError:
            raise SandboxAttemptFailure(_policy_rejection_outcome(profile or {})) from None
        if plan.discovery_adapter is not None:
            if sandboxed and policy is not None and policy.execution_mode == "isolated":
                discovery_result, discovery_outcome = self._run_sandbox_discovery(
                    package_record=package_record,
                    package=package,
                    profile=_object(request, "sandbox_profile"),
                    conformance=request.get("behavioral_conformance"),
                    request_schema=str(request["schema"]),
                    request_hash=request_hash,
                    parameters=parameters,
                    snapshot=snapshot,
                    output=output / "discovery" / plan.discovery_adapter,
                    config=plan.discovery_config,
                )
                sandbox_outcomes["discovery"] = discovery_outcome
            else:
                adapter = self.registry.create("discovery", plan.discovery_adapter)
                discovery_result = adapter.run(
                    DiscoveryRunInput(
                        package=package,
                        parameters=parameters,
                        snapshot=snapshot,
                        output=output / "discovery" / plan.discovery_adapter,
                        config=plan.discovery_config,
                    )
                )

        strategy_rejected = (
            discovery_outcome is not None
            and discovery_outcome["classification"] == "strategy_rejection"
        )

        formal_results: tuple[FormalAdapterResult, ...] = ()
        formal_rejected = False
        if not strategy_rejected:
            collected: list[FormalAdapterResult] = []
            for item in plan.formal:
                if sandboxed and policy is not None and policy.execution_mode == "isolated":
                    formal_result, formal_outcome = self._run_sandbox_formal(
                        package_record=package_record,
                        package=package,
                        profile=_object(request, "sandbox_profile"),
                        conformance=request.get("behavioral_conformance"),
                        request_schema=str(request["schema"]),
                        request_hash=request_hash,
                        parameters=parameters,
                        snapshot=snapshot,
                        output=output / "formal" / item.formal_id,
                        execution=item,
                        runtime_identity=identity["runtime"],
                    )
                    sandbox_outcomes[f"formal.{item.formal_id}"] = formal_outcome
                    if formal_outcome["classification"] == "strategy_rejection":
                        formal_rejected = True
                        break
                    if formal_result is not None:
                        collected.append(formal_result)
                else:
                    collected.append(
                        self._run_formal(
                            request_id,
                            execution=item,
                            package=package,
                            parameters=parameters,
                            snapshot=snapshot,
                            output=output / "formal" / item.formal_id,
                            storage=storage,
                            request_hash=request_hash,
                            runtime_identity=identity["runtime"],
                            request_schema=request.get("schema"),
                        )
                    )
            formal_results = tuple(collected)
        comparison = (
            None
            if strategy_rejected or formal_rejected
            else compare_results(plan.topology, formal_results, agreement=plan.agreement)
        )
        rejected = (
            strategy_rejected
            or formal_rejected
            or (comparison is not None and comparison.get("status") == "rejected")
        )
        result: dict[str, Any] = {
            "schema": "quant-research.result.v4"
            if sandbox_outcomes
            else "quant-research.result.v2",
            "outcome": "rejected" if rejected else "completed",
            "summary": {
                "request_id": request_id,
                "attempt_id": attempt_id,
                "topology": plan.topology,
                "snapshot_id": snapshot.snapshot_id,
                "formal_execution_count": len(formal_results),
                "status": "rejected" if rejected else "completed",
            },
            "formal": {item.formal_id: _formal_result_contract(item) for item in formal_results},
        }
        cost_receipts = {
            item.formal_id: item.cost_receipt
            for item in formal_results
            if item.cost_receipt is not None
        }
        if discovery_result is not None:
            result["discovery"] = {
                "adapter": discovery_result.backend_id,
                "metrics": discovery_result.metrics,
            }
        if sandbox_outcomes:
            result["sandbox"] = next(reversed(sandbox_outcomes.values()))
            result["sandbox_phases"] = sandbox_outcomes
        if comparison is not None:
            result["comparison"] = comparison
        if rejected:
            result["reason"] = (
                "strategy rejected Qlib discovery"
                if strategy_rejected
                else (
                    "strategy rejected Nautilus formal execution"
                    if formal_rejected
                    else "agreement gate rejected the formal executions"
                )
            )

        if (
            result["outcome"] == "completed"
            and request.get("schema") == "quant-research.workspace-run-request.v6"
        ):
            if not isinstance(snapshot.dataset, CanonicalFuturesDataset):
                formal_results = self._verify_v6_cost_receipts(
                    formal_results,
                    plan=plan,
                    package_hash=package.package_hash,
                    request_hash=request_hash,
                    runtime_identity=identity["runtime"],
                )
                result["formal"] = {
                    item.formal_id: _formal_result_contract(item) for item in formal_results
                }
                cost_receipts = {
                    item.formal_id: item.cost_receipt
                    for item in formal_results
                    if item.cost_receipt is not None
                }
            provenance = self._build_role_snapshot_provenance(
                run_id=request_id,
                request_hash=request_hash,
                request=request,
                package_hash=package.package_hash,
            )
            write_json(
                output / PROVENANCE_PENDING_NAME,
                {"schema": PROVENANCE_PENDING_SCHEMA, "provenance": provenance},
            )

        _write_native_evidence_indexes(output)
        manifest = {
            "schema": "quant-research.run-manifest.v2",
            "run_id": request_id,
            "attempt_id": attempt_id,
            "request_hash": request_hash,
            "status": result["outcome"],
            "result": result,
            "artifacts": [],
            "runtime_identity": identity,
        }
        if cost_receipts:
            manifest["cost_receipts"] = cost_receipts
        write_json(output / "runtime_manifest.json", manifest)
        specs = tuple(
            _artifact_spec(path, output) for path in sorted(output.rglob("*")) if path.is_file()
        )
        return result, specs

    def _publish_role_snapshot_provenance(
        self,
        *,
        run: Mapping[str, Any],
        request: Mapping[str, Any],
        package: StrategyPackage | None = None,
        package_hash: str | None = None,
    ) -> dict[str, Any]:
        """Publish the typed v6 role-to-snapshot marker exactly once per run.

        Workspace owns validation and idempotency.  Runtime only constructs the
        canonical payload from the immutable submitted request and never attempts
        to backfill an already completed or older-schema run.
        """
        request_hash = run.get("request_hash")
        run_id = run.get("run_id")
        if not isinstance(request_hash, str) or not request_hash:
            raise ValueError("version 6 run lacks immutable request hash")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("version 6 run lacks canonical run id")
        declared_package = request.get("strategy_package")
        if declared_package is None and package is not None:
            # Older in-memory test doubles did not carry the immutable package
            # reference.  Production v6 requests always do, so this fallback is
            # limited to the caller-supplied hydrated package and is never used
            # by durable restart recovery.
            declared_package_hash = package.package_hash
        else:
            if not isinstance(declared_package, Mapping):
                raise ValueError("version 6 request lacks strategy package reference")
            declared_package_hash = declared_package.get("package_hash")
            if not isinstance(declared_package_hash, str) or not declared_package_hash:
                raise ValueError("version 6 request lacks strategy package hash")
        if package is not None:
            if package_hash is not None and package.package_hash != package_hash:
                raise ValueError("version 6 package hash arguments disagree")
            package_hash = package.package_hash
        if package_hash is not None and package_hash != declared_package_hash:
            raise ValueError("version 6 package hash differs from submitted request")
        provenance = self._build_role_snapshot_provenance(
            run_id=run_id,
            request_hash=request_hash,
            request=request,
            package_hash=declared_package_hash,
        )
        return self.client.publish_role_snapshot_provenance(provenance)

    @staticmethod
    def _build_role_snapshot_provenance(
        *,
        run_id: str,
        request_hash: str,
        request: Mapping[str, Any],
        package_hash: str,
    ) -> dict[str, Any]:
        binding = request.get("role_snapshot_binding")
        if not isinstance(binding, Mapping):
            raise ValueError("version 6 request lacks role snapshot binding")
        provenance = {
            "schema": "quant-research.role-snapshot-provenance.v1",
            "run_id": run_id,
            "request_id": "req_" + request_hash[:32],
            "request_hash": request_hash,
            "package_hash": package_hash,
            "binding": dict(binding),
        }
        provenance["canonical_hash"] = sha256_value(provenance)
        return provenance

    def _read_durable_v6_provenance(
        self, run: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str] | None:
        request = run.get("request")
        if not isinstance(request, Mapping):
            return None
        if request.get("schema") != "quant-research.workspace-run-request.v6":
            return None
        result = run.get("result")
        if not isinstance(result, Mapping):
            return None
        artifacts = result.get("artifacts")
        if not isinstance(artifacts, list):
            return None
        matches = [
            item
            for item in artifacts
            if isinstance(item, Mapping)
            and item.get("name") == PROVENANCE_PENDING_NAME
            and item.get("logical_role") == PROVENANCE_PENDING_ROLE
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("version 6 provenance pending artifact is duplicated")
        artifact = dict(matches[0])
        uri = artifact.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ValueError("version 6 provenance pending artifact lacks a URI")
        readback = self.client.read_artifact(uri)
        if readback.get("artifact") != artifact or readback.get("encoding") != "base64":
            raise ValueError("version 6 provenance pending artifact readback mismatch")
        content = readback.get("content")
        if not isinstance(content, str):
            raise ValueError("version 6 provenance pending artifact content is invalid")
        try:
            raw = base64.b64decode(content, validate=True)
            pending = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("version 6 provenance pending artifact is invalid") from exc
        if sha256_bytes(raw) != artifact.get("sha256"):
            raise ValueError("version 6 provenance pending artifact hash mismatch")
        if canonical_json(pending) + b"\n" != raw:
            raise ValueError("version 6 provenance pending artifact is not canonical")
        if (
            not isinstance(pending, Mapping)
            or set(pending) != {"schema", "provenance"}
            or pending.get("schema") != PROVENANCE_PENDING_SCHEMA
            or not isinstance(pending.get("provenance"), Mapping)
        ):
            raise ValueError("version 6 provenance pending artifact shape is invalid")
        run_id = run.get("run_id")
        request_hash = run.get("request_hash")
        package_ref = request.get("strategy_package")
        if not isinstance(run_id, str) or not isinstance(request_hash, str):
            raise ValueError("version 6 completed run lacks immutable identity")
        if (
            not isinstance(package_ref, Mapping)
            or not isinstance(package_ref.get("package_hash"), str)
            or not package_ref.get("package_hash")
        ):
            raise ValueError("version 6 request lacks strategy package hash")
        expected = self._build_role_snapshot_provenance(
            run_id=run_id,
            request_hash=request_hash,
            request=request,
            package_hash=str(package_ref["package_hash"]),
        )
        if dict(pending["provenance"]) != expected:
            raise ValueError("version 6 provenance pending artifact binding mismatch")
        return dict(request), str(package_ref["package_hash"])

    @staticmethod
    def _verify_v6_cost_receipts(
        formal_results: tuple[FormalAdapterResult, ...],
        *,
        plan: ExecutionPlan,
        package_hash: str,
        request_hash: str,
        runtime_identity: Mapping[str, Any],
    ) -> tuple[FormalAdapterResult, ...]:
        """Require a verified effective-cost receipt for every v6 formal phase."""
        expected_ids = tuple(item.formal_id for item in plan.formal)
        actual_ids = tuple(item.formal_id for item in formal_results)
        if actual_ids != expected_ids:
            raise ValueError("version 6 completed result lacks a formal phase result")
        verified: list[FormalAdapterResult] = []
        for item in formal_results:
            if not isinstance(item.cost_receipt, Mapping):
                raise ValueError(f"version 6 formal phase {item.formal_id!r} lacks a cost receipt")
            receipt = verify_cost_receipt(
                item.cost_receipt,
                request_hash=request_hash,
                package_hash=package_hash,
                formal_phase_id=item.formal_id,
                runtime_image_identity=str(runtime_identity.get("image_identity", "")),
                runtime_lock_identity=str(runtime_identity.get("lock_identity", "")),
            )
            verified.append(replace(item, cost_receipt=receipt))
        return tuple(verified)

    def _run_sandbox_discovery(
        self,
        *,
        package_record: dict[str, Any],
        package: StrategyPackage,
        profile: dict[str, Any],
        conformance: Any,
        request_schema: str,
        request_hash: str,
        parameters: dict[str, Any],
        snapshot: ResolvedSnapshot,
        output: Path,
        config: dict[str, Any],
    ) -> tuple[DiscoveryAdapterResult | None, dict[str, Any]]:
        capsule = build_discovery_capsule(snapshot)
        input_identity = sandbox_input_identity(
            request_schema=request_schema,
            request_hash=request_hash,
            package=package,
            profile=profile,
            conformance=conformance,
            parameters=parameters,
            snapshot=snapshot,
            capsule_id=str(capsule["capsule_id"]),
            phase="discovery",
            phase_id="qlib",
            config=config,
        )
        publication = self.client.publish_record(
            sandbox_input_publication(input_identity),
            artifacts=(
                {
                    "source": capsule_bytes(capsule),
                    "media_type": "application/json",
                    "logical_role": "sandbox-input",
                    "name": "discovery-capsule.json",
                },
                {
                    "source": canonical_json(parameters),
                    "media_type": "application/json",
                    "logical_role": "sandbox-input",
                    "name": "parameters.json",
                },
            ),
        )
        inputs = {item["name"]: item for item in publication["artifacts"]}
        runner = SandboxRunner(
            self.client,
            backend=self.sandbox_backend or production_backend(),
            policy_registry=self.sandbox_policy_registry,
        )
        value = runner.invoke(
            package_record=package_record,
            profile=profile,
            phase="discovery",
            parameters=parameters,
            input_artifacts=inputs,
            phase_config={
                "adapter": "qlib",
                "config": config,
                "entrypoint": package.resolve_entrypoint("discovery", "qlib"),
                "snapshot_id": snapshot.snapshot_id,
            },
            output_destination=output,
        )
        outcome = _object(value, "sandbox")
        if value["classification"] == "strategy_rejection":
            return None, outcome
        if value["classification"] != "success":
            raise SandboxAttemptFailure(outcome)
        payload = _object(value, "payload")
        metrics = _object(payload, "metrics")
        return (
            DiscoveryAdapterResult(
                backend_id=str(payload["backend_id"]),
                adapter_version=str(payload["adapter_version"]),
                engine_version=str(payload["engine_version"]),
                artifact_hash=str(payload["artifact_hash"]),
                metrics=metrics,
                evidence=tuple(payload.get("evidence", ())),
            ),
            outcome,
        )

    def _run_sandbox_formal(
        self,
        *,
        package_record: dict[str, Any],
        package: StrategyPackage,
        profile: dict[str, Any],
        conformance: Any,
        request_schema: str,
        request_hash: str,
        parameters: dict[str, Any],
        snapshot: ResolvedSnapshot,
        output: Path,
        execution: FormalExecution,
        runtime_identity: Mapping[str, Any],
    ) -> tuple[FormalAdapterResult | None, dict[str, Any]]:
        if execution.adapter != "nautilus":
            raise ValueError("sandbox formal execution requires the registered Nautilus adapter")
        capsule = build_snapshot_capsule(snapshot)
        input_identity = sandbox_input_identity(
            request_schema=request_schema,
            request_hash=request_hash,
            package=package,
            profile=profile,
            conformance=conformance,
            parameters=parameters,
            snapshot=snapshot,
            capsule_id=str(capsule["capsule_id"]),
            phase="formal",
            phase_id=execution.formal_id,
            config=execution.config,
        )
        publication = self.client.publish_record(
            sandbox_input_publication(input_identity),
            artifacts=(
                {
                    "source": snapshot_capsule_bytes(capsule),
                    "media_type": "application/json",
                    "logical_role": "sandbox-input",
                    "name": "snapshot-capsule.json",
                },
                {
                    "source": canonical_json(parameters),
                    "media_type": "application/json",
                    "logical_role": "sandbox-input",
                    "name": "parameters.json",
                },
            ),
        )
        inputs = {item["name"]: item for item in publication["artifacts"]}
        semantics = _read_semantics(execution)
        runner = SandboxRunner(
            self.client,
            backend=self.sandbox_backend or production_backend(),
            policy_registry=self.sandbox_policy_registry,
        )
        value = runner.invoke(
            package_record=package_record,
            profile=profile,
            phase="formal",
            parameters=parameters,
            input_artifacts=inputs,
            phase_config={
                "adapter": "nautilus",
                "formal_id": execution.formal_id,
                "config": execution.config,
                "entrypoint": package.resolve_entrypoint("formal", "nautilus"),
                "snapshot_id": snapshot.snapshot_id,
                "cache_policy": semantics["local_cache"],
                "request_hash": request_hash,
                "package_hash": package.package_hash,
                "runtime_identity": dict(runtime_identity),
            },
            output_destination=output,
        )
        outcome = _object(value, "sandbox")
        if value["classification"] == "strategy_rejection":
            return None, outcome
        if value["classification"] != "success":
            raise SandboxAttemptFailure(outcome)
        payload = _object(value, "payload")
        cost_receipt = payload.get("cost_receipt")
        if self._sandbox_backend_is_production() and not isinstance(
            snapshot.dataset, CanonicalFuturesDataset
        ):
            if not isinstance(cost_receipt, Mapping):
                raise ValueError("successful Nautilus equity execution lacks a cost receipt")
            cost_receipt = verify_cost_receipt(
                cost_receipt,
                request_hash=request_hash,
                package_hash=package.package_hash,
                formal_phase_id=execution.formal_id,
                runtime_image_identity=str(runtime_identity.get("image_identity", "")),
                runtime_lock_identity=str(runtime_identity.get("lock_identity", "")),
            )
        return (
            FormalAdapterResult(
                formal_id=str(payload["formal_id"]),
                backend_id=str(payload["backend_id"]),
                adapter_version=str(payload["adapter_version"]),
                engine_version=str(payload["engine_version"]),
                status=str(payload["status"]),
                metrics=_object(payload, "metrics"),
                positions=tuple(payload.get("positions", ())),
                fills=tuple(payload.get("fills", ())),
                account_curve=tuple(payload.get("account_curve", ())),
                native_evidence=tuple(payload.get("native_evidence", ())),
                cost_receipt=cost_receipt if isinstance(cost_receipt, dict) else None,
            ),
            outcome,
        )

    def _run_formal(
        self,
        request_id: str,
        *,
        execution: FormalExecution,
        package: StrategyPackage,
        parameters: dict[str, Any],
        snapshot: ResolvedSnapshot,
        output: Path,
        storage: AdapterStorage,
        request_hash: str,
        runtime_identity: Mapping[str, Any],
        request_schema: str | None,
    ) -> FormalAdapterResult:
        adapter = self.registry.create("formal", execution.adapter)
        semantics = _read_semantics(execution)
        with self.data_adapter.cache(
            policy=str(semantics["local_cache"]),
            snapshot=snapshot,
            layout=storage,
            consumer=execution.formal_id,
            run_id=request_id,
            evidence_root=output,
        ) as cache:
            result = adapter.run(
                FormalRunInput(
                    package=package,
                    parameters=parameters,
                    snapshot=snapshot,
                    output=output,
                    config=execution.config,
                    cache_path=cache.path,
                    cache_policy=cache.policy,
                    cache_transform_version=cache.transform_version,
                    request_hash=request_hash,
                    runtime_identity=dict(runtime_identity),
                    request_schema=request_schema,
                ),
                formal_id=execution.formal_id,
            )
        if isinstance(adapter, NautilusWorkspaceAdapter) and not isinstance(
            snapshot.dataset, CanonicalFuturesDataset
        ):
            if not isinstance(result.cost_receipt, Mapping):
                raise ValueError("successful Nautilus equity execution lacks a cost receipt")
            result = replace(
                result,
                cost_receipt=verify_cost_receipt(
                    result.cost_receipt,
                    request_hash=request_hash,
                    package_hash=package.package_hash,
                    formal_phase_id=execution.formal_id,
                    runtime_image_identity=str(runtime_identity.get("image_identity", "")),
                    runtime_lock_identity=str(runtime_identity.get("lock_identity", "")),
                ),
            )
        return result


def _formal_result_contract(value: FormalAdapterResult) -> dict[str, Any]:
    # Result v2/v4 are Workspace-owned schemas; the receipt is published in the
    # runtime manifest artifact because those contracts do not expose receipt fields.
    return {"adapter": value.backend_id, "metrics": value.metrics}


def _object(value: Mapping[str, Any], name: str) -> dict[str, Any]:
    item = value.get(name)
    if not isinstance(item, Mapping):
        raise ValueError(f"{name} must be an object")
    return dict(item)


def sandbox_input_identity(
    *,
    request_schema: str,
    request_hash: str,
    package: StrategyPackage,
    profile: Mapping[str, Any],
    conformance: Any,
    parameters: Mapping[str, Any],
    snapshot: ResolvedSnapshot,
    capsule_id: str,
    phase: str,
    phase_id: str,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Derive the immutable identity for one sandbox input publication.

    Every value that can change the sealed execution is represented here. In particular,
    ``resolved_at`` belongs to the frozen Workspace request and must be part of the
    identity because it is also the publication timestamp; omitting it would make a
    changed retry collide with an older immutable publication.
    """
    conformance_value = dict(conformance) if isinstance(conformance, Mapping) else None
    profile_value = dict(profile)
    package_ref = dict(package.package_ref)
    oci_receipt = {
        "containment": profile_value.get("containment"),
        "dependency_environment": profile_value.get("dependency_environment"),
    }
    resolved_at = snapshot.manifest.get("resolved_at")
    if not isinstance(resolved_at, str) or not resolved_at:
        raise ValueError("sandbox snapshot lacks a stable resolved_at identity")
    return {
        "schema": "quant-runtime.sandbox-input-identity.v2",
        "request_schema": request_schema,
        "request_hash": request_hash,
        "strategy_package": package_ref,
        "package_manifest_hash": sha256_value(package.manifest),
        "sandbox_profile": profile_value,
        "sandbox_profile_hash": sha256_value(profile_value),
        "oci_receipt_hash": sha256_value(oci_receipt),
        "behavioral_conformance_hash": (
            sha256_value(conformance_value) if conformance_value is not None else None
        ),
        "parameters_hash": sha256_value(dict(parameters)),
        "snapshot_id": snapshot.snapshot_id,
        "snapshot_capsule_id": capsule_id,
        "resolved_at": resolved_at,
        "phase": phase,
        "phase_id": phase_id,
        "config_hash": sha256_value(dict(config)),
    }


def sandbox_input_publication(identity: Mapping[str, Any]) -> dict[str, Any]:
    """Build the public immutable input record from its canonical identity."""
    value = dict(identity)
    return {
        "record_id": "sandbox-input-v2." + sha256_value(value),
        "record_type": "quant-runtime.sandbox-input.v1",
        "created_at": value["resolved_at"],
        "payload": {
            "schema": "quant-runtime.sandbox-input.v1",
            "identity_schema": value["schema"],
            "request_schema": value["request_schema"],
            "request_hash": value["request_hash"],
            "strategy_package": value["strategy_package"],
            "package_manifest_hash": value["package_manifest_hash"],
            "sandbox_profile_hash": value["sandbox_profile_hash"],
            "oci_receipt_hash": value["oci_receipt_hash"],
            "behavioral_conformance_hash": value["behavioral_conformance_hash"],
            "parameters_hash": value["parameters_hash"],
            "snapshot_id": value["snapshot_id"],
            "snapshot_capsule_id": value["snapshot_capsule_id"],
            "resolved_at": value["resolved_at"],
            "phase": value["phase"],
            "phase_id": value["phase_id"],
            "config_hash": value["config_hash"],
        },
    }


def _policy_rejection_outcome(profile: Mapping[str, Any]) -> dict[str, Any]:
    limits = profile.get("limits", {})
    bounded_limits = {
        "stdout_bytes": int(limits.get("stdout_bytes", 0)) if isinstance(limits, Mapping) else 0,
        "stderr_bytes": int(limits.get("stderr_bytes", 0)) if isinstance(limits, Mapping) else 0,
        "artifacts": int(limits.get("artifacts", 0)) if isinstance(limits, Mapping) else 0,
    }
    proof = {
        "backend_id": "quant-runtime-policy-registry",
        "mechanism_version": "quant-runtime.sandbox-policy.v1",
        "proof_id": "sha256:" + sha256_value({"profile": dict(profile), "launched": False}),
        "candidate_terminated": True,
        "descendants_terminated": True,
        "running_processes": 0,
    }
    diagnostics = bounded_diagnostics(
        limits=bounded_limits,
        stdout_bytes=0,
        stderr_bytes=0,
        artifact_count=0,
        artifact_bytes=0,
        artifacts_accepted=0,
        terminal_proof=proof,
    )
    return sandbox_outcome(
        "policy_rejection",
        diagnostics=diagnostics,
        payload={"code": "sandbox_policy_rejected", "launched": False},
    )


def _read_semantics(execution: FormalExecution) -> dict[str, Any]:
    raw = execution.config.get("market_data", {})
    if not isinstance(raw, Mapping):
        raise ValueError("formal config market_data must be an object")
    local_cache = str(raw.get("local_cache", "none"))
    if local_cache == "persistent":
        raise ValueError(
            "persistent cache requires a Strategy Workspace ArtifactRef and is not supported"
        )
    if local_cache not in {"none", "ephemeral"}:
        raise ValueError("formal market_data.local_cache is invalid")
    return {
        "local_cache": local_cache,
        "method": "non_authoritative_cache" if local_cache != "none" else "snapshot_native",
    }


def _artifact_spec(path: Path, root: Path) -> dict[str, Any]:
    relative = path.relative_to(root).as_posix()
    if relative == "runtime_manifest.json":
        role = "runtime-manifest"
        record_schema = "quant-research.run-manifest.v2"
    elif relative == PROVENANCE_PENDING_NAME:
        role = PROVENANCE_PENDING_ROLE
        record_schema = PROVENANCE_PENDING_SCHEMA
    elif relative.startswith("discovery/"):
        role = "discovery-evidence"
        record_schema = None
    elif relative.startswith("formal/"):
        role = "engine-native-evidence"
        record_schema = (
            REPORTING_INPUT_SCHEMA if relative.endswith("/native_statistics.json") else None
        )
    else:
        role = "runtime-evidence"
        record_schema = None
    return {
        "source": path,
        "logical_role": role,
        "record_schema": record_schema,
        "name": relative,
    }


def _write_native_evidence_indexes(output: Path) -> None:
    formal_root = output / "formal"
    if not formal_root.is_dir():
        return
    for execution in sorted(path for path in formal_root.iterdir() if path.is_dir()):
        files = sorted(
            path
            for path in execution.rglob("*")
            if path.is_file() and path.name != "evidence_index.json"
        )
        write_json(
            execution / "evidence_index.json",
            {
                "schema": "quant-runtime.native-evidence-index.v1",
                "formal_id": execution.name,
                "files": [
                    {
                        "path": path.relative_to(execution).as_posix(),
                        "sha256": sha256_bytes(path.read_bytes()),
                        "bytes": path.stat().st_size,
                    }
                    for path in files
                ],
            },
        )


def _retryable(exc: Exception) -> bool:
    return isinstance(exc, ConnectionError | TimeoutError | OSError) and not isinstance(
        exc, FileNotFoundError | PermissionError
    )
