"""Hold the tenant secret backend's deploy files, workflow gates, and documents together."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _PROJECT_ROOT / ".github" / "workflows" / "deploy-production.yml"
_ECS_DIR = _PROJECT_ROOT / "deploy" / "ecs"
_TASK_DEFINITION_TEMPLATE = _ECS_DIR / "task-definition.template.json"
_ROLE_POLICY_TEMPLATE = _ECS_DIR / "task-role-policy.template.json"
_ECS_README = _ECS_DIR / "README.md"
_GUIDE = _PROJECT_ROOT / "docs" / "hosted-deployment-guide.md"

_PREFLIGHT_STEP = "Verify production workflow configuration"
_RENDER_STEP = "Render ECS task definition"
_BACKEND_ENTRY = "FOLLOWUPBOSS_TENANT_SECRET_BACKEND"
_BACKEND_MESSAGE = "TENANT_SECRET_BACKEND must be secrets-manager or parameter-store.\n"
_EXPRESSION = re.compile(r"\$\{\{ (vars|secrets|github)\.([A-Za-z0-9_]+)(?: \|\| '([^']*)')? \}\}")

_needs_bash = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="The workflow steps run in Bash on a POSIX runner.",
)

_SECRET_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:"
_RELEASE_SHA = "0123456789abcdef0123456789abcdef01234567"
_IMAGE_URI = (
    "123456789012.dkr.ecr.us-east-1.amazonaws.com/followupboss-mcp-hosted@sha256:" + "0" * 64
)
_PINNED_DATABASE_SECRET_ARN = _SECRET_ARN + "database-url:::11111111-2222-3333-4444-555555555555"

# Today's rendering of the production inputs below, recorded from the workflow's own render step
# and template before the tenant secret backend existed. With OAuth off, the render step drops the
# OAuth-only entries and writes "false" into FOLLOWUPBOSS_HOSTED_OAUTH_ENABLED.
_TODAY_ENVIRONMENT: tuple[tuple[str, str], ...] = (
    ("FOLLOWUPBOSS_TRANSPORT", "streamable-http"),
    ("FOLLOWUPBOSS_DEPLOYMENT_ENVIRONMENT", "production"),
    ("FOLLOWUPBOSS_HOST", "0.0.0.0"),
    ("FOLLOWUPBOSS_PORT", "8000"),
    ("FOLLOWUPBOSS_STREAMABLE_HTTP_PATH", "/mcp"),
    ("FOLLOWUPBOSS_LOG_LEVEL", "INFO"),
    ("FOLLOWUPBOSS_BASE_URL", "https://api.followupboss.com/v1"),
    ("FOLLOWUPBOSS_TIMEOUT_SECONDS", "10"),
    ("FOLLOWUPBOSS_MAX_RETRIES", "3"),
    ("SENTRY_DSN", "https://public@example.ingest.sentry.io/123"),
    ("SENTRY_ENVIRONMENT", "production"),
    ("SENTRY_RELEASE", "followupboss-mcp@" + _RELEASE_SHA),
    ("SENTRY_SAMPLE_RATE", "1.0"),
    ("SENTRY_TRACES_SAMPLE_RATE", ""),
    ("FOLLOWUPBOSS_HOSTED_ISSUER_URL", "https://mcp.example.com"),
    ("FOLLOWUPBOSS_HOSTED_RESOURCE_SERVER_URL", "https://mcp.example.com/mcp"),
    ("FOLLOWUPBOSS_HOSTED_REQUIRED_SCOPES", "followupboss:mcp"),
    ("FOLLOWUPBOSS_HOSTED_OAUTH_ENABLED", "true"),
    ("FOLLOWUPBOSS_FUB_OAUTH_CLIENT_ID", "example-client-id"),
    ("FOLLOWUPBOSS_FUB_OAUTH_AUTHORIZE_URL", "https://app.followupboss.com/oauth/authorize"),
    ("FOLLOWUPBOSS_FUB_OAUTH_TOKEN_URL", "https://app.followupboss.com/oauth/token"),
    (
        "FOLLOWUPBOSS_FUB_OAUTH_CALLBACK_URL",
        "https://mcp.example.com/oauth/follow-up-boss/callback",
    ),
    ("FOLLOWUPBOSS_FUB_OAUTH_SYSTEM_NAME", "Example-System"),
    ("FOLLOWUPBOSS_TENANT_SECRET_PREFIX", "followupboss/prod/tenants/"),
    ("FOLLOWUPBOSS_TENANT_SECRET_REGION", "us-east-1"),
)
_TODAY_SECRETS: tuple[tuple[str, str], ...] = (
    ("FOLLOWUPBOSS_TENANT_DATABASE_URL", _PINNED_DATABASE_SECRET_ARN),
    ("FOLLOWUPBOSS_REDIS_URL", _SECRET_ARN + "redis-url"),
    ("FOLLOWUPBOSS_FUB_OAUTH_CLIENT_SECRET", _SECRET_ARN + "fub-oauth-client-secret"),
    ("FOLLOWUPBOSS_FUB_OAUTH_SYSTEM_KEY", _SECRET_ARN + "fub-oauth-system-key"),
)
_TODAY_OAUTH_ONLY_NAMES = frozenset(
    {
        "FOLLOWUPBOSS_FUB_OAUTH_CLIENT_ID",
        "FOLLOWUPBOSS_FUB_OAUTH_AUTHORIZE_URL",
        "FOLLOWUPBOSS_FUB_OAUTH_TOKEN_URL",
        "FOLLOWUPBOSS_FUB_OAUTH_CALLBACK_URL",
        "FOLLOWUPBOSS_FUB_OAUTH_SYSTEM_NAME",
        "FOLLOWUPBOSS_FUB_OAUTH_CLIENT_SECRET",
        "FOLLOWUPBOSS_FUB_OAUTH_SYSTEM_KEY",
    }
)

# The role policy's statements before the tenant secret backend existed.
_TODAY_POLICY_STATEMENTS: list[dict[str, Any]] = [
    {
        "Sid": "ReadHostedConfigSecrets",
        "Effect": "Allow",
        "Action": ["secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue"],
        "Resource": [
            "__TENANT_DATABASE_URL_SECRET_ARN__",
            "__REDIS_URL_SECRET_ARN__",
            "__FUB_OAUTH_CLIENT_SECRET_ARN__",
            "__FUB_OAUTH_SYSTEM_KEY_SECRET_ARN__",
        ],
    },
    {
        "Sid": "ReadTenantCredentialSecrets",
        "Effect": "Allow",
        "Action": ["secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue"],
        "Resource": "__TENANT_SECRET_PREFIX_ARN__*",
    },
    {
        "Sid": "WriteOAuthTenantCredentialSecrets",
        "Effect": "Allow",
        "Action": [
            "secretsmanager:CreateSecret",
            "secretsmanager:DescribeSecret",
            "secretsmanager:PutSecretValue",
        ],
        "Resource": "__TENANT_SECRET_PREFIX_ARN__*",
    },
]

_MOVE_HEADING = "\n## Moving Tenant Credentials To Parameter Store\n"
_MOVE_STEPS = [
    ("1", "Role policy"),
    ("2", "Release"),
    ("3", "Setting"),
    ("4", "Copy script"),
    ("5", "Old secrets"),
]
_COPY_COMMAND = (
    "uv run python scripts/copy_tenant_secrets_to_parameter_store.py"
    " --region us-east-1 --prefix followupboss/prod/tenants/"
)
_SERVICE_UPDATE_STEP = "Deploy ECS service"
_STABILITY_STEP = "Wait for service stability"
_RELEASE_CHECK_STEP = "Verify the deployed ECS release"


def _variables(*, oauth_enabled: bool) -> dict[str, str]:
    """Return production environment variables as configured before the backend setting."""
    variables = {
        "AWS_REGION": "us-east-1",
        "ECR_REPOSITORY": "followupboss-mcp-hosted",
        "ECS_CLUSTER": "followupboss-mcp",
        "ECS_SERVICE": "followupboss-mcp-hosted",
        "HOSTED_ISSUER_URL": "https://mcp.example.com",
        "HOSTED_RESOURCE_SERVER_URL": "https://mcp.example.com/mcp",
        "LOG_GROUP_NAME": "/ecs/followupboss-mcp-hosted",
        "SENTRY_DSN": "https://public@example.ingest.sentry.io/123",
        "TENANT_SECRET_PREFIX": "followupboss/prod/tenants/",
        "TENANT_SECRET_REGION": "us-east-1",
    }
    if oauth_enabled:
        variables.update(
            {
                "FUB_OAUTH_ENABLED": "true",
                "FUB_OAUTH_CALLBACK_URL": "https://mcp.example.com/oauth/follow-up-boss/callback",
                "FUB_OAUTH_CLIENT_ID": "example-client-id",
                "FUB_OAUTH_SYSTEM_NAME": "Example-System",
            }
        )
    return variables


def _secrets(*, oauth_enabled: bool) -> dict[str, str]:
    """Return production environment secrets as configured before the backend setting."""
    secrets = {
        "AWS_ROLE_TO_ASSUME": "arn:aws:iam::123456789012:role/deploy",
        "REDIS_URL_SECRET_ARN": _SECRET_ARN + "redis-url",
        "TENANT_DATABASE_URL_SECRET_ARN": _SECRET_ARN + "database-url",
        "TASK_EXECUTION_ROLE_ARN": "arn:aws:iam::123456789012:role/execution",
        "TASK_ROLE_ARN": "arn:aws:iam::123456789012:role/task",
    }
    if oauth_enabled:
        secrets.update(
            {
                "FUB_OAUTH_CLIENT_SECRET_ARN": _SECRET_ARN + "fub-oauth-client-secret",
                "FUB_OAUTH_SYSTEM_KEY_SECRET_ARN": _SECRET_ARN + "fub-oauth-system-key",
            }
        )
    return secrets


def _job_environment(
    job: str,
    *,
    variables: dict[str, str],
    secrets: dict[str, str],
) -> dict[str, str]:
    """Evaluate one job's `env:` block of the workflow the way GitHub Actions does."""
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    job_text = workflow.split(f"\n  {job}:\n", 1)[1]
    before_env, _, after_env = job_text.partition("\n    env:\n")
    assert after_env and "\n    steps:\n" not in before_env, f"{job} has no job env block"
    block = after_env.split("\n    steps:\n", 1)[0]
    contexts = {"vars": variables, "secrets": secrets, "github": {"sha": _RELEASE_SHA}}

    def evaluate(match: re.Match[str]) -> str:
        context, name, fallback = match.groups()
        return contexts[context].get(name) or fallback or ""

    environment: dict[str, str] = {}
    for line in block.splitlines():
        entry = re.fullmatch(r"      ([A-Z0-9_]+): (.+)", line)
        assert entry is not None, f"unexpected env line: {line!r}"
        value = _EXPRESSION.sub(evaluate, entry.group(2))
        assert "${{" not in value, f"unevaluated expression: {line!r}"
        environment[entry.group(1)] = value
    return environment


