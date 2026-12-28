"""Tests for the tenant secret copy script, with fake AWS clients only."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path

import boto3.session  # type: ignore[import-untyped]
import pytest
from botocore.exceptions import ClientError  # type: ignore[import-untyped]

from followupboss_mcp.errors import TenantSecretStoreUnavailableError
from followupboss_mcp.hosted_reference import (
    AwsParameterStoreTenantSecretStore,
    ReferenceHostedSecretPayload,
    parameter_name_for_secret_ref,
)

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "copy_tenant_secrets_to_parameter_store.py"
_SPEC = importlib.util.spec_from_file_location("copy_tenant_secrets_to_parameter_store", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
copy_script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = copy_script
_SPEC.loader.exec_module(copy_script)

_REGION = "us-east-1"
_PREFIX = "followupboss/prod/tenants/"
_ARN_START = "arn:aws:secretsmanager:us-east-1:123456789012:secret:"
_ARN_END = "-Xy12Za"
_CALL_SECONDS = 0.01
_CODE = r"[A-Za-z0-9][A-Za-z0-9.]*"
_ALLOWED_LINE = re.compile(
    r"mode: (dry run|apply|apply, at most \d+ writes?)"
    r"|(secrets|parameters there|copied|already there|same|different|failed): \d+"
    rf"|error codes: {_CODE} \d+(, {_CODE} \d+)*"
    rf"|listing failed: {_CODE}"
    r"|RESULT: OK"
    r"|RESULT: NOT DONE \(\d+ without a parameter\)"
    r"|RESULT: NOT DONE \(the secrets could not be listed\)"
)


def _name(credential_id: str) -> str:
    return _PREFIX + credential_id


def _arn(name: str) -> str:
    return f"{_ARN_START}{name}{_ARN_END}"


def _parameter(name: str) -> str:
    return parameter_name_for_secret_ref(name)


def _oauth_text(tag: str, *, expires_at: int = 1_767_225_600) -> str:
    return json.dumps(
        {
            "access_token": f"access-token-{tag}",
            "refresh_token": f"refresh-token-{tag}",
            "access_token_expires_at": expires_at,
        },
        sort_keys=True,
    )


def _client_error(code: str, operation: str, message: str) -> Exception:
    error: Exception = ClientError({"Error": {"Code": code, "Message": message}}, operation)
    return error


class FakeClock:
    """Monotonic clock that moves only when a call or a sleep spends time."""

    def __init__(self) -> None:
        self.now = 500.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds


class FakeSecretsManager:
    """Secrets Manager stand-in: listing pages and secret reads, nothing else."""

    def __init__(
        self,
        clock: FakeClock,
        secrets: dict[str, str],
        *,
        page_size: int = 2,
        also_listed: Sequence[object] = (),
    ) -> None:
        self.clock = clock
        self.secrets = dict(secrets)
        self.page_size = page_size
        self.entries: list[object] = [{"ARN": _arn(name), "Name": name} for name in secrets]
        self.entries.extend(also_listed)
        self.list_requests: list[dict[str, object]] = []
        self.read_ids: list[str] = []
        self.read_errors: dict[str, Exception] = {}
        self.responses: dict[str, object] = {}
        self.list_error: Exception | None = None
        self.list_error_on_call = 1

    def list_secrets(self, **kwargs: object) -> object:
        self.list_requests.append(dict(kwargs))
        self.clock.now += _CALL_SECONDS
        if self.list_error is not None and len(self.list_requests) == self.list_error_on_call:
            raise self.list_error
        token = kwargs.get("NextToken")
        start = 0 if token is None else int(str(token).removeprefix("page-"))
        page: dict[str, object] = {"SecretList": self.entries[start : start + self.page_size]}
        if start + self.page_size < len(self.entries):
            page["NextToken"] = f"page-{start + self.page_size}"
        return page

    def get_secret_value(self, **kwargs: object) -> object:
        secret_id = str(kwargs["SecretId"])
        self.read_ids.append(secret_id)
        self.clock.now += _CALL_SECONDS
        name = secret_id.removeprefix(_ARN_START).removesuffix(_ARN_END)
        if name in self.read_errors:
            raise self.read_errors[name]
        if name in self.responses:
            return self.responses[name]
        return {"ARN": _arn(name), "Name": name, "SecretString": self.secrets[name]}


class FakeParameterStore:
    """Parameter Store stand-in that refuses to overwrite without Overwrite=True."""

    def __init__(self, clock: FakeClock, parameters: dict[str, str] | None = None) -> None:
        self.clock = clock
        self.parameters = dict(parameters or {})
        self.get_requests: list[dict[str, object]] = []
        self.get_times: list[float] = []
        self.put_requests: list[dict[str, object]] = []
        self.put_times: list[float] = []
        self.get_errors: dict[tuple[str, bool], Exception] = {}
        self.decrypted_responses: dict[str, object] = {}
        self.put_errors: dict[str, Exception] = {}
        self.written_by_server_before_put: dict[str, str] = {}

    def get_parameter(self, **kwargs: object) -> object:
        self.get_requests.append(dict(kwargs))
        self.get_times.append(self.clock.now)
        self.clock.now += _CALL_SECONDS
        name = str(kwargs["Name"])
        decrypt = kwargs["WithDecryption"] is True
        if (name, decrypt) in self.get_errors:
            raise self.get_errors[(name, decrypt)]
        if name not in self.parameters:
            raise _client_error("ParameterNotFound", "GetParameter", f"Parameter {name} not found.")
        if decrypt and name in self.decrypted_responses:
            return self.decrypted_responses[name]
        value = self.parameters[name] if decrypt else "AQICAHencryptedblob"
        return {"Parameter": {"Name": name, "Type": "SecureString", "Value": value}}

    def put_parameter(self, **kwargs: object) -> object:
        self.put_requests.append(dict(kwargs))
        self.put_times.append(self.clock.now)
        self.clock.now += _CALL_SECONDS
        name = str(kwargs["Name"])
        if name in self.written_by_server_before_put:
            self.parameters[name] = self.written_by_server_before_put.pop(name)
        if name in self.put_errors:
            raise self.put_errors[name]
        if name in self.parameters and kwargs["Overwrite"] is not True:
            raise _client_error(
                "ParameterAlreadyExists", "PutParameter", f"The parameter {name} already exists."
            )
        self.parameters[name] = str(kwargs["Value"])
        return {"Version": 1, "Tier": "Standard"}


class RefusingFallback:
    """Old-store stand-in that fails the test when the reader falls back to it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_secret_payload(self, secret_ref: str) -> ReferenceHostedSecretPayload:
        self.calls.append(secret_ref)
        raise AssertionError("the reader must find the copied parameter")


