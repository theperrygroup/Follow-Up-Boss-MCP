"""Tests for keeping hosted tenant credentials in AWS Systems Manager Parameter Store."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import cast

import pytest
from botocore.exceptions import (  # type: ignore[import-untyped]
    ClientError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from pydantic import SecretStr, ValidationError

import followupboss_mcp
import followupboss_mcp.hosted_reference as hosted_reference
from followupboss_mcp.config import FollowUpBossServerSettings, FollowUpBossTenantRuntimeDefaults
from followupboss_mcp.errors import TenantSecretStoreUnavailableError
from followupboss_mcp.hosted_oauth import (
    FollowUpBossOAuthClient,
    FollowUpBossOAuthIdentity,
    FollowUpBossOAuthTokenPayload,
)
from followupboss_mcp.hosted_reference import (
    AwsParameterStoreHostedOAuthSecretWriter,
    AwsParameterStoreTenantSecretStore,
    AwsSecretsManagerHostedOAuthSecretWriter,
    AwsSecretsManagerTenantSecretStore,
    FollowUpBossHostedDeploymentSettings,
    FollowUpBossTenantOAuthRefresher,
    HostedOAuthSecretWriter,
    HostedTenantSecretStore,
    PostgresAwsHostedOAuthTenantProvisioner,
    PostgresAwsTenantStore,
    ReferenceHostedSecretPayload,
    aws_error_code,
    create_reference_hosted_server,
    parameter_name_for_secret_ref,
)

REGION = "us-east-1"
PREFIX = "followupboss/prod/tenants/"
PREFIX_WITHOUT_SLASH = PREFIX.rstrip("/")
ARN_START = "arn:aws:secretsmanager:us-east-1:123456789012:secret:"
SECRET_NAME = PREFIX + "cred-1"
SECRET_ARN = ARN_START + SECRET_NAME + "-AbC123"
PARAMETER_NAME = "/" + SECRET_NAME
UNAVAILABLE = "Tenant secret store is unavailable."
LOGGER_NAME = "followupboss_mcp.hosted_reference"
BACKEND_VARIABLE = "FOLLOWUPBOSS_TENANT_SECRET_BACKEND"
AWS_MESSAGE = "AWS-MESSAGE-TEXT"
OAUTH_FIELDS: dict[str, object] = {
    "access_token": "access-token-value",
    "access_token_expires_at": 4600,
    "refresh_token": "refresh-token-value",
    "system_key": "system-key-value",
}
OAUTH_TEXT = json.dumps(OAUTH_FIELDS, sort_keys=True)
# Words that must never reach a log line: names, references, the account, tokens, AWS messages.
SECRET_WORDS = (
    SECRET_NAME,
    SECRET_ARN,
    PARAMETER_NAME,
    "cred-1",
    "followupboss/prod",
    "123456789012",
    "access-token-value",
    "refresh-token-value",
    "system-key-value",
    AWS_MESSAGE,
)
SETTINGS_FIELDS: dict[str, object] = {
    "issuer_url": "https://issuer.example.com",
    "resource_server_url": "https://mcp.example.com/mcp",
    "tenant_database_url": "postgresql://app@db.example.com:5432/fub",
    "tenant_secret_prefix": PREFIX,
    "tenant_secret_region": REGION,
    "redis_url": "redis://cache.example.com:6379/0",
}
SETTINGS_ENVIRONMENT = {
    "FOLLOWUPBOSS_HOSTED_ISSUER_URL": "https://issuer.example.com",
    "FOLLOWUPBOSS_HOSTED_RESOURCE_SERVER_URL": "https://mcp.example.com/mcp",
    "FOLLOWUPBOSS_TENANT_DATABASE_URL": "postgresql://app@db.example.com:5432/fub",
    "FOLLOWUPBOSS_TENANT_SECRET_PREFIX": PREFIX,
    "FOLLOWUPBOSS_TENANT_SECRET_REGION": REGION,
    "FOLLOWUPBOSS_REDIS_URL": "redis://cache.example.com:6379/0",
}
OAUTH_SETTINGS: dict[str, object] = {
    "oauth_enabled": True,
    "fub_oauth_client_id": "fub-client",
    "fub_oauth_client_secret": "fub-client-secret",
    "fub_oauth_callback_url": "https://mcp.example.com/oauth/follow-up-boss/callback",
}

Journal = list[tuple[str, dict[str, object]]]
ErrorFactory = Callable[[], Exception]


def client_error(code: str, operation_name: str, message: str = AWS_MESSAGE) -> Exception:
    """Return botocore's ClientError carrying one AWS error code."""
    error: Exception = ClientError({"Error": {"Code": code, "Message": message}}, operation_name)
    return error


class ShapedError(Exception):
    """An error with the response shape of botocore's ClientError, but of another class."""

    def __init__(self, response: object) -> None:
        """Keep the response the way botocore keeps it."""
        super().__init__(AWS_MESSAGE)
        self.response = response


class RaisingResponseError(Exception):
    """An error whose response attribute raises when it is read."""

    @property
    def response(self) -> object:
        """Fail on every read."""
        raise ValueError("the response cannot be read")


class LyingCode(str):
    """An error code text whose comparisons lie and whose hash and truth value raise."""

    def __eq__(self, other: object) -> bool:
        """Claim to equal anything."""
        return True

    def __ne__(self, other: object) -> bool:
        """Claim to differ from nothing."""
        return False

    def __hash__(self) -> int:
        """Refuse to be hashed."""
        raise RuntimeError("a lying code has no hash")

    def __bool__(self) -> bool:
        """Refuse to give a truth value."""
        raise RuntimeError("a lying code has no truth value")


class FallbackError(Exception):
    """An error that only the fallback store raises."""


class FakeParameterStoreClient:
    """In-memory Parameter Store client that records each call and its thread."""

    def __init__(
        self,
        *,
        parameters: Mapping[str, str] | None = None,
        get_response: object | None = None,
        get_error: Exception | None = None,
        put_error: Exception | None = None,
        journal: Journal | None = None,
    ) -> None:
        """Start with the given parameters, canned answers and shared call journal."""
        self.parameters = dict(parameters or {})
        self.get_calls: list[dict[str, object]] = []
        self.put_calls: list[dict[str, object]] = []
        self.threads: list[int] = []
        self.journal: Journal = [] if journal is None else journal
        self._get_response = get_response
        self._get_error = get_error
        self._put_error = put_error

    def get_parameter(self, **kwargs: object) -> object:
        """Answer like GetParameter: the stored value, or ParameterNotFound."""
        self.get_calls.append(dict(kwargs))
        self.threads.append(threading.get_ident())
        self.journal.append(("ssm.get_parameter", dict(kwargs)))
        if self._get_error is not None:
            raise self._get_error
        if self._get_response is not None:
            return self._get_response
        name = str(kwargs["Name"])
        if name not in self.parameters:
            raise client_error("ParameterNotFound", "GetParameter")
        return {
            "Parameter": {
                "Name": name,
                "Type": "SecureString",
                "Value": self.parameters[name],
                "Version": 1,
            }
        }

    def put_parameter(self, **kwargs: object) -> object:
        """Store the value like PutParameter, refusing to overwrite without Overwrite."""
        self.put_calls.append(dict(kwargs))
        self.threads.append(threading.get_ident())
        self.journal.append(("ssm.put_parameter", dict(kwargs)))
        if self._put_error is not None:
            raise self._put_error
        name = str(kwargs["Name"])
        if name in self.parameters and kwargs.get("Overwrite") is not True:
            raise client_error("ParameterAlreadyExists", "PutParameter")
        self.parameters[name] = str(kwargs["Value"])
        return {"Version": 1, "Tier": kwargs.get("Tier")}


