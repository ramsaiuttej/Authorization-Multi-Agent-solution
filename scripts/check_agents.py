#!/usr/bin/env python3
"""Print a read-only health summary for this solution's Azure deployment.

Run from the repository root with an authenticated Azure CLI and active azd
environment:

    python scripts/check_agents.py
    python scripts/check_agents.py --environment yeseastasia --json

The script uses only the Python standard library and Azure CLI. It never prints
connection strings, access tokens, or other secret values.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


@dataclass
class Check:
    name: str
    status: str
    detail: str


class CheckError(Exception):
    """Raised when a required status check cannot be completed."""


class Report:
    def __init__(self) -> None:
        self.checks: list[Check] = []

    def add(self, name: str, status: str, detail: str) -> None:
        self.checks.append(Check(name, status, detail))


def run_command(command: list[str], timeout: int = 60) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CheckError(f"Required command not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CheckError(f"Command timed out: {command[0]}") from exc

    if result.returncode != 0:
        message = result.stderr.strip().splitlines()
        detail = message[-1] if message else "command failed"
        raise CheckError(f"{command[0]} failed: {detail[:240]}")
    return result.stdout


def run_json(command: list[str], timeout: int = 60) -> Any:
    output = run_command(command, timeout=timeout)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise CheckError(f"{command[0]} returned invalid JSON") from exc


def setting(name: str, environment: str | None) -> str | None:
    value = os.environ.get(name)
    if value:
        return value

    command = ["azd", "env", "get-value", name]
    if environment:
        command.extend(["--environment", environment])
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None

    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def by_type(resources: list[dict[str, Any]], resource_type: str) -> list[dict[str, Any]]:
    expected = resource_type.casefold()
    return [
        resource
        for resource in resources
        if str(resource.get("type", "")).casefold() == expected
    ]


def status_from_resources(resources: list[dict[str, Any]]) -> tuple[str, str]:
    states = [
        str(resource.get("provisioningState", "Unknown"))
        for resource in resources
    ]
    failed = [state for state in states if state.casefold() == "failed"]
    if failed:
        return "FAIL", f"{len(failed)} resource(s) report Failed provisioning state"
    pending = [
        state
        for state in states
        if state.casefold() not in {"succeeded", "unknown"}
    ]
    if pending:
        return "WARN", f"Resource states include: {', '.join(sorted(set(pending)))}"
    return "OK", f"{len(resources)} resources found; no failed provisioning states"


def container_environment(container_app: dict[str, Any]) -> dict[str, dict[str, Any]]:
    properties = container_app.get("properties") or {}
    containers = (properties.get("template") or {}).get("containers") or []
    values: dict[str, dict[str, Any]] = {}
    for container in containers:
        for entry in container.get("env") or []:
            name = entry.get("name")
            if name:
                values[name] = entry
    return values


def container_endpoint(container_app: dict[str, Any]) -> str | None:
    ingress = (container_app.get("properties") or {}).get("configuration", {}).get(
        "ingress"
    ) or {}
    fqdn = ingress.get("fqdn")
    if not fqdn:
        return None
    scheme = "https" if ingress.get("external") else "http"
    return f"{scheme}://{fqdn}"


def http_status(url: str, timeout: int) -> tuple[int | None, str]:
    request = Request(url, headers={"User-Agent": "solution-status-check/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            response.read(256)
            return response.status, ""
    except HTTPError as exc:
        return exc.code, f"HTTP {exc.code}"
    except (URLError, TimeoutError, OSError) as exc:
        return None, str(exc.reason if isinstance(exc, URLError) else exc)


def decode_rpc_response(body: str) -> dict[str, Any]:
    stripped = body.strip()
    if stripped.startswith("{"):
        payloads = [stripped]
    else:
        payloads = [
            line[5:].strip()
            for line in body.splitlines()
            if line.startswith("data:")
        ]
    for payload in payloads:
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise CheckError("MCP endpoint returned no JSON-RPC response")


def post_rpc(
    endpoint: str,
    message: dict[str, Any],
    headers: dict[str, str],
    timeout: int,
) -> tuple[int, str, Any]:
    request = Request(
        endpoint,
        data=json.dumps(message).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
            return response.status, response.headers.get("Mcp-Session-Id", ""), body
    except HTTPError as exc:
        detail = exc.read(512).decode("utf-8", errors="replace")
        raise CheckError(f"MCP request returned HTTP {exc.code}: {detail[:180]}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        detail = exc.reason if isinstance(exc, URLError) else exc
        raise CheckError(f"MCP request failed: {detail}") from exc


def list_mcp_tools(endpoint: str, timeout: int) -> list[str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "solution-status-check", "version": "1.0"},
        },
    }
    status, session_id, body = post_rpc(endpoint, initialize, headers, timeout)
    if not 200 <= status < 300:
        raise CheckError(f"MCP initialize returned HTTP {status}")
    initialized = decode_rpc_response(body)
    protocol = (
        initialized.get("result", {}).get("protocolVersion") or "2025-03-26"
    )
    headers["Mcp-Protocol-Version"] = protocol
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    post_rpc(endpoint, notification, headers, timeout)

    names: list[str] = []
    cursor: str | None = None
    for request_id in range(2, 22):
        params = {"cursor": cursor} if cursor else {}
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/list",
            "params": params,
        }
        status, _, body = post_rpc(endpoint, request, headers, timeout)
        if not 200 <= status < 300:
            raise CheckError(f"MCP tools/list returned HTTP {status}")
        response = decode_rpc_response(body)
        error = response.get("error")
        if error:
            raise CheckError(f"MCP tools/list failed: {error.get('message', 'unknown error')}")
        result = response.get("result") or {}
        names.extend(
            str(tool.get("name", "unnamed"))
            for tool in result.get("tools", [])
            if isinstance(tool, dict)
        )
        cursor = result.get("nextCursor")
        if not cursor:
            return names
    raise CheckError("MCP tools/list exceeded the 20-page safety limit")


def arm_rest(
    url: str, subscription_id: str | None = None, resource: str | None = None
) -> Any:
    command = ["az", "rest", "--method", "get", "--url", url]
    if resource:
        command.extend(["--resource", resource])
    if subscription_id:
        command.extend(["--subscription", subscription_id])
    command.extend(["--output", "json"])
    return run_json(command)


def add_http_check(report: Report, name: str, url: str, timeout: int) -> None:
    status, detail = http_status(url, timeout)
    if status is not None and 200 <= status < 400:
        report.add(name, "OK", f"HTTP {status} — {url}")
    else:
        report.add(name, "FAIL", f"{detail or 'no HTTP response'} — {url}")


def find_endpoint_setting(
    apps: list[dict[str, Any]], variable: str
) -> str | None:
    for app in apps:
        entry = container_environment(app).get(variable)
        if entry and entry.get("value"):
            return str(entry["value"])
    return None


def run_report(args: argparse.Namespace) -> tuple[Report, dict[str, Any]]:
    report = Report()
    environment = args.environment
    resource_group = (
        args.resource_group
        or setting("AZURE_RESOURCE_GROUP", environment)
    )
    if not resource_group:
        raise CheckError(
            "Resource group not found; pass --resource-group or select an azd environment"
        )

    requested_subscription = (
        args.subscription
        or setting("AZURE_SUBSCRIPTION_ID", environment)
    )
    account_command = ["az", "account", "show"]
    if requested_subscription:
        account_command.extend(["--subscription", requested_subscription])
    account = run_json(account_command)
    subscription_id = account.get("id")
    if not subscription_id:
        raise CheckError("Azure CLI did not return an active subscription ID")
    report.add(
        "Azure account",
        "OK",
        f"{account.get('name', 'subscription')} ({subscription_id})",
    )

    resources = run_json(
        [
            "az",
            "resource",
            "list",
            "--resource-group",
            resource_group,
            "--subscription",
            subscription_id,
            "--output",
            "json",
        ]
    )
    if not isinstance(resources, list):
        raise CheckError("Azure CLI returned an invalid resource inventory")
    state, detail = status_from_resources(resources)
    report.add("Azure resources", state, f"{resource_group}: {detail}")

    projects = by_type(
        resources, "Microsoft.CognitiveServices/accounts/projects"
    )
    accounts = by_type(resources, "Microsoft.CognitiveServices/accounts")
    account = next(
        (item for item in accounts if str(item.get("kind", "")).casefold() == "aiservices"),
        accounts[0] if accounts else None,
    )
    project = projects[0] if projects else None
    project_id = project.get("id") if project else None
    account_id = (
        project_id.split("/projects/", 1)[0]
        if project_id and "/projects/" in project_id
        else account.get("id") if account else None
    )
    account_name = account.get("name") if account else None
    project_name = (
        project_id.rstrip("/").split("/")[-1]
        if project_id
        else setting("AZURE_AI_PROJECT_NAME", environment)
    )

    if account and project:
        report.add(
            "Foundry account/project",
            "OK",
            f"{account_name}/{project_name} ({account.get('provisioningState', 'state unknown')})",
        )
    else:
        report.add(
            "Foundry account/project",
            "FAIL",
            "Foundry account or project was not found in the resource group",
        )

    deployments: list[dict[str, Any]] = []
    if account_id:
        try:
            deployment_response = arm_rest(
                f"https://management.azure.com{account_id}/deployments?api-version=2025-12-01",
                subscription_id,
            )
            deployments = deployment_response.get("value", [])
            if deployments:
                descriptions = []
                failed = []
                for deployment in deployments:
                    properties = deployment.get("properties") or {}
                    model = properties.get("model") or {}
                    deployment_state = properties.get("provisioningState", "Unknown")
                    descriptions.append(
                        f"{deployment.get('name')} ({model.get('name', 'model unknown')}, {deployment_state})"
                    )
                    if str(deployment_state).casefold() == "failed":
                        failed.append(deployment.get("name", "unnamed"))
                report.add(
                    "Model deployments",
                    "FAIL" if failed else "OK",
                    "; ".join(descriptions),
                )
            else:
                report.add("Model deployments", "WARN", "No model deployments found")
        except CheckError as exc:
            report.add("Model deployments", "FAIL", str(exc))
    else:
        report.add("Model deployments", "WARN", "Foundry account is unavailable")

    project_endpoint = (
        setting("AZURE_AI_PROJECT_ENDPOINT", environment)
        or setting("AZURE_AI_AGENT_ENDPOINT", environment)
    )
    if not project_endpoint and account_name and project_name:
        project_endpoint = (
            f"https://{account_name}.services.ai.azure.com/api/projects/{project_name}"
        )

    if project_endpoint:
        try:
            response = arm_rest(
                f"{project_endpoint.rstrip('/')}/agents?api-version=v1",
                resource="https://ai.azure.com/",
            )
            agents = response.get("data", [])
            agent_names = [
                str(agent.get("name") or agent.get("id") or "unnamed")
                for agent in agents
                if isinstance(agent, dict)
            ]
            if agent_names:
                report.add(
                    "Foundry agent registrations",
                    "OK",
                    f"{len(agent_names)} agent(s): {', '.join(agent_names)}",
                )
            else:
                report.add(
                    "Foundry agent registrations",
                    "WARN",
                    "No Foundry agents are registered yet; this solution creates agents on demand",
                )
        except CheckError as exc:
            report.add("Foundry agent registrations", "FAIL", str(exc))
    else:
        report.add(
            "Foundry agent registrations",
            "WARN",
            "Project endpoint is not configured",
        )

    connections: list[dict[str, Any]] = []
    if project_id:
        try:
            connection_response = arm_rest(
                f"https://management.azure.com{project_id}/connections?api-version=2025-12-01",
                subscription_id,
            )
            connections = connection_response.get("value", [])
            if connections:
                summaries = [
                    f"{(item.get('properties') or {}).get('category', 'Unknown')}: {item.get('name')}"
                    for item in connections
                ]
                report.add(
                    "Foundry project connections",
                    "OK",
                    "; ".join(summaries),
                )
            else:
                report.add(
                    "Foundry project connections",
                    "WARN",
                    "No project connections found",
                )
        except CheckError as exc:
            report.add("Foundry project connections", "FAIL", str(exc))
    else:
        report.add("Foundry project connections", "WARN", "Foundry project is unavailable")

    app_insights = by_type(resources, "Microsoft.Insights/components")
    if app_insights:
        report.add(
            "Application Insights resource",
            "OK",
            ", ".join(item.get("name", "unnamed") for item in app_insights),
        )
    else:
        report.add(
            "Application Insights resource",
            "NOT CONFIGURED",
            "No Application Insights component exists in this resource group",
        )

    app_insights_connections = [
        item
        for item in connections
        if str((item.get("properties") or {}).get("category", "")).casefold()
        == "appinsights"
    ]
    if app_insights_connections:
        report.add(
            "Foundry App Insights connection",
            "OK",
            ", ".join(item.get("name", "unnamed") for item in app_insights_connections),
        )
    else:
        report.add(
            "Foundry App Insights connection",
            "NOT CONFIGURED",
            "No AppInsights-category connection is attached to the Foundry project",
        )

    container_resources = by_type(resources, "Microsoft.App/containerApps")
    container_apps: list[dict[str, Any]] = []
    backend_apps: list[dict[str, Any]] = []
    mcp_apps: list[dict[str, Any]] = []
    for item in container_resources:
        name = item.get("name")
        if not name:
            continue
        try:
            app = run_json(
                [
                    "az",
                    "containerapp",
                    "show",
                    "--name",
                    name,
                    "--resource-group",
                    resource_group,
                    "--subscription",
                    subscription_id,
                    "--output",
                    "json",
                ]
            )
        except CheckError as exc:
            report.add(f"Container App {name}", "FAIL", str(exc))
            continue

        container_apps.append(app)
        properties = app.get("properties") or {}
        running = str(properties.get("runningStatus", "Unknown"))
        ready_revision = properties.get("latestReadyRevisionName")
        app_status = (
            "OK"
            if running.casefold() == "running" and ready_revision
            else "FAIL"
        )
        report.add(
            f"Container App {name}",
            app_status,
            f"{running}; ready revision: {ready_revision or 'none'}",
        )
        if "mcp" in name.casefold():
            mcp_apps.append(app)
        else:
            backend_apps.append(app)

    instrumented_apps = [
        app.get("name", "unnamed")
        for app in container_apps
        if (
            (entry := container_environment(app).get("APPLICATIONINSIGHTS_CONNECTION_STRING"))
            and (entry.get("value") or entry.get("secretRef"))
        )
    ]

    mcp_endpoint = (
        find_endpoint_setting(backend_apps, "MCP_SERVER_ENDPOINT")
        or setting("MCP_SERVER_ENDPOINT", environment)
    )
    if not mcp_endpoint and mcp_apps:
        endpoint = container_endpoint(mcp_apps[0])
        if endpoint:
            mcp_endpoint = f"{endpoint.rstrip('/')}/mcp"

    if backend_apps:
        backend_endpoint = (
            setting("BACKEND_URL", environment)
            or container_endpoint(backend_apps[0])
        )
        if backend_endpoint:
            add_http_check(
                report,
                "Backend health",
                f"{backend_endpoint.rstrip('/')}/healthz",
                args.timeout,
            )
        else:
            report.add("Backend health", "WARN", "Backend ingress is not configured")

    if mcp_endpoint:
        try:
            tools = list_mcp_tools(mcp_endpoint, args.timeout)
            if tools:
                report.add(
                    "MCP server and tools",
                    "OK",
                    f"{len(tools)} tools registered: {', '.join(tools)}",
                )
            else:
                report.add(
                    "MCP server and tools",
                    "WARN",
                    "MCP server responded but registered no tools",
                )
        except CheckError as exc:
            report.add("MCP server and tools", "FAIL", str(exc))
    else:
        report.add("MCP server and tools", "FAIL", "MCP endpoint is not configured")

    websites = by_type(resources, "Microsoft.Web/sites")
    if websites:
        for website in websites:
            try:
                details = run_json(
                    [
                        "az",
                        "webapp",
                        "show",
                        "--name",
                        website["name"],
                        "--resource-group",
                        resource_group,
                        "--subscription",
                        subscription_id,
                        "--output",
                        "json",
                    ]
                )
                state = str(details.get("state", "Unknown"))
                hostname = details.get("defaultHostName")
                if state.casefold() == "running" and hostname:
                    report.add(
                        f"Web App {website['name']}",
                        "OK",
                        f"{state}; https://{hostname}",
                    )
                    add_http_check(
                        report,
                        "Frontend HTTP",
                        f"https://{hostname}/",
                        args.timeout,
                    )
                    app_settings = run_json(
                        [
                            "az",
                            "webapp",
                            "config",
                            "appsettings",
                            "list",
                            "--name",
                            website["name"],
                            "--resource-group",
                            resource_group,
                            "--subscription",
                            subscription_id,
                            "--output",
                            "json",
                        ]
                    )
                    if any(
                        setting_item.get("name") == "APPLICATIONINSIGHTS_CONNECTION_STRING"
                        and setting_item.get("value")
                        for setting_item in app_settings
                    ):
                        instrumented_apps.append(website["name"])
                else:
                    report.add(
                        f"Web App {website['name']}",
                        "FAIL",
                        f"State: {state}; hostname: {hostname or 'none'}",
                    )
            except CheckError as exc:
                report.add(f"Web App {website['name']}", "FAIL", str(exc))
    else:
        report.add("Web App", "NOT CONFIGURED", "No App Service web app found")

    plans = by_type(resources, "Microsoft.Web/serverfarms")
    if plans:
        for plan in plans:
            sku = plan.get("sku") or {}
            report.add(
                f"App Service plan {plan.get('name', 'unnamed')}",
                "OK" if plan.get("provisioningState") == "Succeeded" else "WARN",
                f"SKU {sku.get('name', 'unknown')}, workers {sku.get('capacity', 'unknown')}, "
                f"state {plan.get('provisioningState', 'unknown')}",
            )
    else:
        report.add("App Service plan", "NOT CONFIGURED", "No server farm found")

    if instrumented_apps:
        report.add(
            "Application Insights instrumentation",
            "OK",
            "Connection string configured on: " + ", ".join(instrumented_apps),
        )
    else:
        report.add(
            "Application Insights instrumentation",
            "NOT CONFIGURED",
            "No APPLICATIONINSIGHTS_CONNECTION_STRING is configured on the apps",
        )

    metadata = {
        "environment": environment
        or setting("AZURE_ENV_NAME", None)
        or "active azd environment",
        "subscription_id": subscription_id,
        "resource_group": resource_group,
    }
    return report, metadata


def print_report(report: Report, metadata: dict[str, Any], json_output: bool) -> None:
    counts = {
        status: sum(check.status == status for check in report.checks)
        for status in ("OK", "WARN", "FAIL", "NOT CONFIGURED")
    }
    if json_output:
        print(
            json.dumps(
                {
                    **metadata,
                    "summary": counts,
                    "checks": [asdict(check) for check in report.checks],
                },
                indent=2,
            )
        )
        return

    print(
        f"Solution status — environment: {metadata['environment']} | "
        f"resource group: {metadata['resource_group']} | "
        f"subscription: {metadata['subscription_id']}"
    )
    print("-" * 100)
    for check in report.checks:
        print(f"[{check.status:<14}] {check.name}: {check.detail}")
    print("-" * 100)
    print(
        "Summary: "
        + ", ".join(f"{count} {status.lower()}" for status, count in counts.items())
    )
    print(
        "Note: the backend's in-memory AgentRegistry is process-local; "
        "Foundry agent registrations are listed above."
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only status report for Foundry agents, connections, MCP tools, and app resources."
    )
    parser.add_argument("--environment", help="azd environment name (defaults to the active one)")
    parser.add_argument("--resource-group", help="Azure resource group (overrides azd environment)")
    parser.add_argument("--subscription", help="Azure subscription ID (overrides azd environment)")
    parser.add_argument("--timeout", type=int, default=20, help="HTTP timeout in seconds (default: 20)")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit nonzero when checks are WARN or NOT CONFIGURED",
    )
    args = parser.parse_args()

    try:
        report, metadata = run_report(args)
    except CheckError as exc:
        report = Report()
        report.add("Status report", "FAIL", str(exc))
        metadata = {
            "environment": args.environment or "active azd environment",
            "subscription_id": args.subscription,
            "resource_group": args.resource_group,
        }
        print_report(report, metadata, args.json)
        return 2

    print_report(report, metadata, args.json)
    statuses = {check.status for check in report.checks}
    if "FAIL" in statuses:
        return 1
    if args.strict and statuses.intersection({"WARN", "NOT CONFIGURED"}):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