def _run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clock: FakeClock,
    secrets_manager: FakeSecretsManager,
    parameter_store: FakeParameterStore,
    *extra_args: str,
) -> tuple[int, list[str], str]:
    """Run the script's main with fake clients; return exit code, stdout lines and stderr."""
    regions: list[str] = []

    def fake_build_clients(region: str) -> tuple[FakeSecretsManager, FakeParameterStore]:
        regions.append(region)
        return secrets_manager, parameter_store

    monkeypatch.setattr(copy_script, "build_clients", fake_build_clients)
    code: int = copy_script.main(
        ["--region", _REGION, "--prefix", _PREFIX, *extra_args],
        clock=clock.monotonic,
        sleep=clock.sleep,
    )
    captured = capsys.readouterr()
    assert regions == [_REGION]
    return code, captured.out.splitlines(), captured.err


def test_dry_run_reads_every_page_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name(f"cred-{tag}") for tag in ("a1", "b2", "c3", "d4", "e5")]
    secrets = {name: _oauth_text(name[-2:]) for name in names}
    outside = "followupboss/prod/tenants-old/cred-z9"
    secrets_manager = FakeSecretsManager(
        clock, secrets, page_size=2, also_listed=[{"ARN": _arn(outside), "Name": outside}]
    )
    parameter_store = FakeParameterStore(
        clock,
        {
            _parameter(names[0]): secrets[names[0]],
            _parameter(names[3]): secrets[names[3]],
        },
    )
    before = dict(parameter_store.parameters)

    code, lines, err = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store)

    assert code == 1
    assert err == ""
    assert lines == [
        "mode: dry run",
        "secrets: 5",
        "parameters there: 2",
        "copied: 0",
        "already there: 0",
        "same: 2",
        "different: 0",
        "failed: 0",
        "RESULT: NOT DONE (3 without a parameter)",
    ]
    assert parameter_store.put_requests == []
    assert parameter_store.parameters == before
    assert [request.get("NextToken") for request in secrets_manager.list_requests] == [
        None,
        "page-2",
        "page-4",
    ]
    for request in secrets_manager.list_requests:
        assert request["Filters"] == [{"Key": "name", "Values": [_PREFIX]}]
        assert request["MaxResults"] == 100
    assert [
        (request["Name"], request["WithDecryption"]) for request in parameter_store.get_requests
    ] == [(_parameter(name), False) for name in names] + [
        (_parameter(name), True) for name in names
    ]
    assert secrets_manager.read_ids == [_arn(names[0]), _arn(names[3])]


def test_dry_run_with_a_limit_still_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    secrets = {_name("cred-a1"): _oauth_text("a1")}
    parameter_store = FakeParameterStore(clock)

    code, lines, _ = _run(
        monkeypatch,
        capsys,
        clock,
        FakeSecretsManager(clock, secrets),
        parameter_store,
        "--limit",
        "5",
    )

    assert code == 1
    assert lines[0] == "mode: dry run"
    assert lines[-1] == "RESULT: NOT DONE (1 without a parameter)"
    assert parameter_store.put_requests == []
    assert parameter_store.parameters == {}