class FakeSecretsManagerClient:
    """In-memory Secrets Manager client that records each call and its thread."""

    def __init__(
        self,
        *,
        secrets: Mapping[str, str] | None = None,
        put_error: Exception | None = None,
        journal: Journal | None = None,
    ) -> None:
        """Start with the given secrets, an optional put error and a shared call journal."""
        self.secrets = dict(secrets or {})
        self.get_calls: list[dict[str, object]] = []
        self.put_calls: list[dict[str, object]] = []
        self.create_calls: list[dict[str, object]] = []
        self.threads: list[int] = []
        self.journal: Journal = [] if journal is None else journal
        self._put_error = put_error

    def get_secret_value(self, **kwargs: object) -> object:
        """Answer like GetSecretValue: the stored text, or ResourceNotFoundException."""
        self.get_calls.append(dict(kwargs))
        self.journal.append(("secretsmanager.get_secret_value", dict(kwargs)))
        secret_id = str(kwargs["SecretId"])
        if secret_id not in self.secrets:
            raise client_error("ResourceNotFoundException", "GetSecretValue")
        return {"Name": secret_id, "SecretString": self.secrets[secret_id]}

    def put_secret_value(self, **kwargs: object) -> object:
        """Update an existing secret like PutSecretValue; a missing one is not found."""
        self.put_calls.append(dict(kwargs))
        self.threads.append(threading.get_ident())
        self.journal.append(("secretsmanager.put_secret_value", dict(kwargs)))
        if self._put_error is not None:
            raise self._put_error
        secret_id = str(kwargs["SecretId"])
        if secret_id not in self.secrets:
            raise client_error("ResourceNotFoundException", "PutSecretValue")
        self.secrets[secret_id] = str(kwargs["SecretString"])
        return {"Name": secret_id}

    def create_secret(self, **kwargs: object) -> object:
        """Create a secret like CreateSecret."""
        self.create_calls.append(dict(kwargs))
        self.journal.append(("secretsmanager.create_secret", dict(kwargs)))
        self.secrets[str(kwargs["Name"])] = str(kwargs["SecretString"])
        return {"Name": kwargs["Name"]}


class RecordingFallbackStore:
    """Old-store stand-in that records each reference it is asked for."""

    def __init__(self, *, error: Exception | None = None) -> None:
        """Answer with one fixed payload, or raise the given error."""
        self.payload = ReferenceHostedSecretPayload.model_validate({"api_key": "fallback-key"})
        self.error = error
        self.secret_refs: list[str] = []

    async def get_secret_payload(self, secret_ref: str) -> ReferenceHostedSecretPayload:
        """Record the reference, then answer."""
        self.secret_refs.append(secret_ref)
        if self.error is not None:
            raise self.error
        return self.payload


class FakeFubOAuthClient:
    """Follow Up Boss OAuth client stand-in that hands out new tokens."""

    def __init__(self) -> None:
        """Start with no refresh calls."""
        self.refresh_tokens: list[str] = []

    async def refresh_token(self, *, refresh_token: str) -> FollowUpBossOAuthTokenPayload:
        """Record the refresh token and return new tokens valid for an hour."""
        self.refresh_tokens.append(refresh_token)
        return FollowUpBossOAuthTokenPayload.model_validate(
            {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}
        )


class FakePool:
    """PostgreSQL pool stand-in: every query sees the same row, every statement is kept."""

    def __init__(self, row: Mapping[str, object] | None = None) -> None:
        """Answer every query with `row`."""
        self._row = row
        self.statements: list[tuple[str, tuple[object, ...]]] = []

    async def open(self) -> None:
        """Open nothing."""

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[FakePool]:
        """Act as the connection too."""
        yield self

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[FakePool]:
        """Act as the cursor too."""
        yield self

    async def execute(self, query: str, params: tuple[object, ...]) -> None:
        """Keep the statement."""
        self.statements.append((query, params))

    async def fetchone(self) -> Mapping[str, object] | None:
        """Return the configured row."""
        return self._row

    async def aclose(self) -> None:
        """Close nothing."""


class RecordingHandler(logging.Handler):
    """Logging handler that keeps every record."""

    def __init__(self) -> None:
        """Keep records of every level."""
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record."""
        self.records.append(record)


@pytest.fixture(autouse=True)
def no_backend_in_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep an outside backend variable from changing these tests."""
    monkeypatch.delenv(BACKEND_VARIABLE, raising=False)


@pytest.fixture
def hosted_reference_records() -> Iterator[list[logging.LogRecord]]:
    """Collect every record of the hosted reference logger, whatever the logging setup."""
    logger = logging.getLogger(LOGGER_NAME)
    handler = RecordingHandler()
    previous_level = logger.level
    previous_disabled = logger.disabled
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.disabled = previous_disabled


def parameter_store_reader(
    ssm_client: FakeParameterStoreClient,
    fallback: HostedTenantSecretStore,
    *,
    secret_prefix: str = PREFIX,
) -> AwsParameterStoreTenantSecretStore:
    """Build the Parameter Store reader around fake collaborators."""
    return AwsParameterStoreTenantSecretStore(
        region_name=REGION,
        secret_prefix=secret_prefix,
        fallback=fallback,
        ssm_client=ssm_client,
    )


def parameter_store_writer(
    ssm_client: FakeParameterStoreClient,
    secrets_client: FakeSecretsManagerClient,
    *,
    secret_prefix: str = PREFIX,
) -> AwsParameterStoreHostedOAuthSecretWriter:
    """Build the Parameter Store writer around fake clients."""
    return AwsParameterStoreHostedOAuthSecretWriter(
        region_name=REGION,
        secret_prefix=secret_prefix,
        ssm_client=ssm_client,
        secrets_client=secrets_client,
    )


def oauth_payload() -> ReferenceHostedSecretPayload:
    """Return the OAuth payload whose JSON text is `OAUTH_TEXT`."""
    return ReferenceHostedSecretPayload.model_validate(OAUTH_FIELDS)


def assert_called_off_the_event_loop(threads: list[int]) -> None:
    """Fail unless AWS was called, and only from worker threads."""
    assert threads
    assert threading.get_ident() not in threads


def hosted_settings(**overrides: object) -> FollowUpBossHostedDeploymentSettings:
    """Validate deployment settings from the shared fields plus overrides."""
    return FollowUpBossHostedDeploymentSettings.model_validate({**SETTINGS_FIELDS, **overrides})


def set_settings_environment(monkeypatch: pytest.MonkeyPatch, backend: str | None) -> None:
    """Put the required deployment settings, and optionally the backend, in the environment."""
    for name, value in SETTINGS_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    if backend is not None:
        monkeypatch.setenv(BACKEND_VARIABLE, backend)


def assert_log_free_of_secret_words(record: logging.LogRecord) -> None:
    """Fail when a record carries a name, a reference, a token, an AWS message or a trace."""
    message = record.getMessage()
    for word in SECRET_WORDS:
        assert word not in message
    assert record.exc_info is None
    assert record.exc_text is None
    assert record.stack_info is None


# Section 1: the setting.


def test_backend_setting_defaults_to_secrets_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the setting the deployment keeps Secrets Manager."""
    assert hosted_settings().tenant_secret_backend == "secrets-manager"

    set_settings_environment(monkeypatch, None)
    from_environment = FollowUpBossHostedDeploymentSettings()  # type: ignore[call-arg]
    assert from_environment.tenant_secret_backend == "secrets-manager"


@pytest.mark.parametrize("backend", ["secrets-manager", "parameter-store"])
def test_backend_setting_accepts_its_two_values(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Both values work by field name, by environment name and from the environment."""
    assert hosted_settings(tenant_secret_backend=backend).tenant_secret_backend == backend
    assert hosted_settings(**{BACKEND_VARIABLE: backend}).tenant_secret_backend == backend

    set_settings_environment(monkeypatch, backend)
    from_environment = FollowUpBossHostedDeploymentSettings()  # type: ignore[call-arg]
    assert from_environment.tenant_secret_backend == backend


