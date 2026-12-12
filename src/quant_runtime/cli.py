from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

from strategy_workspace import WorkspaceClient, WorkspaceWorker

from quant_runtime import __version__
from quant_runtime.artifacts import sha256_value
from quant_runtime.benchmark import BenchmarkExecutionService
from quant_runtime.candidate_discovery import (
    CandidateDiscoveryBeijingExcluded,
    CandidateDiscoveryService,
    check_candidate_discovery_input,
)
from quant_runtime.conformance import RuntimeConformance
from quant_runtime.execution_capabilities import run_execution_preflight
from quant_runtime.executor import RuntimeExecutor
from quant_runtime.preflight import (
    RuntimePreflight,
    validate_frozen_preflight,
    validate_frozen_transport,
)
from quant_runtime.sandbox.oci import OciSandboxBackend, OciSandboxConfig, production_backend
from quant_runtime.transport import read_transport_json, validate_binding

DEFAULT_WORKSPACE = Path(r"D:\WILL\STOCK\QuantResearch\runtime\workspace")


class CliUsageError(ValueError):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise CliUsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(prog="quant-runtime")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("capabilities", help="print immutable CLI transport capabilities")

    discovery = commands.add_parser(
        "candidate-discovery", help="execute one closed declarative Factor or Model discovery plan"
    )
    discovery.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    discovery.add_argument("--request", type=Path, required=True)
    discovery.add_argument(
        "--check-input", action="store_true", help="check pinned CSV bytes without computing"
    )
    discovery.add_argument("--input-artifact", type=Path, help="CSV file for --check-input")

    preflight = commands.add_parser(
        "preflight", help="validate and freeze a draft request without submitting a Workspace run"
    )
    preflight.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    preflight.add_argument("--request", type=Path, required=True)

    execution_preflight = commands.add_parser(
        "execution-preflight",
        help="observe live execution capabilities for one declared market and date range",
    )
    execution_preflight.add_argument("--request", type=Path, required=True)

    conformance = commands.add_parser(
        "conformance", help="observe a registered package against frozen synthetic fixtures"
    )
    conformance.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    conformance.add_argument("--request", type=Path, required=True)

    sandbox_proof = commands.add_parser(
        "sandbox-proof", help="attest the configured Linux OCI containment mechanism"
    )
    sandbox_proof.add_argument("--image", required=True)

    benchmark = commands.add_parser(
        "benchmark-exec", help="execute frozen benchmark bytes in the Runtime sandbox"
    )
    benchmark.add_argument("--request", type=Path, required=True)
    benchmark.add_argument("--source", type=Path, required=True)
    benchmark.add_argument("--fixture", type=Path, required=True)

    run = commands.add_parser("run", help="submit and execute a Workspace run request")
    run.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    run.add_argument("--package", type=Path)
    run.add_argument("--request", type=Path, required=True)
    run.add_argument("--frozen-preflight", type=Path)
    run.add_argument("--validation-binding", type=Path)

    retry = commands.add_parser("retry", help="create and execute a new attempt for a failed run")
    retry.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    retry.add_argument("--request-id", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        arguments = build_parser().parse_args(argv)
        if arguments.command == "capabilities":
            payload = runtime_capabilities()
            exit_code = 0
        elif arguments.command == "candidate-discovery":
            if arguments.check_input != (arguments.input_artifact is not None):
                raise CliUsageError("--check-input and --input-artifact must be supplied together")
            request = read_transport_json(arguments.request)
            if arguments.check_input:
                payload = check_candidate_discovery_input(
                    request, arguments.input_artifact.read_bytes()
                )
            else:
                payload = CandidateDiscoveryService(WorkspaceClient(arguments.workspace)).execute(
                    request
                )
            exit_code = 0
        elif arguments.command == "preflight":
            payload = _preflight(arguments.workspace, arguments.request)
            exit_code = 0 if payload["status"] == "accepted" else 1
        elif arguments.command == "execution-preflight":
            payload = run_execution_preflight(read_transport_json(arguments.request))
            exit_code = 0 if payload["status"] == "evaluated" else 1
        elif arguments.command == "conformance":
            payload = _conformance(arguments.workspace, arguments.request)
            exit_code = 0 if payload["status"] == "accepted" else 1
        elif arguments.command == "sandbox-proof":
            payload = OciSandboxBackend(OciSandboxConfig(image=arguments.image)).capability_proof()
            exit_code = 0
        elif arguments.command == "benchmark-exec":
            payload = BenchmarkExecutionService(production_backend()).execute(
                arguments.request, arguments.source, arguments.fixture
            )
            exit_code = 0 if payload["status"] == "completed" else 1
        elif arguments.command == "run":
            run = _run(
                arguments.workspace,
                arguments.request,
                arguments.package,
                frozen_preflight_path=arguments.frozen_preflight,
                validation_binding_path=arguments.validation_binding,
            )
            payload = _stdout_payload(run)
            exit_code = 0 if run["status"] in {"completed", "rejected"} else 1
        else:
            run = _retry(arguments.workspace, arguments.request_id)
            payload = _stdout_payload(run)
            exit_code = 0 if run["status"] in {"completed", "rejected"} else 1
    except CliUsageError as exc:
        payload = {
            "status": "failed",
            "error": {
                "code": "quant_runtime_cli_usage",
                "message": str(exc),
                "exception_type": type(exc).__name__,
            },
        }
        exit_code = 2
    except Exception as exc:
        payload = {
            "status": "failed",
            "error": {
                "code": (
                    "candidate_discovery_beijing_excluded"
                    if isinstance(exc, CandidateDiscoveryBeijingExcluded)
                    else "quant_runtime_cli_failed"
                ),
                "message": str(exc),
                "exception_type": type(exc).__name__,
            },
        }
        exit_code = 2
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return exit_code


def runtime_capabilities() -> dict[str, Any]:
    identity = {
        "schema": "quant-runtime.cli-capabilities.v1",
        "status": "ok",
        "runtime_version": __version__,
        "cli_protocol": "quant-runtime.cli.v1",
        "capabilities": [
            "benchmark-exec.v1",
            "benchmark-exec.v2",
            "candidate-discovery-input-check.v1",
            "candidate-discovery-lock-sha256:7708d1ecc05e2a4bc6d4835b31b8eb518e81117f9bda5124dbc807ed1c49f77d",
            "candidate-discovery.v1",
            "frozen-preflight.v1",
            "preflight-observation.v2",
            "preflight.v1",
            "run.v1",
        ],
    }
    return {**identity, "capability_id": sha256_value(identity)}


def _run(
    workspace: Path,
    request_path: Path,
    package_path: Path | None,
    *,
    frozen_preflight_path: Path | None = None,
    validation_binding_path: Path | None = None,
) -> dict[str, Any]:
    frozen = frozen_preflight_path is not None
    if frozen != (validation_binding_path is not None):
        raise ValueError("frozen preflight and validation binding must be supplied together")
    if frozen:
        assert frozen_preflight_path is not None
        assert validation_binding_path is not None
        if package_path is not None:
            raise ValueError("frozen execution cannot register a package")
        draft = read_transport_json(request_path)
        prepared = read_transport_json(frozen_preflight_path)
        binding = read_transport_json(validation_binding_path)
        capability = runtime_capabilities()
        validate_binding(binding, draft, prepared, str(capability["capability_id"]))
        validate_frozen_transport(draft, prepared)
        client = WorkspaceClient(workspace)
        worker = WorkspaceWorker(workspace)
        validate_frozen_preflight(client, draft, prepared)
        request = _canonical_run_request(draft, prepared["frozen_snapshot"])
        _admit_formal_genome(client, request)
        submitted = client.submit_run(request)
        return RuntimeExecutor(client, worker).execute(str(submitted["run_id"]))
    client = WorkspaceClient(workspace)
    worker = WorkspaceWorker(workspace)
    draft = _read_request(request_path)
    if package_path is not None:
        registered = client.register_package(package_path)
        draft["strategy_package"] = registered["package_ref"]
    if draft.get("schema") == "quant-research.runtime-preflight-request.v2":
        conformance = RuntimeConformance(client).conform(
            {
                "schema": "quant-research.runtime-conformance-request.v1",
                "strategy_package": draft["strategy_package"],
                "parameters": draft["parameters"],
                "sandbox_profile": draft["sandbox_profile"],
                "behavioral_scenarios": draft["behavioral_scenarios"],
            }
        )
        if conformance["status"] != "accepted":
            return _unsubmitted(conformance["observation"])
        draft = dict(draft)
        draft["behavioral_conformance"] = conformance["behavioral_conformance"]
        del draft["behavioral_scenarios"]
    preflight = RuntimePreflight(client).preflight(draft)
    if preflight["status"] != "accepted":
        return _unsubmitted(preflight["observation"])
    request = _canonical_run_request(draft, preflight["frozen_snapshot"])
    _admit_formal_genome(client, request)
    submitted = client.submit_run(request)
    return RuntimeExecutor(client, worker).execute(str(submitted["run_id"]))


def _preflight(workspace: Path, request_path: Path) -> dict[str, Any]:
    return RuntimePreflight(WorkspaceClient(workspace)).preflight(_read_request(request_path))


def _conformance(workspace: Path, request_path: Path) -> dict[str, Any]:
    return RuntimeConformance(WorkspaceClient(workspace)).conform(_read_request(request_path))


def _canonical_run_request(draft: dict[str, Any], frozen_snapshot: Any) -> dict[str, Any]:
    if not isinstance(frozen_snapshot, dict):
        raise ValueError("accepted preflight lacks a frozen snapshot")
    sandboxed = draft.get("schema") in {
        "quant-research.runtime-preflight-request.v2",
        "quant-research.runtime-preflight-request.v3",
    }
    admission = draft.get("genome_admission")
    request = {
        "schema": (
            "quant-research.workspace-run-request.v5"
            if sandboxed and admission is not None
            else "quant-research.workspace-run-request.v4"
            if sandboxed
            else "quant-research.workspace-run-request.v3"
        ),
        "strategy_package": draft["strategy_package"],
        "market_snapshot": frozen_snapshot,
        "parameters": draft["parameters"],
        "execution": draft["execution"],
    }
    if sandboxed:
        request["sandbox_profile"] = draft["sandbox_profile"]
        request["behavioral_conformance"] = draft["behavioral_conformance"]
    if admission is not None:
        request["genome_admission"] = admission
    return request


def _admit_formal_genome(client: WorkspaceClient, request: dict[str, Any]) -> None:
    admission = request.get("genome_admission")
    if admission is None:
        return
    if request["execution"].get("topology") not in {
        "formal_only",
        "discovery_formal",
        "formal_comparison",
        "agreement_gate",
    }:
        raise ValueError("formal genome admission is unavailable for this execution")
    binding = admission["validation_binding"]
    if binding["package_hash"] != request["strategy_package"]["package_hash"]:
        raise ValueError("genome admission package identity does not match the request")
    if binding["genome_id"] != admission["genome_id"]:
        raise ValueError("genome admission binding identity is invalid")
    response = client.authorize_genome_export(
        {
            "schema": "quant-research.workspace-genome-request.v1",
            "operation": "export-authorization",
            "mode": "local",
            "validation_scope": "formal-export",
            "actor": admission["actor"],
            "capability": admission["capability"],
            "purpose": admission["purpose"],
            "action_key": admission["action_key"],
            "input": {
                "genome_id": admission["genome_id"],
                "target": "formal",
                "grant_status": "published",
                "validation_binding": binding,
            },
        }
    )
    if response.get("ok") is not True or response.get("result", {}).get("authorized") is not True:
        raise ValueError("formal genome admission was not authorized")
    if response["result"].get("validation_binding") != binding:
        raise ValueError("formal genome validation binding does not match the request")


def _unsubmitted(observation: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": None,
        "status": "failed",
        "current_attempt_id": None,
        "result": None,
        "error": observation,
    }


def _retry(workspace: Path, request_id: str) -> dict[str, Any]:
    client = WorkspaceClient(workspace)
    worker = WorkspaceWorker(workspace)
    retried = client.retry_run(request_id)
    return RuntimeExecutor(client, worker).execute(str(retried["run_id"]))


def _read_request(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read run request {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("run request root must be an object")
    return value


def _stdout_payload(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": run["status"],
        "request_id": run.get("run_id"),
        "attempt_id": run.get("current_attempt_id"),
        "result": run.get("result"),
        "error": run.get("error"),
    }


if __name__ == "__main__":
    raise SystemExit(main())