def test_apply_copies_only_missing_parameters_and_never_overwrites(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name("cred-a1"), _name("cred-b2"), _name("cred-c3")]
    secrets = {name: _oauth_text(name[-2:]) for name in names}
    newer = _oauth_text("b2-after-refresh", expires_at=1_767_229_200)
    parameter_store = FakeParameterStore(clock, {_parameter(names[1]): newer})

    code, lines, err = _run(
        monkeypatch,
        capsys,
        clock,
        FakeSecretsManager(clock, secrets),
        parameter_store,
        "--apply",
    )

    assert code == 0
    assert err == ""
    assert lines == [
        "mode: apply",
        "secrets: 3",
        "parameters there: 1",
        "copied: 2",
        "already there: 0",
        "same: 2",
        "different: 1",
        "failed: 0",
        "RESULT: OK",
    ]
    assert parameter_store.put_requests == [
        {
            "Name": _parameter(name),
            "Value": secrets[name],
            "Type": "SecureString",
            "Overwrite": False,
            "Tier": "Intelligent-Tiering",
        }
        for name in (names[0], names[2])
    ]
    assert parameter_store.parameters[_parameter(names[1])] == newer


def test_parameter_already_exists_counts_as_already_there_and_the_newer_one_stays(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    name = _name("cred-a1")
    server_text = _oauth_text("a1-written-by-the-server", expires_at=1_767_229_200)
    parameter_store = FakeParameterStore(clock)
    parameter_store.written_by_server_before_put[_parameter(name)] = server_text

    code, lines, _ = _run(
        monkeypatch,
        capsys,
        clock,
        FakeSecretsManager(clock, {name: _oauth_text("a1")}),
        parameter_store,
        "--apply",
    )

    assert code == 0
    assert lines == [
        "mode: apply",
        "secrets: 1",
        "parameters there: 0",
        "copied: 0",
        "already there: 1",
        "same: 0",
        "different: 1",
        "failed: 0",
        "RESULT: OK",
    ]
    assert [request["Overwrite"] for request in parameter_store.put_requests] == [False]
    assert parameter_store.parameters == {_parameter(name): server_text}


def test_one_failed_secret_does_not_stop_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name(f"cred-{tag}") for tag in ("a1", "b2", "c3", "d4")]
    secrets = {name: _oauth_text(name[-2:]) for name in names}
    secrets_manager = FakeSecretsManager(clock, secrets)
    parameter_store = FakeParameterStore(clock)
    parameter_store.get_errors[(_parameter(names[0]), False)] = _client_error(
        "ThrottlingException", "GetParameter", "Rate exceeded"
    )
    secrets_manager.read_errors[names[1]] = _client_error(
        "AccessDeniedException", "GetSecretValue", f"not authorized on {_arn(names[1])}"
    )
    parameter_store.put_errors[_parameter(names[2])] = _client_error(
        "InternalServerError", "PutParameter", f"internal error for {_parameter(names[2])}"
    )

    code, lines, _ = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 1
    assert lines == [
        "mode: apply",
        "secrets: 4",
        "parameters there: 0",
        "copied: 1",
        "already there: 0",
        "same: 1",
        "different: 0",
        "failed: 3",
        "error codes: AccessDeniedException 1, InternalServerError 1, ThrottlingException 1",
        "RESULT: NOT DONE (3 without a parameter)",
    ]
    assert [request["Name"] for request in parameter_store.put_requests] == [
        _parameter(names[2]),
        _parameter(names[3]),
    ]
    assert parameter_store.parameters == {_parameter(names[3]): secrets[names[3]]}


def test_limit_caps_the_writes_and_a_second_run_copies_the_rest(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name(f"cred-{number}") for number in range(5)]
    secrets = {name: _oauth_text(name[-1:]) for name in names}
    secrets_manager = FakeSecretsManager(clock, secrets)
    parameter_store = FakeParameterStore(clock)

    code, lines, _ = _run(
        monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply", "--limit", "2"
    )

    assert code == 1
    assert lines == [
        "mode: apply, at most 2 writes",
        "secrets: 5",
        "parameters there: 0",
        "copied: 2",
        "already there: 0",
        "same: 2",
        "different: 0",
        "failed: 0",
        "RESULT: NOT DONE (3 without a parameter)",
    ]
    assert [request["Name"] for request in parameter_store.put_requests] == [
        _parameter(names[0]),
        _parameter(names[1]),
    ]

    code, lines, _ = _run(
        monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply", "--limit", "1"
    )

    assert code == 1
    assert lines[0] == "mode: apply, at most 1 write"
    assert lines[2:4] == ["parameters there: 2", "copied: 1"]
    assert lines[-1] == "RESULT: NOT DONE (2 without a parameter)"

    code, lines, _ = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 0
    assert lines[2:4] == ["parameters there: 3", "copied: 2"]
    assert lines[-1] == "RESULT: OK"
    assert len(parameter_store.put_requests) == 5
    assert parameter_store.parameters == {_parameter(name): secrets[name] for name in names}