@pytest.mark.parametrize(
    "backend",
    [
        "",
        " ",
        "Parameter-Store",
        "PARAMETER-STORE",
        "Secrets-Manager",
        " parameter-store",
        "parameter-store ",
        "parameter_store",
        "parameterstore",
        "secretsmanager",
        "ssm",
    ],
)
def test_backend_setting_rejects_any_other_text(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """Any other text, an empty one too, is a validation error of this setting."""
    with pytest.raises(ValidationError, match="(?i)tenant_secret_backend"):
        hosted_settings(tenant_secret_backend=backend)

    set_settings_environment(monkeypatch, backend)
    with pytest.raises(ValidationError, match="(?i)tenant_secret_backend"):
        FollowUpBossHostedDeploymentSettings()  # type: ignore[call-arg]


# Section 2: names.


@pytest.mark.parametrize(
    ("secret_ref", "expected"),
    [
        pytest.param(SECRET_NAME, PARAMETER_NAME, id="plain-name"),
        pytest.param("  " + SECRET_NAME + "  ", PARAMETER_NAME, id="plain-name-with-spaces"),
        pytest.param(PARAMETER_NAME, PARAMETER_NAME, id="plain-name-with-slash"),
        pytest.param(PREFIX + "cred-AbC123", "/" + PREFIX + "cred-AbC123", id="plain-name-not-cut"),
        pytest.param(ARN_START + SECRET_NAME, PARAMETER_NAME, id="arn-without-random-end"),
        pytest.param(SECRET_ARN, PARAMETER_NAME, id="arn-with-random-end"),
        pytest.param(ARN_START + SECRET_NAME + "-abcdef", PARAMETER_NAME, id="arn-letters-end"),
        pytest.param(ARN_START + SECRET_NAME + "-123456", PARAMETER_NAME, id="arn-digits-end"),
        pytest.param("  " + SECRET_ARN + "  ", PARAMETER_NAME, id="arn-with-spaces"),
        pytest.param(
            "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:"
            + SECRET_NAME
            + "-AbC123",
            PARAMETER_NAME,
            id="arn-other-partition",
        ),
        pytest.param(
            ARN_START + PREFIX + "cred-x7Q2zP-AbC123",
            "/" + PREFIX + "cred-x7Q2zP",
            id="arn-only-the-last-end-is-cut",
        ),
        pytest.param(
            ARN_START + SECRET_NAME + "-AbC12",
            "/" + SECRET_NAME + "-AbC12",
            id="arn-five-characters-kept",
        ),
        pytest.param(
            ARN_START + SECRET_NAME + "-AbC1234",
            "/" + SECRET_NAME + "-AbC1234",
            id="arn-seven-characters-kept",
        ),
        pytest.param(
            ARN_START + SECRET_NAME + "-AbC_12",
            "/" + SECRET_NAME + "-AbC_12",
            id="arn-not-letters-or-digits-kept",
        ),
        pytest.param(
            ARN_START + SECRET_NAME + "_AbC123",
            "/" + SECRET_NAME + "_AbC123",
            id="arn-without-dash-kept",
        ),
    ],
)
def test_parameter_name_for_secret_ref(secret_ref: str, expected: str) -> None:
    """A plain name gets a leading slash; an ARN loses its random end first."""
    assert parameter_name_for_secret_ref(secret_ref) == expected


@pytest.mark.parametrize("secret_ref", ["", "   "])
def test_parameter_name_for_secret_ref_refuses_a_blank_reference(secret_ref: str) -> None:
    """A blank reference has no parameter name."""
    with pytest.raises(ValueError):
        parameter_name_for_secret_ref(secret_ref)


OUTSIDE_PREFIX_REFS = [
    pytest.param("other-prefix/cred-1", id="other-name"),
    pytest.param("followupboss/prod/tenants-other/cred-1", id="name-sharing-the-start"),
    pytest.param(ARN_START + "other-prefix/cred-1-AbC123", id="other-arn"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", OUTSIDE_PREFIX_REFS)
async def test_reader_checks_the_prefix_before_any_call(secret_ref: str) -> None:
    """A reference outside the prefix is refused before Parameter Store or the fallback."""
    ssm_client = FakeParameterStoreClient(
        parameters={parameter_name_for_secret_ref(secret_ref): OAUTH_TEXT}
    )
    fallback = RecordingFallbackStore()
    reader = parameter_store_reader(ssm_client, fallback, secret_prefix=PREFIX_WITHOUT_SLASH)

    with pytest.raises(TenantSecretStoreUnavailableError) as raised:
        await reader.get_secret_payload(secret_ref)

    assert str(raised.value) == UNAVAILABLE
    assert ssm_client.journal == []
    assert fallback.secret_refs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", OUTSIDE_PREFIX_REFS)
async def test_writer_checks_the_prefix_before_any_call(secret_ref: str) -> None:
    """A reference outside the prefix is refused before either store is written."""
    journal: Journal = []
    ssm_client = FakeParameterStoreClient(journal=journal)
    secrets_client = FakeSecretsManagerClient(secrets={secret_ref: "previous"}, journal=journal)
    writer = parameter_store_writer(ssm_client, secrets_client, secret_prefix=PREFIX_WITHOUT_SLASH)

    with pytest.raises(TenantSecretStoreUnavailableError) as raised:
        await writer.put_oauth_secret(secret_ref=secret_ref, payload=oauth_payload())

    assert str(raised.value) == UNAVAILABLE
    assert journal == []
    assert secrets_client.secrets == {secret_ref: "previous"}


@pytest.mark.asyncio
async def test_reader_and_writer_refuse_a_blank_reference() -> None:
    """A blank reference fails before any AWS call."""
    journal: Journal = []
    ssm_client = FakeParameterStoreClient(journal=journal)
    secrets_client = FakeSecretsManagerClient(journal=journal)
    fallback = RecordingFallbackStore()

    with pytest.raises(ValueError):
        await parameter_store_reader(ssm_client, fallback).get_secret_payload("   ")
    with pytest.raises(ValueError):
        await parameter_store_writer(ssm_client, secrets_client).put_oauth_secret(
            secret_ref="   ", payload=oauth_payload()
        )

    assert journal == []
    assert fallback.secret_refs == []


# Section 3: reading.


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", [SECRET_NAME, SECRET_ARN], ids=["name", "arn"])
async def test_reader_returns_a_found_parameter_without_the_fallback(secret_ref: str) -> None:
    """A found parameter is read with decryption in a worker thread and returned as it is."""
    ssm_client = FakeParameterStoreClient(parameters={PARAMETER_NAME: OAUTH_TEXT})
    fallback = RecordingFallbackStore()

    payload = await parameter_store_reader(ssm_client, fallback).get_secret_payload(secret_ref)

    assert payload == oauth_payload()
    assert payload.access_token is not None
    assert payload.access_token.get_secret_value() == "access-token-value"
    assert payload.refresh_token is not None
    assert payload.refresh_token.get_secret_value() == "refresh-token-value"
    assert payload.access_token_expires_at == 4600
    assert payload.system_key is not None
    assert payload.system_key.get_secret_value() == "system-key-value"
    assert ssm_client.get_calls == [{"Name": PARAMETER_NAME, "WithDecryption": True}]
    assert_called_off_the_event_loop(ssm_client.threads)
    assert fallback.secret_refs == []


@pytest.mark.asyncio
async def test_reader_normalizes_its_prefix_like_todays_store() -> None:
    """A prefix without its trailing slash still admits references below it."""
    ssm_client = FakeParameterStoreClient(parameters={PARAMETER_NAME: OAUTH_TEXT})
    reader = parameter_store_reader(
        ssm_client, RecordingFallbackStore(), secret_prefix=f"  {PREFIX_WITHOUT_SLASH}  "
    )

    assert await reader.get_secret_payload(SECRET_NAME) == oauth_payload()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param({"Parameter": {"Name": PARAMETER_NAME, "Value": "{not json"}}, id="broken"),
        pytest.param({"Parameter": {"Name": PARAMETER_NAME, "Value": ""}}, id="empty"),
        pytest.param({"Parameter": {"Name": PARAMETER_NAME, "Value": "[]"}}, id="json-list"),
        pytest.param(
            {"Parameter": {"Value": json.dumps({"api_key": "k", "access_token": "a"})}},
            id="two-credentials",
        ),
        pytest.param(
            {"Parameter": {"Value": json.dumps({"refresh_token": "r"})}},
            id="no-credential",
        ),
        pytest.param(
            {"Parameter": {"Value": json.dumps({"api_key": "k", "unknown": 1})}},
            id="unknown-field",
        ),
        pytest.param({"Parameter": {"Name": PARAMETER_NAME, "Value": 7}}, id="number-value"),
        pytest.param({"Parameter": {"Name": PARAMETER_NAME, "Value": None}}, id="none-value"),
        pytest.param(
            {"Parameter": {"Name": PARAMETER_NAME, "Value": OAUTH_TEXT.encode()}},
            id="bytes-value",
        ),
        pytest.param(
            {"Parameter": {"Name": PARAMETER_NAME, "Value": bytearray(OAUTH_TEXT.encode())}},
            id="bytearray-value",
        ),
        pytest.param({"Parameter": {"Name": PARAMETER_NAME}}, id="no-value"),
        pytest.param({"Parameter": {}}, id="empty-parameter"),
        pytest.param({}, id="no-parameter"),
    ],
)
async def test_reader_refuses_a_broken_parameter_without_the_fallback(response: object) -> None:
    """A found parameter that is not a valid payload is unavailable, never the fallback."""
    ssm_client = FakeParameterStoreClient(get_response=response)
    fallback = RecordingFallbackStore()

    with pytest.raises(TenantSecretStoreUnavailableError) as raised:
        await parameter_store_reader(ssm_client, fallback).get_secret_payload(SECRET_NAME)

    assert str(raised.value) == UNAVAILABLE
    assert len(ssm_client.get_calls) == 1
    assert fallback.secret_refs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", [SECRET_NAME, SECRET_ARN], ids=["name", "arn"])
@pytest.mark.parametrize(
    "not_found",
    [
        pytest.param(lambda: client_error("ParameterNotFound", "GetParameter"), id="client-error"),
        pytest.param(
            lambda: ShapedError({"Error": {"Code": "ParameterNotFound"}}), id="same-shape"
        ),
        pytest.param(
            lambda: ShapedError({"Error": {"Code": LyingCode("ParameterNotFound")}}),
            id="code-text-subclass",
        ),
    ],
)
async def test_reader_falls_back_once_when_the_parameter_is_not_found(
    secret_ref: str,
    not_found: ErrorFactory,
) -> None:
    """ParameterNotFound asks the old store once, with the reference as received."""
    ssm_client = FakeParameterStoreClient(get_error=not_found())
    fallback = RecordingFallbackStore()

    payload = await parameter_store_reader(ssm_client, fallback).get_secret_payload(secret_ref)

    assert payload is fallback.payload
    assert fallback.secret_refs == [secret_ref]
    assert ssm_client.get_calls == [{"Name": PARAMETER_NAME, "WithDecryption": True}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fallback_error",
    [
        pytest.param(lambda: TenantSecretStoreUnavailableError(UNAVAILABLE), id="unavailable"),
        pytest.param(lambda: FallbackError("fallback failed"), id="other-error"),
    ],
)
async def test_reader_passes_a_fallback_error_through_unchanged(
    fallback_error: ErrorFactory,
) -> None:
    """When the old store fails too, its own error reaches the caller."""
    error = fallback_error()
    fallback = RecordingFallbackStore(error=error)
    ssm_client = FakeParameterStoreClient()

    with pytest.raises(type(error)) as raised:
        await parameter_store_reader(ssm_client, fallback).get_secret_payload(SECRET_NAME)

    assert raised.value is error
    assert raised.value.__context__ is None
    assert fallback.secret_refs == [SECRET_NAME]


@pytest.mark.asyncio
async def test_reader_falls_back_to_todays_store_for_a_secret_not_yet_copied() -> None:
    """With today's store as fallback, a user without a parameter keeps the old secret."""
    secrets_client = FakeSecretsManagerClient(secrets={SECRET_ARN: OAUTH_TEXT})
    old_store = AwsSecretsManagerTenantSecretStore(
        region_name=REGION, secret_prefix=PREFIX, secrets_client=secrets_client
    )
    ssm_client = FakeParameterStoreClient()

    payload = await parameter_store_reader(ssm_client, old_store).get_secret_payload(SECRET_ARN)

    assert payload == oauth_payload()
    assert ssm_client.get_calls == [{"Name": PARAMETER_NAME, "WithDecryption": True}]
    assert secrets_client.get_calls == [{"SecretId": SECRET_ARN}]


OTHER_READ_ERRORS = [
    pytest.param(lambda: client_error("ThrottlingException", "GetParameter"), id="throttling"),
    pytest.param(lambda: client_error("AccessDeniedException", "GetParameter"), id="no-access"),
    pytest.param(lambda: client_error("InternalServerError", "GetParameter"), id="aws-fault"),
    pytest.param(
        lambda: client_error("ParameterVersionNotFound", "GetParameter"), id="version-not-found"
    ),
    pytest.param(lambda: client_error("parameternotfound", "GetParameter"), id="code-other-case"),
    pytest.param(
        lambda: EndpointConnectionError(endpoint_url="https://ssm.example.invalid"), id="network"
    ),
    # botocore's own timeout error: on Python 3.12 asyncio re-creates a builtin TimeoutError that
    # crosses a worker thread, so only a distinct class keeps the identity checked below.
    pytest.param(
        lambda: ReadTimeoutError(endpoint_url="https://ssm.example.invalid"), id="timeout"
    ),
    pytest.param(lambda: RuntimeError("unexpected"), id="unexpected"),
    pytest.param(lambda: ShapedError({"Error": {"Code": "ThrottlingException"}}), id="shaped"),
    pytest.param(lambda: ShapedError({"Error": {"Message": "no code"}}), id="no-code"),
    pytest.param(lambda: ShapedError({"Error": {"Code": 404}}), id="code-not-text"),
    pytest.param(lambda: ShapedError({"Error": "ParameterNotFound"}), id="error-not-mapping"),
    pytest.param(lambda: ShapedError("ParameterNotFound"), id="response-not-mapping"),
    pytest.param(lambda: ShapedError(None), id="no-response"),
    pytest.param(RaisingResponseError, id="response-raises"),
    pytest.param(
        lambda: ShapedError({"Error": {"Code": LyingCode("ThrottlingException")}}),
        id="code-text-subclass",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_error", OTHER_READ_ERRORS)
async def test_reader_turns_every_other_error_into_unavailable(read_error: ErrorFactory) -> None:
    """Only ParameterNotFound reaches the fallback: an older refresh token can be refused."""
    error = read_error()
    ssm_client = FakeParameterStoreClient(get_error=error)
    fallback = RecordingFallbackStore()

    with pytest.raises(TenantSecretStoreUnavailableError) as raised:
        await parameter_store_reader(ssm_client, fallback).get_secret_payload(SECRET_NAME)

    assert str(raised.value) == UNAVAILABLE
    assert raised.value.__cause__ is error
    assert len(ssm_client.get_calls) == 1
    assert fallback.secret_refs == []


@pytest.mark.parametrize(
    ("error_factory", "expected"),
    [
        pytest.param(
            lambda: client_error("ParameterNotFound", "GetParameter"), "ParameterNotFound"
        ),
        pytest.param(
            lambda: ShapedError({"Error": {"Code": "ThrottlingException"}}), "ThrottlingException"
        ),
        pytest.param(lambda: ClientError({}, "GetParameter"), None, id="client-error-no-error"),
        pytest.param(lambda: ShapedError({"Error": {}}), None, id="no-code"),
        pytest.param(lambda: ShapedError({"Error": {"Code": 404}}), None, id="code-not-text"),
        pytest.param(lambda: ShapedError({"Error": "Code"}), None, id="error-not-mapping"),
        pytest.param(lambda: ShapedError({}), None, id="no-error"),
        pytest.param(lambda: ShapedError("Error"), None, id="response-not-mapping"),
        pytest.param(lambda: ShapedError(None), None, id="no-response"),
        pytest.param(lambda: RuntimeError("plain"), None, id="no-response-attribute"),
        pytest.param(RaisingResponseError, None, id="response-raises"),
        pytest.param(
            lambda: ShapedError({"Error": {"Code": LyingCode("ThrottlingException")}}),
            "ThrottlingException",
            id="code-text-subclass",
        ),
    ],
)
def test_aws_error_code_reads_only_a_text_code(
    error_factory: ErrorFactory,
    expected: str | None,
) -> None:
    """The helper reads response["Error"]["Code"] as plain text and never raises."""
    code = aws_error_code(error_factory())

    if expected is None:
        assert code is None
    else:
        assert type(code) is str
        assert code == expected


# Section 4: writing.


def test_writer_names_credentials_like_todays_writer() -> None:
    """Both writers give a new credential the same Secrets Manager name for its row."""
    new_writer = parameter_store_writer(
        FakeParameterStoreClient(),
        FakeSecretsManagerClient(),
        secret_prefix=PREFIX_WITHOUT_SLASH,
    )
    old_writer = AwsSecretsManagerHostedOAuthSecretWriter(
        region_name=REGION,
        secret_prefix=PREFIX_WITHOUT_SLASH,
        secrets_client=FakeSecretsManagerClient(),
    )
    writers: list[HostedOAuthSecretWriter] = [new_writer, old_writer]

    for writer in writers:
        assert writer.secret_ref_for_credential("cred-1") == SECRET_NAME
        assert writer.secret_ref_for_credential("  cred-1  ") == SECRET_NAME
        with pytest.raises(ValueError):
            writer.secret_ref_for_credential("   ")


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", [SECRET_NAME, SECRET_ARN], ids=["name", "arn"])
async def test_writer_writes_the_parameter_then_the_existing_secret(
    secret_ref: str,
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """The parameter is written first; then the old secret gets the same text."""
    journal: Journal = []
    ssm_client = FakeParameterStoreClient(journal=journal)
    secrets_client = FakeSecretsManagerClient(secrets={secret_ref: "previous"}, journal=journal)

    await parameter_store_writer(ssm_client, secrets_client).put_oauth_secret(
        secret_ref=secret_ref, payload=oauth_payload()
    )

    assert journal == [
        (
            "ssm.put_parameter",
            {
                "Name": PARAMETER_NAME,
                "Value": OAUTH_TEXT,
                "Type": "SecureString",
                "Overwrite": True,
                "Tier": "Intelligent-Tiering",
            },
        ),
        ("secretsmanager.put_secret_value", {"SecretId": secret_ref, "SecretString": OAUTH_TEXT}),
    ]
    assert ssm_client.parameters == {PARAMETER_NAME: OAUTH_TEXT}
    assert secrets_client.secrets == {secret_ref: OAUTH_TEXT}
    assert_called_off_the_event_loop(ssm_client.threads)
    assert_called_off_the_event_loop(secrets_client.threads)
    assert hosted_reference_records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        pytest.param(OAUTH_FIELDS, id="oauth"),
        pytest.param({"access_token": "access-token-value"}, id="access-token-only"),
        pytest.param({"api_key": "api-key-value"}, id="api-key"),
        pytest.param({"api_key": "api-key-value", "system_key": "system-key-value"}, id="system"),
    ],
)
async def test_both_writers_write_the_same_text(fields: dict[str, object]) -> None:
    """The same payload gives the same JSON text in both stores and in today's writer."""
    payload = ReferenceHostedSecretPayload.model_validate(fields)
    expected_text = json.dumps(fields, sort_keys=True)
    old_client = FakeSecretsManagerClient(secrets={SECRET_NAME: "previous"})
    old_writer = AwsSecretsManagerHostedOAuthSecretWriter(
        region_name=REGION, secret_prefix=PREFIX, secrets_client=old_client
    )
    ssm_client = FakeParameterStoreClient()
    secrets_client = FakeSecretsManagerClient(secrets={SECRET_NAME: "previous"})

    await old_writer.put_oauth_secret(secret_ref=SECRET_NAME, payload=payload)
    await parameter_store_writer(ssm_client, secrets_client).put_oauth_secret(
        secret_ref=SECRET_NAME, payload=payload
    )

    assert old_client.put_calls == [{"SecretId": SECRET_NAME, "SecretString": expected_text}]
    assert [call["Value"] for call in ssm_client.put_calls] == [expected_text]
    assert secrets_client.put_calls == [{"SecretId": SECRET_NAME, "SecretString": expected_text}]
    assert ReferenceHostedSecretPayload.model_validate_json(expected_text) == payload


@pytest.mark.asyncio
async def test_todays_writer_keeps_its_calls() -> None:
    """Today's writer still updates an existing secret and creates a missing one."""
    existing = FakeSecretsManagerClient(secrets={SECRET_NAME: "previous"})
    missing = FakeSecretsManagerClient()

    for client in (existing, missing):
        writer = AwsSecretsManagerHostedOAuthSecretWriter(
            region_name=REGION, secret_prefix=PREFIX, secrets_client=client
        )
        await writer.put_oauth_secret(secret_ref=SECRET_NAME, payload=oauth_payload())

    update = (
        "secretsmanager.put_secret_value",
        {"SecretId": SECRET_NAME, "SecretString": OAUTH_TEXT},
    )
    create = ("secretsmanager.create_secret", {"Name": SECRET_NAME, "SecretString": OAUTH_TEXT})
    assert existing.journal == [update]
    assert missing.journal == [update, create]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "write_error",
    [
        pytest.param(lambda: client_error("ThrottlingException", "PutParameter"), id="throttling"),
        pytest.param(lambda: client_error("AccessDeniedException", "PutParameter"), id="no-access"),
        pytest.param(lambda: client_error("ParameterLimitExceeded", "PutParameter"), id="limit"),
        pytest.param(
            lambda: EndpointConnectionError(endpoint_url="https://ssm.example.invalid"),
            id="network",
        ),
        pytest.param(lambda: RuntimeError("unexpected"), id="unexpected"),
    ],
)
async def test_writer_stops_when_the_parameter_write_fails(
    write_error: ErrorFactory,
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """A failed parameter write is unavailable, logs nothing, and Secrets Manager is not touched."""
    error = write_error()
    ssm_client = FakeParameterStoreClient(put_error=error)
    secrets_client = FakeSecretsManagerClient(secrets={SECRET_NAME: "previous"})

    with pytest.raises(TenantSecretStoreUnavailableError) as raised:
        await parameter_store_writer(ssm_client, secrets_client).put_oauth_secret(
            secret_ref=SECRET_NAME, payload=oauth_payload()
        )

    assert str(raised.value) == UNAVAILABLE
    assert raised.value.__cause__ is error
    assert len(ssm_client.put_calls) == 1
    assert secrets_client.journal == []
    assert secrets_client.secrets == {SECRET_NAME: "previous"}
    assert hosted_reference_records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secrets", "put_error"),
    [
        pytest.param({}, None, id="missing"),
        pytest.param(
            {},
            client_error("ResourceNotFoundException", "PutSecretValue"),
            id="not-found",
        ),
        pytest.param(
            {SECRET_NAME: "previous"},
            client_error("InvalidRequestException", "PutSecretValue"),
            id="marked-for-deletion",
        ),
        pytest.param(
            {SECRET_NAME: "previous"},
            ShapedError({"Error": {"Code": "InvalidRequestException"}}),
            id="same-shape",
        ),
        pytest.param(
            {SECRET_NAME: "previous"},
            ShapedError({"Error": {"Code": LyingCode("ResourceNotFoundException")}}),
            id="code-text-subclass",
        ),
    ],
)
async def test_writer_is_silent_when_the_old_secret_is_gone(
    secrets: dict[str, str],
    put_error: Exception | None,
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """A missing or deleted old secret is normal: no log line, no new secret, no error."""
    ssm_client = FakeParameterStoreClient()
    secrets_client = FakeSecretsManagerClient(secrets=secrets, put_error=put_error)

    await parameter_store_writer(ssm_client, secrets_client).put_oauth_secret(
        secret_ref=SECRET_NAME, payload=oauth_payload()
    )

    assert ssm_client.parameters == {PARAMETER_NAME: OAUTH_TEXT}
    assert secrets_client.put_calls == [{"SecretId": SECRET_NAME, "SecretString": OAUTH_TEXT}]
    assert secrets_client.create_calls == []
    assert secrets_client.secrets == secrets
    assert hosted_reference_records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", [SECRET_NAME, SECRET_ARN], ids=["name", "arn"])
@pytest.mark.parametrize(
    ("put_error", "expected_code"),
    [
        pytest.param(
            lambda: client_error(
                "AccessDeniedException",
                "PutSecretValue",
                f"{AWS_MESSAGE} {SECRET_ARN} {PARAMETER_NAME}",
            ),
            "AccessDeniedException",
            id="no-access",
        ),
        pytest.param(
            lambda: client_error("ThrottlingException", "PutSecretValue"),
            "ThrottlingException",
            id="throttling",
        ),
        pytest.param(
            lambda: client_error("InternalServiceError", "PutSecretValue"),
            "InternalServiceError",
            id="aws-fault",
        ),
        pytest.param(
            lambda: ShapedError({"Error": {"Code": "LimitExceededException"}}),
            "LimitExceededException",
            id="same-shape",
        ),
        pytest.param(
            lambda: ShapedError({"Error": {"Message": SECRET_ARN}}),
            "ShapedError",
            id="no-code",
        ),
        pytest.param(
            lambda: EndpointConnectionError(endpoint_url="https://secretsmanager.example.invalid"),
            "EndpointConnectionError",
            id="network",
        ),
        pytest.param(
            lambda: RuntimeError(f"{AWS_MESSAGE} {SECRET_NAME} access-token-value"),
            "RuntimeError",
            id="unexpected",
        ),
        pytest.param(RaisingResponseError, "RaisingResponseError", id="response-raises"),
        pytest.param(
            lambda: ShapedError({"Error": {"Code": LyingCode("ThrottlingException")}}),
            "ThrottlingException",
            id="code-text-subclass",
        ),
    ],
)
async def test_writer_logs_one_warning_when_the_old_secret_update_fails(
    secret_ref: str,
    put_error: ErrorFactory,
    expected_code: str,
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """Any other failure of the second write is one clean warning, and the call succeeds."""
    ssm_client = FakeParameterStoreClient()
    secrets_client = FakeSecretsManagerClient(
        secrets={secret_ref: "previous"}, put_error=put_error()
    )

    await parameter_store_writer(ssm_client, secrets_client).put_oauth_secret(
        secret_ref=secret_ref, payload=oauth_payload()
    )

    assert ssm_client.parameters == {PARAMETER_NAME: OAUTH_TEXT}
    assert secrets_client.create_calls == []
    assert len(hosted_reference_records) == 1
    record = hosted_reference_records[0]
    assert record.levelno == logging.WARNING
    assert record.name == LOGGER_NAME
    assert expected_code in record.getMessage()
    assert_log_free_of_secret_words(record)


@pytest.mark.asyncio
async def test_refresher_through_the_new_writer_keeps_both_stores_current(
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """A token refresh with the new writer updates the parameter and the old secret."""
    old_text = json.dumps({**OAUTH_FIELDS, "access_token_expires_at": 1001}, sort_keys=True)
    ssm_client = FakeParameterStoreClient()
    secrets_client = FakeSecretsManagerClient(secrets={SECRET_NAME: old_text})
    fub_client = FakeFubOAuthClient()
    refresher = FollowUpBossTenantOAuthRefresher(
        fub_client=cast(FollowUpBossOAuthClient, fub_client),
        secret_writer=parameter_store_writer(ssm_client, secrets_client),
        time_provider=lambda: 1000,
    )

    refreshed = await refresher.refresh_if_needed(
        secret_ref=SECRET_NAME,
        payload=ReferenceHostedSecretPayload.model_validate_json(old_text),
    )

    new_text = json.dumps(
        {
            "access_token": "new-access",
            "access_token_expires_at": 4600,
            "refresh_token": "new-refresh",
            "system_key": "system-key-value",
        },
        sort_keys=True,
    )
    assert fub_client.refresh_tokens == ["refresh-token-value"]
    assert refreshed == ReferenceHostedSecretPayload.model_validate_json(new_text)
    assert ssm_client.parameters == {PARAMETER_NAME: new_text}
    assert secrets_client.secrets == {SECRET_NAME: new_text}
    assert secrets_client.create_calls == []
    assert hosted_reference_records == []


@pytest.mark.asyncio
async def test_provisioning_with_the_new_writer_creates_no_secret(
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """A new login under parameter-store writes a parameter and keeps today's row reference."""
    ssm_client = FakeParameterStoreClient()
    secrets_client = FakeSecretsManagerClient()
    pool = FakePool()
    provisioner = PostgresAwsHostedOAuthTenantProvisioner(
        pool=cast(hosted_reference.ReferenceHostedPostgresPool, pool),
        secret_writer=parameter_store_writer(ssm_client, secrets_client),
        system_name="Example-System",
        system_key=SecretStr("system-key-value"),
        time_provider=lambda: 1000,
    )

    provisioned = await provisioner.provision_tenant(
        identity=FollowUpBossOAuthIdentity.model_validate(
            {"account_id": "1001", "account_name": "Example Realty", "user_id": "42"}
        ),
        token_payload=FollowUpBossOAuthTokenPayload.model_validate(
            {
                "access_token": "access-token-value",
                "refresh_token": "refresh-token-value",
                "expires_in": 3600,
            }
        ),
    )

    secret_ref = PREFIX + provisioned.credential_id
    assert ssm_client.put_calls == [
        {
            "Name": "/" + secret_ref,
            "Value": OAUTH_TEXT,
            "Type": "SecureString",
            "Overwrite": True,
            "Tier": "Intelligent-Tiering",
        }
    ]
    assert secrets_client.put_calls == [{"SecretId": secret_ref, "SecretString": OAUTH_TEXT}]
    assert secrets_client.create_calls == []
    assert secrets_client.secrets == {}
    credential_rows = [
        params for query, params in pool.statements if "INSERT INTO tenant_credentials" in query
    ]
    assert len(credential_rows) == 1
    assert credential_rows[0][-1] == secret_ref
    assert hosted_reference_records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("secret_ref", [SECRET_NAME, SECRET_ARN], ids=["name", "arn"])
async def test_a_refresh_under_parameter_store_survives_a_switch_back(
    secret_ref: str,
    hosted_reference_records: list[logging.LogRecord],
) -> None:
    """Tokens refreshed under parameter-store are what the old backend reads after a switch back.

    One fake store per service: the Parameter Store client and the Secrets Manager client
    each keep their own values, as the two AWS services do.
    """
    old_text = json.dumps({**OAUTH_FIELDS, "access_token_expires_at": 1001}, sort_keys=True)
    secrets_client = FakeSecretsManagerClient(secrets={secret_ref: old_text})
    ssm_client = FakeParameterStoreClient()
    fub_client = FakeFubOAuthClient()
    pool = FakePool(
        {
            "credential_id": "cred-1",
            "tenant_id": "tenant-1",
            "auth_mode": "oauth",
            "system_name": None,
            "secret_ref": secret_ref,
            "status": "active",
        }
    )
    old_backend = AwsSecretsManagerTenantSecretStore(
        region_name=REGION, secret_prefix=PREFIX, secrets_client=secrets_client
    )
    new_backend = parameter_store_reader(ssm_client, old_backend)
    refresher = FollowUpBossTenantOAuthRefresher(
        fub_client=cast(FollowUpBossOAuthClient, fub_client),
        secret_writer=parameter_store_writer(ssm_client, secrets_client),
        time_provider=lambda: 1000,
    )
    tenant_store = PostgresAwsTenantStore(
        secret_store=new_backend,
        pool=cast(hosted_reference.ReferenceHostedPostgresPool, pool),
        oauth_refresher=refresher,
    )

    credential = await tenant_store.get_credential("cred-1")

    assert credential is not None
    assert credential.access_token is not None
    assert credential.access_token.get_secret_value() == "new-access"
    assert fub_client.refresh_tokens == ["refresh-token-value"]
    assert secrets_client.get_calls == [{"SecretId": secret_ref}]
    new_text = json.dumps(
        {
            "access_token": "new-access",
            "access_token_expires_at": 4600,
            "refresh_token": "new-refresh",
            "system_key": "system-key-value",
        },
        sort_keys=True,
    )
    assert ssm_client.parameters == {PARAMETER_NAME: new_text}
    assert secrets_client.secrets == {secret_ref: new_text}
    assert secrets_client.create_calls == []

    from_parameter = await new_backend.get_secret_payload(secret_ref)
    assert from_parameter == ReferenceHostedSecretPayload.model_validate_json(new_text)
    assert len(secrets_client.get_calls) == 1

    switched_back = PostgresAwsTenantStore(
        secret_store=old_backend,
        pool=cast(hosted_reference.ReferenceHostedPostgresPool, pool),
    )
    credential_after_switch = await switched_back.get_credential("cred-1")
    assert credential_after_switch is not None
    assert credential_after_switch.access_token is not None
    assert credential_after_switch.access_token.get_secret_value() == "new-access"
    from_old_backend = await old_backend.get_secret_payload(secret_ref)
    assert from_old_backend.refresh_token is not None
    assert from_old_backend.refresh_token.get_secret_value() == "new-refresh"
    assert from_old_backend == ReferenceHostedSecretPayload.model_validate_json(new_text)
    assert hosted_reference_records == []


def test_parameter_store_classes_build_their_own_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without injected clients the classes ask boto3 for clients in the given region."""
    requested: list[tuple[str, str]] = []
    ssm_client = FakeParameterStoreClient()
    secrets_client = FakeSecretsManagerClient()

    class FakeSession:
        """boto3 session stand-in that hands out the fake clients."""

        def client(self, service_name: str, *, region_name: str) -> object:
            """Record the request and return the fake client of that service."""
            requested.append((service_name, region_name))
            return {"ssm": ssm_client, "secretsmanager": secrets_client}[service_name]

    monkeypatch.setattr("boto3.session.Session", FakeSession)

    AwsParameterStoreTenantSecretStore(
        region_name="us-west-2", secret_prefix=PREFIX, fallback=RecordingFallbackStore()
    )
    assert requested == [("ssm", "us-west-2")]

    requested.clear()
    AwsParameterStoreHostedOAuthSecretWriter(region_name="us-west-2", secret_prefix=PREFIX)
    assert sorted(requested) == [("secretsmanager", "us-west-2"), ("ssm", "us-west-2")]

    requested.clear()
    parameter_store_reader(ssm_client, RecordingFallbackStore())
    parameter_store_writer(ssm_client, secrets_client)
    assert requested == []


@pytest.mark.parametrize("region_name", ["", "   "])
def test_parameter_store_classes_require_a_region(region_name: str) -> None:
    """A blank region is refused like today's classes refuse it."""
    with pytest.raises(ValueError):
        AwsParameterStoreTenantSecretStore(
            region_name=region_name,
            secret_prefix=PREFIX,
            fallback=RecordingFallbackStore(),
            ssm_client=FakeParameterStoreClient(),
        )
    with pytest.raises(ValueError):
        AwsParameterStoreHostedOAuthSecretWriter(
            region_name=region_name,
            secret_prefix=PREFIX,
            ssm_client=FakeParameterStoreClient(),
            secrets_client=FakeSecretsManagerClient(),
        )


# Section 5: wiring.

SECRET_CLASS_KINDS = (
    "secrets-manager store",
    "parameter-store store",
    "secrets-manager writer",
    "parameter-store writer",
)


@dataclass
class Built:
    """One object that the server factory built, with the arguments it got."""

    kind: str
    instance: object
    arguments: dict[str, object]


def install_wiring_fakes(monkeypatch: pytest.MonkeyPatch) -> list[Built]:
    """Replace the factory's collaborators with fakes that record what they get."""
    built: list[Built] = []

    def record(kind: str, instance: object, **arguments: object) -> None:
        built.append(Built(kind, instance, arguments))

    class FakeSecretsManagerStore:
        def __init__(self, *, region_name: str, secret_prefix: str) -> None:
            record(
                "secrets-manager store", self, region_name=region_name, secret_prefix=secret_prefix
            )

    class FakeParameterStoreStore:
        def __init__(self, *, region_name: str, secret_prefix: str, fallback: object) -> None:
            record(
                "parameter-store store",
                self,
                region_name=region_name,
                secret_prefix=secret_prefix,
                fallback=fallback,
            )

    class FakeSecretsManagerWriter:
        def __init__(self, *, region_name: str, secret_prefix: str) -> None:
            record(
                "secrets-manager writer", self, region_name=region_name, secret_prefix=secret_prefix
            )

    class FakeParameterStoreWriter:
        def __init__(self, *, region_name: str, secret_prefix: str) -> None:
            record(
                "parameter-store writer", self, region_name=region_name, secret_prefix=secret_prefix
            )

    class FakeOAuthClient:
        def __init__(self, settings: object) -> None:
            record("fub client", self, settings=settings)

    class FakeRefresher:
        def __init__(self, *, fub_client: object, secret_writer: object) -> None:
            record("refresher", self, fub_client=fub_client, secret_writer=secret_writer)

    class FakeOAuthStore:
        def __init__(
            self, database_url: object, *, redis_url: object, pool: object | None = None
        ) -> None:
            record("oauth store", self, pool=pool)

    class FakeProvisioner:
        def __init__(
            self,
            database_url: object,
            *,
            pool: object | None,
            secret_writer: object,
            system_name: str | None,
            system_key: object | None,
        ) -> None:
            record("provisioner", self, secret_writer=secret_writer, pool=pool)

    class FakeOAuthApplication:
        def __init__(
            self, *, settings: object, store: object, tenant_provisioner: object, fub_client: object
        ) -> None:
            record("oauth application", self, tenant_provisioner=tenant_provisioner)

    class FakeTenantStore:
        def __init__(
            self,
            database_url: object,
            *,
            secret_store: object,
            pool: object | None,
            oauth_refresher: object | None,
        ) -> None:
            record("tenant store", self, secret_store=secret_store, oauth_refresher=oauth_refresher)

    class FakeRedisBackend:
        def __init__(self, redis_url: object) -> None:
            record("redis backend", self)

    class FakeTokenVerifier:
        def __init__(
            self, database_url: object, *, resource_server_url: object, pool: object | None
        ) -> None:
            record("token verifier", self)

    def fake_create_server(settings: object, **kwargs: object) -> object:
        server = object()
        record("server", server, **kwargs)
        return server

    fakes: dict[str, object] = {
        "AwsSecretsManagerTenantSecretStore": FakeSecretsManagerStore,
        "AwsParameterStoreTenantSecretStore": FakeParameterStoreStore,
        "AwsSecretsManagerHostedOAuthSecretWriter": FakeSecretsManagerWriter,
        "AwsParameterStoreHostedOAuthSecretWriter": FakeParameterStoreWriter,
        "FollowUpBossOAuthClient": FakeOAuthClient,
        "FollowUpBossTenantOAuthRefresher": FakeRefresher,
        "PostgresRedisHostedOAuthStore": FakeOAuthStore,
        "PostgresAwsHostedOAuthTenantProvisioner": FakeProvisioner,
        "HostedOAuthApplication": FakeOAuthApplication,
        "PostgresAwsTenantStore": FakeTenantStore,
        "RedisHostedRateLimitBackend": FakeRedisBackend,
        "PostgresHostedTokenVerifier": FakeTokenVerifier,
        "create_server": fake_create_server,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(f"followupboss_mcp.hosted_reference.{name}", fake)
    return built


def build_server(
    monkeypatch: pytest.MonkeyPatch,
    settings: FollowUpBossHostedDeploymentSettings | None,
) -> list[Built]:
    """Run the server factory against the fakes and return what it built."""
    built = install_wiring_fakes(monkeypatch)
    server = create_reference_hosted_server(
        hosted_settings=settings,
        server_settings=FollowUpBossServerSettings.model_validate({"transport": "streamable-http"}),
        tenant_runtime_defaults=FollowUpBossTenantRuntimeDefaults.model_validate({}),
    )
    assert server is only(built, "server").instance
    return built


def only(built: list[Built], kind: str) -> Built:
    """Return the one object of this kind, failing when there is not exactly one."""
    matches = [item for item in built if item.kind == kind]
    assert len(matches) == 1, f"{kind} built {len(matches)} times"
    return matches[0]


def secret_class_kinds(built: list[Built]) -> list[str]:
    """Return the secret stores and writers that were built, in order."""
    return [item.kind for item in built if item.kind in SECRET_CLASS_KINDS]


TODAYS_ARGUMENTS = {"region_name": REGION, "secret_prefix": PREFIX}


@pytest.mark.parametrize(
    "backend",
    [pytest.param({}, id="absent"), pytest.param({"tenant_secret_backend": "secrets-manager"})],
)
def test_server_builds_todays_classes_by_default_with_oauth(
    monkeypatch: pytest.MonkeyPatch,
    backend: dict[str, object],
) -> None:
    """Secrets Manager: today's store and today's writer, with today's arguments."""
    built = build_server(monkeypatch, hosted_settings(**OAUTH_SETTINGS, **backend))

    assert secret_class_kinds(built) == ["secrets-manager store", "secrets-manager writer"]
    store = only(built, "secrets-manager store")
    writer = only(built, "secrets-manager writer")
    refresher = only(built, "refresher")
    assert store.arguments == TODAYS_ARGUMENTS
    assert writer.arguments == TODAYS_ARGUMENTS
    assert only(built, "tenant store").arguments == {
        "secret_store": store.instance,
        "oauth_refresher": refresher.instance,
    }
    assert refresher.arguments["secret_writer"] is writer.instance
    assert only(built, "provisioner").arguments["secret_writer"] is writer.instance


@pytest.mark.parametrize(
    "backend",
    [pytest.param({}, id="absent"), pytest.param({"tenant_secret_backend": "secrets-manager"})],
)
def test_server_builds_todays_store_by_default_without_oauth(
    monkeypatch: pytest.MonkeyPatch,
    backend: dict[str, object],
) -> None:
    """Secrets Manager without OAuth: only today's store."""
    built = build_server(monkeypatch, hosted_settings(**backend))

    assert secret_class_kinds(built) == ["secrets-manager store"]
    store = only(built, "secrets-manager store")
    assert store.arguments == TODAYS_ARGUMENTS
    assert only(built, "tenant store").arguments == {
        "secret_store": store.instance,
        "oauth_refresher": None,
    }


def test_server_builds_parameter_store_classes_with_oauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parameter Store: the new store over today's store, and one new writer for both users."""
    built = build_server(
        monkeypatch, hosted_settings(**OAUTH_SETTINGS, tenant_secret_backend="parameter-store")
    )

    kinds = secret_class_kinds(built)
    assert sorted(kinds) == [
        "parameter-store store",
        "parameter-store writer",
        "secrets-manager store",
    ]
    assert kinds.index("secrets-manager store") < kinds.index("parameter-store store")
    old_store = only(built, "secrets-manager store")
    new_store = only(built, "parameter-store store")
    writer = only(built, "parameter-store writer")
    refresher = only(built, "refresher")
    assert old_store.arguments == TODAYS_ARGUMENTS
    assert new_store.arguments == {**TODAYS_ARGUMENTS, "fallback": old_store.instance}
    assert new_store.arguments["fallback"] is old_store.instance
    assert writer.arguments == TODAYS_ARGUMENTS
    assert only(built, "tenant store").arguments == {
        "secret_store": new_store.instance,
        "oauth_refresher": refresher.instance,
    }
    assert refresher.arguments["secret_writer"] is writer.instance
    assert only(built, "provisioner").arguments["secret_writer"] is writer.instance


def test_server_builds_parameter_store_reader_without_oauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parameter Store without OAuth: the new store over today's store, and no writer."""
    built = build_server(monkeypatch, hosted_settings(tenant_secret_backend="parameter-store"))

    assert secret_class_kinds(built) == ["secrets-manager store", "parameter-store store"]
    old_store = only(built, "secrets-manager store")
    new_store = only(built, "parameter-store store")
    assert new_store.arguments["fallback"] is old_store.instance
    assert only(built, "tenant store").arguments == {
        "secret_store": new_store.instance,
        "oauth_refresher": None,
    }


@pytest.mark.parametrize(
    ("backend", "expected_kinds"),
    [
        pytest.param(None, ["secrets-manager store"], id="absent"),
        pytest.param("secrets-manager", ["secrets-manager store"], id="secrets-manager"),
        pytest.param(
            "parameter-store",
            ["secrets-manager store", "parameter-store store"],
            id="parameter-store",
        ),
    ],
)
def test_server_takes_the_backend_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    backend: str | None,
    expected_kinds: list[str],
) -> None:
    """The factory reads FOLLOWUPBOSS_TENANT_SECRET_BACKEND when it loads its settings."""
    set_settings_environment(monkeypatch, backend)

    built = build_server(monkeypatch, None)

    assert secret_class_kinds(built) == expected_kinds
    store_kind = expected_kinds[-1]
    assert only(built, "tenant store").arguments["secret_store"] is only(built, store_kind).instance


# The package.


@pytest.mark.parametrize(
    "name", ["AwsParameterStoreTenantSecretStore", "parameter_name_for_secret_ref"]
)
def test_package_exports_the_new_names(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """The new names are in __all__ and load lazily from the package root."""
    assert name in followupboss_mcp.__all__
    monkeypatch.delattr(followupboss_mcp, name, raising=False)

    assert getattr(followupboss_mcp, name) is getattr(hosted_reference, name)


def test_new_names_import_from_the_package() -> None:
    """The new names import from the package root."""
    from followupboss_mcp import AwsParameterStoreTenantSecretStore as ExportedStore
    from followupboss_mcp import parameter_name_for_secret_ref as exported_helper

    assert ExportedStore is AwsParameterStoreTenantSecretStore
    assert exported_helper is parameter_name_for_secret_ref