def _run_step(
    step_name: str,
    environment: dict[str, str],
    *,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one workflow step's own Bash script with `python` bound to this interpreter."""
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    step = workflow.split(f"      - name: {step_name}\n", 1)[1].split("\n      - name:", 1)[0]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", 'python() { "${PYTHON_EXECUTABLE}" "$@"; }\n' + script],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "PYTHON_EXECUTABLE": sys.executable,
            **environment,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _run_preflight(variables: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the whole preflight configuration step of the validate job."""
    environment = _job_environment(
        "validate", variables=variables, secrets=_secrets(oauth_enabled=True)
    )
    return _run_step(_PREFLIGHT_STEP, environment)


def _render(
    tmp_path: Path,
    *,
    variables: dict[str, str],
    oauth_enabled: bool,
) -> subprocess.CompletedProcess[str]:
    """Run the deploy job's own render step on a copy of the task-definition template."""
    template = tmp_path / "deploy" / "ecs" / "task-definition.template.json"
    template.parent.mkdir(parents=True)
    shutil.copyfile(_TASK_DEFINITION_TEMPLATE, template)
    environment = _job_environment(
        "deploy", variables=variables, secrets=_secrets(oauth_enabled=oauth_enabled)
    )
    environment["IMAGE_URI"] = _IMAGE_URI
    environment["PINNED_TENANT_DATABASE_URL_SECRET_ARN"] = _PINNED_DATABASE_SECRET_ARN
    return _run_step(_RENDER_STEP, environment, cwd=tmp_path)


def _rendered_path(tmp_path: Path) -> Path:
    """Return where the render step writes the task definition."""
    return tmp_path / "deploy" / "ecs" / "task-definition.rendered.json"


def _rendered(tmp_path: Path) -> dict[str, Any]:
    """Load the task definition that the render step wrote."""
    rendered: dict[str, Any] = json.loads(_rendered_path(tmp_path).read_text(encoding="utf-8"))
    return rendered


def _today_rendered_task_definition(*, oauth_enabled: bool) -> dict[str, Any]:
    """Return today's rendered task definition for the production inputs."""
    environment = [
        {"name": name, "value": value}
        for name, value in _TODAY_ENVIRONMENT
        if oauth_enabled or name not in _TODAY_OAUTH_ONLY_NAMES
    ]
    if not oauth_enabled:
        for entry in environment:
            if entry["name"] == "FOLLOWUPBOSS_HOSTED_OAUTH_ENABLED":
                entry["value"] = "false"
    secrets = [
        {"name": name, "valueFrom": value_from}
        for name, value_from in _TODAY_SECRETS
        if oauth_enabled or name not in _TODAY_OAUTH_ONLY_NAMES
    ]
    return {
        "family": "followupboss-mcp-hosted",
        "networkMode": "awsvpc",
        "requiresCompatibilities": ["FARGATE"],
        "cpu": "512",
        "memory": "1024",
        "executionRoleArn": "arn:aws:iam::123456789012:role/execution",
        "taskRoleArn": "arn:aws:iam::123456789012:role/task",
        "containerDefinitions": [
            {
                "name": "followupboss-mcp-hosted",
                "image": _IMAGE_URI,
                "essential": True,
                "command": ["--host", "0.0.0.0", "--port", "8000", "--path", "/mcp"],
                "portMappings": [
                    {
                        "containerPort": 8000,
                        "hostPort": 8000,
                        "protocol": "tcp",
                        "appProtocol": "http",
                    }
                ],
                "environment": environment,
                "secrets": secrets,
                "logConfiguration": {
                    "logDriver": "awslogs",
                    "options": {
                        "awslogs-group": "/ecs/followupboss-mcp-hosted",
                        "awslogs-region": "us-east-1",
                        "awslogs-stream-prefix": "ecs",
                    },
                },
            }
        ],
    }


def _move_section(document: Path) -> str:
    """Return the body of a document's section on moving to Parameter Store."""
    text = document.read_text(encoding="utf-8")
    assert text.count(_MOVE_HEADING) == 1, document
    return text.split(_MOVE_HEADING, 1)[1].split("\n## ", 1)[0]


def test_both_jobs_read_the_backend_variable_next_to_the_region() -> None:
    lines = _WORKFLOW.read_text(encoding="utf-8").splitlines()
    region = "      TENANT_SECRET_REGION: ${{ vars.TENANT_SECRET_REGION }}"
    backend = "      TENANT_SECRET_BACKEND: ${{ vars.TENANT_SECRET_BACKEND || 'secrets-manager' }}"
    region_lines = [index for index, line in enumerate(lines) if line == region]

    assert len(region_lines) == 2
    assert [lines[index + 1] for index in region_lines] == [backend, backend]
    assert sum(line.lstrip().startswith("TENANT_SECRET_BACKEND:") for line in lines) == 2
    for job in ("validate", "deploy"):
        without_variable = _job_environment(
            job, variables=_variables(oauth_enabled=True), secrets=_secrets(oauth_enabled=True)
        )
        with_variable = _job_environment(
            job,
            variables={
                **_variables(oauth_enabled=True),
                "TENANT_SECRET_BACKEND": "parameter-store",
            },
            secrets=_secrets(oauth_enabled=True),
        )
        assert without_variable["TENANT_SECRET_BACKEND"] == "secrets-manager"
        assert with_variable["TENANT_SECRET_BACKEND"] == "parameter-store"


def test_template_adds_one_backend_entry_after_the_region() -> None:
    template = json.loads(_TASK_DEFINITION_TEMPLATE.read_text(encoding="utf-8"))
    environment = template["containerDefinitions"][0]["environment"]
    names = [entry["name"] for entry in environment]

    assert names.count(_BACKEND_ENTRY) == 1
    position = names.index(_BACKEND_ENTRY)
    assert names[position - 1] == "FOLLOWUPBOSS_TENANT_SECRET_REGION"
    assert environment[position] == {"name": _BACKEND_ENTRY, "value": "__TENANT_SECRET_BACKEND__"}


@_needs_bash
@pytest.mark.parametrize("oauth_enabled", [True, False], ids=["oauth-on", "oauth-off"])
def test_render_without_the_variable_differs_from_today_only_by_the_default_entry(
    tmp_path: Path, oauth_enabled: bool
) -> None:
    variables = _variables(oauth_enabled=oauth_enabled)
    assert "TENANT_SECRET_BACKEND" not in variables

    result = _render(tmp_path, variables=variables, oauth_enabled=oauth_enabled)

    assert result.returncode == 0, result.stderr
    rendered = _rendered(tmp_path)
    environment = rendered["containerDefinitions"][0]["environment"]
    names = [entry["name"] for entry in environment]
    assert names.count(_BACKEND_ENTRY) == 1
    added = environment.pop(names.index(_BACKEND_ENTRY))
    assert added == {"name": _BACKEND_ENTRY, "value": "secrets-manager"}
    assert rendered == _today_rendered_task_definition(oauth_enabled=oauth_enabled)


@_needs_bash
@pytest.mark.parametrize("backend", ["secrets-manager", "parameter-store"])
def test_render_carries_the_variable_into_the_task_definition(tmp_path: Path, backend: str) -> None:
    variables = {**_variables(oauth_enabled=True), "TENANT_SECRET_BACKEND": backend}

    result = _render(tmp_path, variables=variables, oauth_enabled=True)

    assert result.returncode == 0, result.stderr
    environment = _rendered(tmp_path)["containerDefinitions"][0]["environment"]
    assert [entry for entry in environment if entry["name"] == _BACKEND_ENTRY] == [
        {"name": _BACKEND_ENTRY, "value": backend}
    ]


@_needs_bash
def test_render_step_refuses_an_unknown_backend(tmp_path: Path) -> None:
    variables = {**_variables(oauth_enabled=True), "TENANT_SECRET_BACKEND": "Parameter-Store"}

    result = _render(tmp_path, variables=variables, oauth_enabled=True)

    assert result.returncode == 1
    assert result.stderr == _BACKEND_MESSAGE
    assert not _rendered_path(tmp_path).exists()


@_needs_bash
@pytest.mark.parametrize(
    "backend",
    [None, "", "secrets-manager", "parameter-store"],
    ids=["unset", "empty", "secrets-manager", "parameter-store"],
)
def test_preflight_passes_for_both_backends_and_the_default(backend: str | None) -> None:
    variables = _variables(oauth_enabled=True)
    if backend is not None:
        variables["TENANT_SECRET_BACKEND"] = backend

    result = _run_preflight(variables)

    assert result.returncode == 0, result.stderr


@_needs_bash
@pytest.mark.parametrize(
    "backend",
    [
        "parameter_store",
        "Parameter-Store",
        "SECRETS-MANAGER",
        " parameter-store",
        "parameter-store ",
        "ssm",
        "secretsmanager",
    ],
)
def test_preflight_stops_on_an_unknown_backend(backend: str) -> None:
    variables = {**_variables(oauth_enabled=True), "TENANT_SECRET_BACKEND": backend}

    result = _run_preflight(variables)

    assert result.returncode == 1
    assert result.stderr == _BACKEND_MESSAGE


@_needs_bash
def test_preflight_gate_itself_stops_without_a_backend_value() -> None:
    environment = _job_environment(
        "validate", variables=_variables(oauth_enabled=True), secrets=_secrets(oauth_enabled=True)
    )
    del environment["TENANT_SECRET_BACKEND"]

    result = _run_step(_PREFLIGHT_STEP, environment)

    assert result.returncode == 1
    assert result.stderr == _BACKEND_MESSAGE


def test_role_policy_keeps_its_statements_and_adds_only_parameter_access() -> None:
    policy = json.loads(_ROLE_POLICY_TEMPLATE.read_text(encoding="utf-8"))
    statements = policy["Statement"]

    assert set(policy) == {"Version", "Statement"}
    assert policy["Version"] == "2012-10-17"
    assert statements[:3] == _TODAY_POLICY_STATEMENTS
    assert statements[3:] == [
        {
            "Sid": "ReadWriteTenantCredentialParameters",
            "Effect": "Allow",
            "Action": ["ssm:GetParameter", "ssm:PutParameter"],
            "Resource": "__TENANT_PARAMETER_PREFIX_ARN__*",
        }
    ]


def test_every_template_placeholder_is_documented() -> None:
    documented = set(
        re.findall(r"^\| `(__[A-Z0-9_]+__)` \|", _ECS_README.read_text(encoding="utf-8"), re.M)
    )
    used: set[str] = set()
    for template in (_TASK_DEFINITION_TEMPLATE, _ROLE_POLICY_TEMPLATE):
        used.update(re.findall(r"__[A-Z0-9_]+__", template.read_text(encoding="utf-8")))

    assert {"__TENANT_SECRET_BACKEND__", "__TENANT_PARAMETER_PREFIX_ARN__"} <= used
    assert used <= documented


@pytest.mark.parametrize("document", [_ECS_README, _GUIDE], ids=["ecs-readme", "guide"])
def test_documents_give_the_order_of_the_move_and_the_way_back(document: Path) -> None:
    section = _move_section(document)
    steps, way_back = section.split("Move in this order:\n\n", 1)[1].split("\nGoing back ", 1)
    way_back_text = " ".join(way_back.split())

    assert re.findall(r"^(\d)\. ([A-Za-z ]+):", steps, re.M) == _MOVE_STEPS
    setting, copy_script, old_secrets = (
        " ".join(body.split()) for body in re.split(r"^\d\. ", steps, flags=re.M)[3:]
    )
    assert f"\n   {_COPY_COMMAND}\n" in steps
    assert f"\n   {_COPY_COMMAND} --apply\n" in steps
    assert (
        "The switch has happened only when that run has finished successfully: its"
        f" `{_RELEASE_CHECK_STEP}` step found the service stable on the new task definition alone."
        " Until then, tasks of the old task definition still serve users" in setting
    )
    assert "After the switch every token write goes to the parameter" in setting
    assert (
        "Start it only after the switch, once the run of step 3 has finished successfully: never"
        " while that run is still going, and never after a failed or rolled-back run. No tenant"
        " parameter may exist before the switch:" in copy_script
    )
    assert (
        "If the service rolled back to the old task definition, tasks of the new one may already"
        " have written parameters that now fall behind, so before you run step 3 again, delete"
        " every tenant parameter under the prefix" in copy_script
    )
    assert old_secrets.startswith(
        "Old secrets: after two weeks without a problem, delete the old tenant secrets. Delete"
        " them only when a new run of the copy script without `--apply` ends with `RESULT: OK`"
    )
    assert way_back_text.startswith(
        "is the setting alone: set `TENANT_SECRET_BACKEND` to `secrets-manager`, or delete the"
        " variable, and run the `deploy` operation. As with step 3, the server has gone back only"
        " when that run has finished successfully."
    )
    assert "Users who connected before step 3 keep their login both ways" in way_back_text
    assert "Users who first connected after step 3 have no Secrets Manager secret" in way_back_text
    assert (
        "once the server has gone back, first delete every tenant parameter under the prefix"
        in way_back_text
    )


def test_the_release_check_that_ends_the_switch_proves_one_new_deployment() -> None:
    after_deploy = _WORKFLOW.read_text(encoding="utf-8").split("\n  deploy:\n", 1)[1]
    deploy_job = re.split(r"\n  [a-z0-9-]+:\n", after_deploy, maxsplit=1)[0]
    rollout_steps = [_SERVICE_UPDATE_STEP, _STABILITY_STEP, _RELEASE_CHECK_STEP]
    step_names = re.findall(r"^      - name: (.+)$", deploy_job, re.M)

    assert [name for name in step_names if name in rollout_steps] == rollout_steps
    release_check = deploy_job.split(f"      - name: {_RELEASE_CHECK_STEP}\n", 1)[1]
    release_check = release_check.split("\n      - name:", 1)[0]
    assert '[ "${deployments}" != "1" ]' in release_check
    assert '[ "${rollout_state}" != "COMPLETED" ]' in release_check
    assert '[ "${deployed_task_definition}" != "${EXPECTED_TASK_DEFINITION}" ]' in release_check
    for document in (_ECS_README, _GUIDE):
        assert f"`{_RELEASE_CHECK_STEP}` step found the service stable" in " ".join(
            _move_section(document).split()
        )


def test_both_documents_tell_the_same_move_from_the_release_on() -> None:
    readme_steps, guide_steps = (
        _move_section(document).split("\n2. Release:", 1)[1] for document in (_ECS_README, _GUIDE)
    )

    assert readme_steps == guide_steps