def test_write_pace_stays_under_three_writes_a_second(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name(f"cred-{number:02d}") for number in range(12)]
    secrets = {name: _oauth_text(name[-2:]) for name in names}
    parameter_store = FakeParameterStore(clock)

    code, lines, _ = _run(
        monkeypatch,
        capsys,
        clock,
        FakeSecretsManager(clock, secrets, page_size=5),
        parameter_store,
        "--apply",
    )

    assert code == 0
    assert lines[3] == "copied: 12"
    write_times = parameter_store.put_times
    assert len(write_times) == 12
    write_gaps = [later - earlier for earlier, later in pairwise(write_times)]
    assert min(write_gaps) >= copy_script.SECONDS_BETWEEN_WRITES - 1e-9
    assert min(write_gaps) >= 0.6 - 1e-9
    assert all(write_times[index + 2] - write_times[index] > 1.0 for index in range(10))
    assert (len(write_times) - 1) / (write_times[-1] - write_times[0]) < 3
    read_gaps = [later - earlier for earlier, later in pairwise(parameter_store.get_times)]
    assert min(read_gaps) >= copy_script.SECONDS_BETWEEN_PARAMETER_READS - 1e-9
    assert min(read_gaps) >= 0.1 - 1e-9
    assert clock.sleeps


def test_exit_code_0_when_every_secret_has_a_parameter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name("cred-a1"), _name("cred-b2")]
    secrets = {name: _oauth_text(name[-2:]) for name in names}
    parameter_store = FakeParameterStore(clock, {_parameter(name): secrets[name] for name in names})
    cases: list[tuple[str, ...]] = [(), ("--apply",)]

    for extra_args in cases:
        code, lines, err = _run(
            monkeypatch,
            capsys,
            clock,
            FakeSecretsManager(clock, secrets),
            parameter_store,
            *extra_args,
        )

        assert code == 0
        assert err == ""
        assert lines[1:] == [
            "secrets: 2",
            "parameters there: 2",
            "copied: 0",
            "already there: 0",
            "same: 2",
            "different: 0",
            "failed: 0",
            "RESULT: OK",
        ]
    assert parameter_store.put_requests == []


def test_no_secret_below_the_prefix_is_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()

    code, lines, _ = _run(
        monkeypatch,
        capsys,
        clock,
        FakeSecretsManager(clock, {}),
        FakeParameterStore(clock),
        "--apply",
    )

    assert code == 0
    assert lines[1] == "secrets: 0"
    assert lines[-1] == "RESULT: OK"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--region", _REGION],
        ["--prefix", _PREFIX],
        ["--region", _REGION, "--prefix", _PREFIX, "--limit", "0"],
        ["--region", _REGION, "--prefix", _PREFIX, "--limit", "-3"],
        ["--region", _REGION, "--prefix", _PREFIX, "--limit", "two"],
        ["--region", _REGION, "--prefix", "/"],
        ["--region", _REGION, "--prefix", "   "],
        ["--region", _REGION, "--prefix", "!followupboss/prod/tenants/"],
        ["--region", _REGION, "--prefix", "followupboss/prod tenants/"],
        ["--region", "US East 1", "--prefix", _PREFIX],
        ["--region", "", "--prefix", _PREFIX],
        ["--region", _REGION, "--prefix", _PREFIX, "--apply=yes"],
        ["--region", _REGION, "--prefix", _PREFIX, "--overwrite"],
        ["--region", _REGION, "--prefix", _PREFIX, "--app"],
    ],
)
def test_wrong_usage_exits_2_before_any_aws_client(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    built: list[str] = []

    def recording_build_clients(region: str) -> tuple[object, object]:
        built.append(region)
        return object(), object()

    monkeypatch.setattr(copy_script, "build_clients", recording_build_clients)

    code: int = copy_script.main(argv)

    captured = capsys.readouterr()
    assert code == 2
    assert built == []
    assert captured.out == ""
    assert "usage:" in captured.err


def test_prefix_without_its_trailing_slash_gets_one_like_the_server_setting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    inside = _name("cred-a1")
    outside = "followupboss/prod/tenants-old/cred-a1"
    secrets_manager = FakeSecretsManager(clock, {inside: _oauth_text("a1")})
    secrets_manager.entries.append({"ARN": _arn(outside), "Name": outside})
    parameter_store = FakeParameterStore(clock)
    monkeypatch.setattr(
        copy_script, "build_clients", lambda region: (secrets_manager, parameter_store)
    )

    code: int = copy_script.main(
        ["--region", f" {_REGION} ", "--prefix", " followupboss/prod/tenants "],
        clock=clock.monotonic,
        sleep=clock.sleep,
    )

    assert code == 1
    assert capsys.readouterr().out.splitlines()[1] == "secrets: 1"
    assert secrets_manager.list_requests[0]["Filters"] == [{"Key": "name", "Values": [_PREFIX]}]
    assert [request["Name"] for request in parameter_store.get_requests] == [
        _parameter(inside),
        _parameter(inside),
    ]


def test_a_prefix_that_starts_with_a_slash_keeps_one_slash_in_the_parameter_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    name = "/" + _name("cred-s1")
    secrets_manager = FakeSecretsManager(clock, {name: _oauth_text("s1")})
    parameter_store = FakeParameterStore(clock)
    monkeypatch.setattr(
        copy_script, "build_clients", lambda region: (secrets_manager, parameter_store)
    )

    code: int = copy_script.main(
        ["--region", _REGION, "--prefix", "/" + _PREFIX, "--apply"],
        clock=clock.monotonic,
        sleep=clock.sleep,
    )

    assert code == 0
    assert capsys.readouterr().out.splitlines()[-1] == "RESULT: OK"
    assert [request["Name"] for request in parameter_store.put_requests] == [
        "/followupboss/prod/tenants/cred-s1"
    ]
    assert list(parameter_store.parameters) == ["/followupboss/prod/tenants/cred-s1"]


def test_help_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    code: int = copy_script.main(["--help"])

    captured = capsys.readouterr()
    assert code == 0
    assert "--apply" in captured.out
    assert "--limit" in captured.out


def test_wrong_usage_exits_2_when_run_as_a_program() -> None:
    completed = subprocess.run(
        [sys.executable, str(_SCRIPT), "--region", _REGION],
        cwd=_ROOT,
        capture_output=True,
        check=False,
        text=True,
        timeout=300,
    )

    assert completed.returncode == 2
    assert completed.stdout == ""
    assert "usage:" in completed.stderr
    assert "--prefix" in completed.stderr
    assert "Traceback" not in completed.stderr


def test_client_creation_failure_exits_2_with_the_code_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class ProfileNotFoundError(Exception):
        """Stand-in for the botocore error of a missing profile."""

    def failing_build_clients(region: str) -> object:
        raise ProfileNotFoundError(
            "The config profile (tenant-admin-123456789012) could not be found"
        )

    monkeypatch.setattr(copy_script, "build_clients", failing_build_clients)

    code: int = copy_script.main(["--region", _REGION, "--prefix", _PREFIX, "--apply"])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.out == ""
    assert captured.err == "ERROR: the AWS clients could not be created (ProfileNotFoundError).\n"


def test_build_clients_makes_one_secrets_manager_and_one_ssm_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[tuple[str, str]] = []

    class FakeSession:
        def client(self, service_name: str, *, region_name: str) -> object:
            created.append((service_name, region_name))
            return f"{service_name}-client"

    monkeypatch.setattr(boto3.session, "Session", FakeSession)

    clients = copy_script.build_clients("eu-west-1")

    assert clients == ("secretsmanager-client", "ssm-client")
    assert created == [("secretsmanager", "eu-west-1"), ("ssm", "eu-west-1")]


def test_listing_failure_on_a_later_page_stops_before_any_other_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name(f"cred-{number}") for number in range(5)]
    secrets_manager = FakeSecretsManager(clock, {name: _oauth_text(name) for name in names})
    secrets_manager.list_error = _client_error(
        "AccessDeniedException",
        "ListSecrets",
        "User: arn:aws:iam::123456789012:user/operator is not authorized to perform ListSecrets",
    )
    secrets_manager.list_error_on_call = 2
    parameter_store = FakeParameterStore(clock)

    code, lines, err = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 1
    assert err == ""
    assert lines == [
        "mode: apply",
        "listing failed: AccessDeniedException",
        "RESULT: NOT DONE (the secrets could not be listed)",
    ]
    assert len(secrets_manager.list_requests) == 2
    assert secrets_manager.read_ids == []
    assert parameter_store.get_requests == []
    assert parameter_store.put_requests == []


class ScriptedListing:
    """Secrets Manager stand-in that answers the listing with scripted pages."""

    def __init__(self, pages: list[object]) -> None:
        self.pages = pages

    def list_secrets(self, **kwargs: object) -> object:
        return self.pages.pop(0)

    def get_secret_value(self, **kwargs: object) -> object:
        raise AssertionError("no secret may be read after a failed listing")


@pytest.mark.parametrize(
    "pages",
    [
        ["not a page"],
        [{"SecretList": "not a list"}],
        [{"SecretList": [], "NextToken": 7}],
        [{"SecretList": [], "NextToken": "again"}, {"SecretList": [], "NextToken": "again"}],
    ],
)
def test_unexpected_listing_pages_count_as_a_failed_listing(
    pages: list[object], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    parameter_store = FakeParameterStore(clock)

    def fake_build_clients(region: str) -> tuple[ScriptedListing, FakeParameterStore]:
        return ScriptedListing(pages), parameter_store

    monkeypatch.setattr(copy_script, "build_clients", fake_build_clients)

    code: int = copy_script.main(["--region", _REGION, "--prefix", _PREFIX, "--apply"])

    assert code == 1
    assert capsys.readouterr().out.splitlines() == [
        "mode: apply",
        "listing failed: UnexpectedResponse",
        "RESULT: NOT DONE (the secrets could not be listed)",
    ]
    assert parameter_store.get_requests == []


def test_an_empty_page_token_ends_the_listing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = ScriptedListing([{"SecretList": [], "NextToken": ""}, "never asked for"])
    parameter_store = FakeParameterStore(FakeClock())
    monkeypatch.setattr(copy_script, "build_clients", lambda region: (listing, parameter_store))

    code: int = copy_script.main(["--region", _REGION, "--prefix", _PREFIX])

    assert code == 0
    assert capsys.readouterr().out.splitlines()[1:2] == ["secrets: 0"]
    assert listing.pages == ["never asked for"]


def test_listing_keeps_only_tenant_secrets_below_the_prefix_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    with_arn = _name("cred-a1")
    without_arn = _name("cred-b2")
    secrets = {with_arn: _oauth_text("a1")}
    secrets_manager = FakeSecretsManager(
        clock,
        secrets,
        page_size=3,
        also_listed=[
            "not an entry",
            {"ARN": _arn("other")},
            {"Name": 7},
            {"ARN": _arn("other/cred-c3"), "Name": "other/cred-c3"},
            {
                "ARN": _arn("followupboss/prod/tenants-old/x"),
                "Name": "followupboss/prod/tenants-old/x",
            },
            {"ARN": _arn(with_arn), "Name": with_arn},
            {"Name": without_arn},
        ],
    )
    secrets_manager.secrets[without_arn] = _oauth_text("b2")
    parameter_store = FakeParameterStore(clock)

    code, lines, _ = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 0
    assert lines[1:4] == ["secrets: 2", "parameters there: 0", "copied: 2"]
    assert [request["Name"] for request in parameter_store.put_requests] == [
        _parameter(with_arn),
        _parameter(without_arn),
    ]
    assert secrets_manager.read_ids[:2] == [_arn(with_arn), without_arn]


def test_secret_texts_the_server_could_not_read_are_not_copied(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    as_bytes, as_view, bad_bytes, no_text, odd, refused = (
        _name(f"cred-{tag}") for tag in ("bytes", "view", "badbytes", "notext", "odd", "refused")
    )
    secrets = {name: _oauth_text(name[-3:]) for name in (as_bytes, as_view)}
    secrets_manager = FakeSecretsManager(clock, secrets, page_size=4)
    for name in (bad_bytes, no_text, odd, refused):
        secrets_manager.entries.append({"ARN": _arn(name), "Name": name})
    secrets_manager.responses[as_bytes] = {"SecretBinary": secrets[as_bytes].encode()}
    secrets_manager.responses[as_view] = {"SecretBinary": memoryview(secrets[as_view].encode())}
    secrets_manager.responses[bad_bytes] = {"SecretBinary": b"\xff\xfe refresh-token-badbytes"}
    secrets_manager.responses[no_text] = {"Name": no_text}
    secrets_manager.responses[odd] = ["not", "a", "response"]
    secrets_manager.responses[refused] = {
        "SecretString": json.dumps(
            {"api_key": "api-key-refused", "access_token": "access-token-refused"}
        )
    }
    parameter_store = FakeParameterStore(clock)

    code, lines, _ = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 1
    assert lines == [
        "mode: apply",
        "secrets: 6",
        "parameters there: 0",
        "copied: 2",
        "already there: 0",
        "same: 2",
        "different: 0",
        "failed: 4",
        "error codes: InvalidSecretText 3, UnexpectedResponse 1",
        "RESULT: NOT DONE (4 without a parameter)",
    ]
    assert parameter_store.parameters == {
        _parameter(as_bytes): secrets[as_bytes],
        _parameter(as_view): secrets[as_view],
    }


def test_comparison_at_the_end_reads_both_stores(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    reordered, refused, no_value, broken_secret, unreadable_secret, deep_secret = (
        _name(f"cred-{tag}")
        for tag in ("reordered", "refused", "novalue", "broken", "unreadable", "deep")
    )
    names = [reordered, refused, no_value, broken_secret, unreadable_secret, deep_secret]
    secrets = {name: _oauth_text(name[-4:]) for name in names}
    secrets[broken_secret] = '{"access_token": "access-token-broken"'
    secrets[deep_secret] = "[" * 50_000 + "]" * 50_000
    parameters = {_parameter(name): _oauth_text(name[-4:]) for name in names}
    reversed_fields = dict(reversed(list(json.loads(secrets[reordered]).items())))
    parameters[_parameter(reordered)] = json.dumps(reversed_fields, indent=2)
    assert parameters[_parameter(reordered)] != secrets[reordered]
    parameters[_parameter(refused)] = json.dumps({"refresh_token": "refresh-token-refused"})
    secrets_manager = FakeSecretsManager(clock, secrets)
    secrets_manager.read_errors[unreadable_secret] = _client_error(
        "AccessDeniedException", "GetSecretValue", f"denied for {_arn(unreadable_secret)}"
    )
    parameter_store = FakeParameterStore(clock, parameters)
    parameter_store.decrypted_responses[_parameter(no_value)] = {"Parameter": {"Name": "x"}}

    code, lines, _ = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 1
    assert lines == [
        "mode: apply",
        "secrets: 6",
        "parameters there: 6",
        "copied: 0",
        "already there: 0",
        "same: 1",
        "different: 2",
        "failed: 3",
        "error codes: AccessDeniedException 1, InvalidParameterText 1, UnexpectedResponse 1",
        "RESULT: NOT DONE (2 without a parameter)",
    ]
    assert parameter_store.put_requests == []


async def test_a_parameter_the_server_cannot_read_counts_as_without_a_parameter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    readable, unreadable = _name("cred-a1"), _name("cred-b2")
    secrets = {name: _oauth_text(name[-2:]) for name in (readable, unreadable)}
    broken_text = '{"access_token": "access-token-b2"'
    parameter_store = FakeParameterStore(
        clock, {_parameter(readable): secrets[readable], _parameter(unreadable): broken_text}
    )

    for extra_args in ((), ("--apply",)):
        code, lines, err = _run(
            monkeypatch,
            capsys,
            clock,
            FakeSecretsManager(clock, secrets),
            parameter_store,
            *extra_args,
        )

        assert code == 1
        assert err == ""
        assert lines[1:] == [
            "secrets: 2",
            "parameters there: 2",
            "copied: 0",
            "already there: 0",
            "same: 1",
            "different: 0",
            "failed: 1",
            "error codes: InvalidParameterText 1",
            "RESULT: NOT DONE (1 without a parameter)",
        ]
    assert parameter_store.put_requests == []
    assert parameter_store.parameters[_parameter(unreadable)] == broken_text
    fallback = RefusingFallback()
    reader = AwsParameterStoreTenantSecretStore(
        region_name=_REGION,
        secret_prefix=_PREFIX,
        fallback=fallback,
        ssm_client=parameter_store,
    )
    with pytest.raises(TenantSecretStoreUnavailableError):
        await reader.get_secret_payload(unreadable)
    assert fallback.calls == []


def test_printable_codes_never_carry_a_message() -> None:
    class _OddError(Exception):
        pass

    class NumberCodeError(Exception):
        response = {"Error": {"Code": 7}}

    assert copy_script._printable_code(_client_error("403", "GetParameter", "Forbidden")) == "403"
    assert (
        copy_script._printable_code(
            _client_error("Denied: arn:aws:ssm:us-east-1:123456789012:x", "GetParameter", "m")
        )
        == "ClientError"
    )
    assert copy_script._printable_code(RuntimeError("refresh-token-x")) == "RuntimeError"
    assert copy_script._printable_code(_OddError("refresh-token-x")) == "Error"
    assert copy_script._printable_code(NumberCodeError("refresh-token-x")) == "NumberCodeError"


def test_no_output_line_holds_a_name_a_reference_a_token_or_an_aws_error_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    ids = ["cred-7c1f2a", "cred-88b0e1", "cred-5d2a9c", "cred-a0f3b7", "cred-19e4d6", "cred-c6b2f8"]
    names = [_name(credential_id) for credential_id in ids]
    secrets = {name: _oauth_text(name[-6:]) for name in names}
    parameters = {_parameter(names[5]): _oauth_text("server-copy-c6b2f8")}
    secrets_manager = FakeSecretsManager(clock, secrets)
    parameter_store = FakeParameterStore(clock, parameters)
    messages = [
        f"Rate exceeded for {_parameter(names[0])} {secrets[names[0]]}",
        f"User arn:aws:iam::123456789012:role/admin is not authorized for {_arn(names[1])}",
        f"KMS key for {_parameter(names[2])} refused the request",
        f"socket closed while sending {secrets[names[3]]}",
        f"no decrypt permission for {_parameter(names[4])} in account 123456789012",
        f"secret {names[5]} is being rotated",
    ]
    parameter_store.get_errors[(_parameter(names[0]), False)] = _client_error(
        "ThrottlingException", "GetParameter", messages[0]
    )
    secrets_manager.read_errors[names[1]] = _client_error(
        "AccessDeniedException", "GetSecretValue", messages[1]
    )
    parameter_store.put_errors[_parameter(names[2])] = _client_error(
        "KMS.AccessDenied", "PutParameter", messages[2]
    )
    parameter_store.put_errors[_parameter(names[3])] = ConnectionError(messages[3])
    parameter_store.get_errors[(_parameter(names[4]), True)] = _client_error(
        "AccessDeniedException", "GetParameter", messages[4]
    )
    secrets_manager.read_errors[names[5]] = _client_error(
        "Denied for " + names[5], "GetSecretValue", messages[5]
    )

    code, lines, err = _run(monkeypatch, capsys, clock, secrets_manager, parameter_store, "--apply")

    assert code == 1
    assert err == ""
    assert lines == [
        "mode: apply",
        "secrets: 6",
        "parameters there: 1",
        "copied: 1",
        "already there: 0",
        "same: 0",
        "different: 0",
        "failed: 6",
        "error codes: AccessDeniedException 2, ClientError 1, ConnectionError 1, "
        "KMS.AccessDenied 1, ThrottlingException 1",
        "RESULT: NOT DONE (5 without a parameter)",
    ]
    outputs = ["\n".join(lines)]

    listing_secrets_manager = FakeSecretsManager(clock, secrets)
    listing_secrets_manager.list_error = _client_error(
        "AccessDeniedException", "ListSecrets", messages[1]
    )
    code, lines, err = _run(
        monkeypatch, capsys, clock, listing_secrets_manager, FakeParameterStore(clock)
    )
    assert code == 1
    assert err == ""
    outputs.append("\n".join(lines))

    def failing_build_clients(region: str) -> object:
        raise RuntimeError(messages[1])

    monkeypatch.setattr(copy_script, "build_clients", failing_build_clients)
    assert copy_script.main(["--region", _REGION, "--prefix", _PREFIX]) == 2
    captured = capsys.readouterr()
    assert captured.err == "ERROR: the AWS clients could not be created (RuntimeError).\n"
    outputs.append(captured.out)

    for output in outputs:
        for line in output.splitlines():
            assert _ALLOWED_LINE.fullmatch(line), line
        for value in [
            *ids,
            *names,
            *(_arn(name) for name in names),
            *(_parameter(name) for name in names),
            *secrets.values(),
            *parameters.values(),
            *messages,
            "access-token-",
            "refresh-token-",
            "123456789012",
            _PREFIX,
            "followupboss",
        ]:
            assert value not in output


async def test_the_hosted_reader_finds_exactly_what_the_script_wrote(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = FakeClock()
    names = [_name("cred-7c1f2a"), _name("cred-AbC123"), _name("team-4/cred-9")]
    secrets = {name: _oauth_text(str(index)) for index, name in enumerate(names)}
    parameter_store = FakeParameterStore(clock)

    code, _, _ = _run(
        monkeypatch,
        capsys,
        clock,
        FakeSecretsManager(clock, secrets),
        parameter_store,
        "--apply",
    )

    assert code == 0
    assert [request["Name"] for request in parameter_store.put_requests] == [
        parameter_name_for_secret_ref(name) for name in names
    ]
    fallback = RefusingFallback()
    reader = AwsParameterStoreTenantSecretStore(
        region_name=_REGION,
        secret_prefix=_PREFIX,
        fallback=fallback,
        ssm_client=parameter_store,
    )
    for name in names:
        expected = ReferenceHostedSecretPayload.model_validate_json(secrets[name])
        assert await reader.get_secret_payload(name) == expected
        assert await reader.get_secret_payload(_arn(name)) == expected
    assert fallback.calls == []


def test_report_lines_print_the_listed_count_as_secrets() -> None:
    lines = copy_script.report_lines(copy_script.CopyReport(listed=7))

    assert lines[0] == "secrets: 7"
    assert lines[-1] == "RESULT: OK"


def test_no_report_field_name_looks_like_a_secret_name() -> None:
    # The report holds counts and printable codes only. A code scan takes a value
    # read from a field named like a secret, a token or a password for one, so a
    # printed count would count as a logged secret.
    names = [field.name for field in dataclasses.fields(copy_script.CopyReport)]
    pattern = re.compile(r"secret|token|pass(wd|word|code|phrase)|cert", re.IGNORECASE)

    assert "listed" in names
    assert [name for name in names if pattern.search(name)] == []
