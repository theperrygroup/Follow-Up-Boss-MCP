#!/usr/bin/env python3
"""Copy hosted tenant secrets from AWS Secrets Manager to AWS Parameter Store.

Run it once, and only after the hosted server uses the ``parameter-store``
tenant secret backend: before that switch the server keeps refreshing tokens
into Secrets Manager alone, so a copied parameter would fall behind its secret.

Without ``--apply`` nothing is written. An existing parameter is never
overwritten, because the running server may have written a newer one, and that
one must win. The output holds counts only: never a name, a reference, a token
or an AWS error message.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast

import boto3.session  # type: ignore[import-untyped]

from followupboss_mcp.hosted_reference import (
    ParameterStoreClientProtocol,
    ReferenceHostedSecretPayload,
    SecretsManagerClientProtocol,
    aws_error_code,
    parameter_name_for_secret_ref,
)

# Smallest gap between the starts of two parameter writes: never three writes
# in one second, which leaves write capacity to the running server.
SECONDS_BETWEEN_WRITES = 0.6
# Smallest gap between the starts of two parameter reads.
SECONDS_BETWEEN_PARAMETER_READS = 0.1

_LIST_PAGE_SIZE = 100
_PARAMETER_NOT_FOUND = "ParameterNotFound"
_PARAMETER_ALREADY_EXISTS = "ParameterAlreadyExists"
_UNEXPECTED_RESPONSE = "UnexpectedResponse"
_INVALID_SECRET_TEXT = "InvalidSecretText"
_INVALID_PARAMETER_TEXT = "InvalidParameterText"
_PREFIX_PATTERN = re.compile(r"[A-Za-z0-9/_+=.@-]+")
_REGION_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PRINTABLE_CODE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.]{0,63}")


class SecretsManagerListingClientProtocol(SecretsManagerClientProtocol, Protocol):
    """Protocol for the Secrets Manager calls that the copy makes."""

    def list_secrets(self, **kwargs: object) -> object:
        """Return one page of secret metadata.

        Args:
            **kwargs: Keyword arguments forwarded to Secrets Manager.

        Returns:
            The raw Secrets Manager response payload.
        """


class _StepError(Exception):
    """One failed copy step, with a fixed code that is safe to print."""

    def __init__(self, code: str) -> None:
        """Keep the printable code.

        Args:
            code: Fixed code that names the failure without any value.
        """
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class _Secret:
    """One listed tenant secret.

    Attributes:
        name: The Secrets Manager name, below the tenant secret prefix.
        secret_id: The ARN from the listing, or the name when it had none.
    """

    name: str
    secret_id: str

    @property
    def parameter_name(self) -> str:
        """Return the parameter name that the hosted server reads for this secret."""
        return parameter_name_for_secret_ref(self.name)


class _Pacer:
    """Keep the starts of calls at least a fixed number of seconds apart."""

    def __init__(
        self,
        *,
        interval: float,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        """Initialize the pacer.

        Args:
            interval: Smallest number of seconds between two call starts.
            clock: Monotonic clock in seconds.
            sleep: Sleep function in seconds.
        """
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._last_start: float | None = None

    def wait(self) -> None:
        """Sleep until the next call may start, then mark its start."""
        if self._last_start is not None:
            delay = self._last_start + self._interval - self._clock()
            if delay > 0:
                self._sleep(delay)
        self._last_start = self._clock()


@dataclass
class CopyReport:
    """Counts of one copy run; it never holds a name, a reference or a token.

    Attributes:
        listed: Secrets listed below the prefix. No field name looks like a
            secret name, so a code scan never takes a printed count for a
            secret.
        parameters_there: Secrets whose parameter was there before this run
            wrote anything.
        copied: Parameters that this run wrote.
        already_there: Writes refused because the parameter appeared meanwhile.
        same: Secrets whose parameter has the same JSON meaning at the end.
        different: Secrets whose parameter is newer or different at the end.
        without_parameter: Secrets without a parameter that the hosted server
            can read at the end; a failed check and a text that is not a
            valid tenant secret count as without.
        listing_error: Printable code when the listing failed, otherwise None.
        failure_codes: Printable failure codes by the position of the secret.
    """

    listed: int = 0
    parameters_there: int = 0
    copied: int = 0
    already_there: int = 0
    same: int = 0
    different: int = 0
    without_parameter: int = 0
    listing_error: str | None = None
    failure_codes: dict[int, set[str]] = field(default_factory=dict)

    @property
    def failed(self) -> int:
        """Return how many secrets had at least one failed read or write."""
        return len(self.failure_codes)

    @property
    def exit_code(self) -> int:
        """Return 0 when every secret has a parameter, otherwise 1."""
        if self.listing_error is not None or self.without_parameter:
            return 1
        return 0

    def record_failure(self, index: int, exc: BaseException) -> None:
        """Count one failure of one secret by its printable code.

        Args:
            index: Position of the secret in the listing.
            exc: The failure.
        """
        self.failure_codes.setdefault(index, set()).add(_printable_code(exc))

    def error_code_counts(self) -> dict[str, int]:
        """Return how many failed secrets met each code, sorted by code.

        Returns:
            Printable code mapped to the number of secrets that met it.
        """
        counts: Counter[str] = Counter()
        for codes in self.failure_codes.values():
            counts.update(codes)
        return dict(sorted(counts.items()))


def _printable_code(exc: BaseException) -> str:
    """Return a short code for one failure that is safe to print.

    Args:
        exc: The failure of one AWS call or one copy step.

    Returns:
        The step code, the AWS error code or the exception class name, never
        the error message.
    """
    if isinstance(exc, _StepError):
        return exc.code
    code = aws_error_code(exc)
    if code is not None and _PRINTABLE_CODE_PATTERN.fullmatch(code):
        return code
    name = type(exc).__name__
    if _PRINTABLE_CODE_PATTERN.fullmatch(name):
        return name
    return "Error"


def _listed_secret(entry: object, prefix: str) -> _Secret | None:
    """Return one listed secret below the prefix, or None for any other entry.

    Args:
        entry: One raw entry of a Secrets Manager listing page.
        prefix: Normalized tenant secret prefix.

    Returns:
        The secret, or None when the entry is not a secret below the prefix.
    """
    if not isinstance(entry, Mapping):
        return None
    name = entry.get("Name")
    if not isinstance(name, str) or not name.startswith(prefix):
        return None
    arn = entry.get("ARN")
    return _Secret(name=name, secret_id=arn if isinstance(arn, str) and arn else name)


def _require_payload_text(text: str, *, code: str) -> None:
    """Refuse a text that the hosted server could not read as a tenant secret.

    Args:
        text: The JSON text of a secret or a parameter.
        code: Printable code of the refusal.

    Raises:
        _StepError: If the text is not a valid tenant secret payload.
    """
    try:
        ReferenceHostedSecretPayload.model_validate_json(text)
    except ValueError:
        raise _StepError(code) from None


def _same_meaning(parameter_text: str, secret_text: str) -> bool:
    """Return whether two JSON texts hold the same value.

    Args:
        parameter_text: The parameter's JSON text.
        secret_text: The secret's JSON text.

    Returns:
        `True` when both texts parse to equal values, otherwise `False`.
    """
    try:
        return bool(json.loads(parameter_text) == json.loads(secret_text))
    except (ValueError, RecursionError):
        return False


class _PacedCalls:
    """The AWS calls of one copy run, with paced Parameter Store calls."""

    def __init__(
        self,
        *,
        secrets_client: SecretsManagerListingClientProtocol,
        ssm_client: ParameterStoreClientProtocol,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        """Initialize the paced calls.

        Args:
            secrets_client: Secrets Manager client.
            ssm_client: Parameter Store client.
            clock: Monotonic clock in seconds.
            sleep: Sleep function in seconds.
        """
        self._secrets_client = secrets_client
        self._ssm_client = ssm_client
        self._reads = _Pacer(interval=SECONDS_BETWEEN_PARAMETER_READS, clock=clock, sleep=sleep)
        self._writes = _Pacer(interval=SECONDS_BETWEEN_WRITES, clock=clock, sleep=sleep)

    def list_secrets(self, prefix: str) -> list[_Secret]:
        """List every secret below the prefix, all pages.

        Args:
            prefix: Normalized tenant secret prefix.

        Returns:
            The secrets in listing order, each name once.

        Raises:
            _StepError: If a page has an unexpected shape, or a page token is
                not text or repeats.
        """
        secrets: dict[str, _Secret] = {}
        seen_tokens: set[str] = set()
        request: dict[str, object] = {
            "Filters": [{"Key": "name", "Values": [prefix]}],
            "MaxResults": _LIST_PAGE_SIZE,
        }
        while True:
            page = self._secrets_client.list_secrets(**request)
            if not isinstance(page, Mapping):
                raise _StepError(_UNEXPECTED_RESPONSE)
            entries = page.get("SecretList", [])
            if not isinstance(entries, list):
                raise _StepError(_UNEXPECTED_RESPONSE)
            for entry in entries:
                secret = _listed_secret(entry, prefix)
                if secret is not None and secret.name not in secrets:
                    secrets[secret.name] = secret
            next_token = page.get("NextToken")
            if next_token is None or next_token == "":
                return list(secrets.values())
            # A token that is not text would end the listing early and hide
            # secrets, so it fails the listing like any other odd page.
            if not isinstance(next_token, str) or next_token in seen_tokens:
                raise _StepError(_UNEXPECTED_RESPONSE)
            seen_tokens.add(next_token)
            request = {**request, "NextToken": next_token}

    def parameter_exists(self, secret: _Secret) -> bool:
        """Return whether the secret's parameter is there, without decrypting it.

        Args:
            secret: The listed secret.

        Returns:
            `True` when the parameter is there, `False` when Parameter Store
            answers ParameterNotFound.
        """
        name = secret.parameter_name
        self._reads.wait()
        try:
            self._ssm_client.get_parameter(Name=name, WithDecryption=False)
        except Exception as exc:
            if aws_error_code(exc) == _PARAMETER_NOT_FOUND:
                return False
            raise
        return True

    def read_parameter_text(self, secret: _Secret) -> str | None:
        """Read the decrypted text of the secret's parameter.

        Args:
            secret: The listed secret.

        Returns:
            The parameter text, or None when Parameter Store answers
            ParameterNotFound.

        Raises:
            _StepError: If the response has no text value.
        """
        name = secret.parameter_name
        self._reads.wait()
        try:
            response = self._ssm_client.get_parameter(Name=name, WithDecryption=True)
        except Exception as exc:
            if aws_error_code(exc) == _PARAMETER_NOT_FOUND:
                return None
            raise
        parameter = response.get("Parameter") if isinstance(response, Mapping) else None
        value = parameter.get("Value") if isinstance(parameter, Mapping) else None
        if not isinstance(value, str):
            raise _StepError(_UNEXPECTED_RESPONSE)
        return value

    def read_secret_text(self, secret: _Secret) -> str:
        """Read the secret's text the way the hosted server reads it.

        Args:
            secret: The listed secret.

        Returns:
            The secret string, or the secret binary decoded as UTF-8.

        Raises:
            _StepError: If the response has an unexpected shape or no text.
        """
        response = self._secrets_client.get_secret_value(SecretId=secret.secret_id)
        if not isinstance(response, Mapping):
            raise _StepError(_UNEXPECTED_RESPONSE)
        secret_string = response.get("SecretString")
        if isinstance(secret_string, str):
            return secret_string
        secret_binary = response.get("SecretBinary")
        if isinstance(secret_binary, bytes | bytearray | memoryview):
            try:
                return bytes(secret_binary).decode("utf-8")
            except UnicodeDecodeError:
                raise _StepError(_INVALID_SECRET_TEXT) from None
        raise _StepError(_INVALID_SECRET_TEXT)

    def write_parameter(self, secret: _Secret, text: str) -> bool:
        """Write the secret's parameter unless one is there already.

        Args:
            secret: The listed secret.
            text: The secret's text, written unchanged.

        Returns:
            `True` when the parameter was written, `False` when Parameter Store
            answers ParameterAlreadyExists.
        """
        name = secret.parameter_name
        self._writes.wait()
        try:
            self._ssm_client.put_parameter(
                Name=name,
                Value=text,
                Type="SecureString",
                Overwrite=False,
                Tier="Intelligent-Tiering",
            )
        except Exception as exc:
            if aws_error_code(exc) == _PARAMETER_ALREADY_EXISTS:
                return False
            raise
        return True


def copy_tenant_secrets(
    *,
    secrets_client: SecretsManagerListingClientProtocol,
    ssm_client: ParameterStoreClientProtocol,
    prefix: str,
    apply: bool,
    limit: int | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> CopyReport:
    """Copy the missing tenant parameters, then compare both stores.

    One failed secret never stops the others. Without ``apply`` nothing is
    written, and a parameter that is there is never overwritten.

    Args:
        secrets_client: Secrets Manager client that lists and reads the secrets.
        ssm_client: Parameter Store client that reads and writes the parameters.
        prefix: Normalized tenant secret prefix with a trailing slash.
        apply: Write the missing parameters when `True`; write nothing otherwise.
        limit: Largest number of parameter writes in this run, or None for no
            limit.
        clock: Monotonic clock in seconds.
        sleep: Sleep function in seconds.

    Returns:
        The counts of the run.
    """
    report = CopyReport()
    calls = _PacedCalls(
        secrets_client=secrets_client,
        ssm_client=ssm_client,
        clock=clock,
        sleep=sleep,
    )
    try:
        secrets = calls.list_secrets(prefix)
    except Exception as exc:
        report.listing_error = _printable_code(exc)
        return report
    report.listed = len(secrets)

    writes = 0
    for index, secret in enumerate(secrets):
        try:
            if calls.parameter_exists(secret):
                report.parameters_there += 1
                continue
            if not apply or (limit is not None and writes >= limit):
                continue
            text = calls.read_secret_text(secret)
            _require_payload_text(text, code=_INVALID_SECRET_TEXT)
            writes += 1
            if calls.write_parameter(secret, text):
                report.copied += 1
            else:
                report.already_there += 1
        except Exception as exc:
            report.record_failure(index, exc)

    for index, secret in enumerate(secrets):
        try:
            parameter_text = calls.read_parameter_text(secret)
            if parameter_text is not None:
                # The server never falls back for a parameter that is there, so
                # one that it cannot read leaves the tenant without a parameter.
                _require_payload_text(parameter_text, code=_INVALID_PARAMETER_TEXT)
        except Exception as exc:
            report.record_failure(index, exc)
            report.without_parameter += 1
            continue
        if parameter_text is None:
            report.without_parameter += 1
            continue
        try:
            secret_text = calls.read_secret_text(secret)
        except Exception as exc:
            report.record_failure(index, exc)
            continue
        if _same_meaning(parameter_text, secret_text):
            report.same += 1
        else:
            report.different += 1
    return report


def mode_line(*, apply: bool, limit: int | None) -> str:
    """Return the first output line, which names the mode of the run.

    Args:
        apply: Whether the run writes the missing parameters.
        limit: Largest number of parameter writes, or None.

    Returns:
        The mode line.
    """
    if not apply:
        return "mode: dry run"
    if limit is None:
        return "mode: apply"
    return f"mode: apply, at most {limit} write{'' if limit == 1 else 's'}"


def report_lines(report: CopyReport) -> list[str]:
    """Return the output lines after the mode line: counts and codes only.

    Args:
        report: The counts of the run.

    Returns:
        The lines, the RESULT line last.
    """
    if report.listing_error is not None:
        return [
            f"listing failed: {report.listing_error}",
            "RESULT: NOT DONE (the secrets could not be listed)",
        ]
    lines = [
        f"secrets: {report.listed}",
        f"parameters there: {report.parameters_there}",
        f"copied: {report.copied}",
        f"already there: {report.already_there}",
        f"same: {report.same}",
        f"different: {report.different}",
        f"failed: {report.failed}",
    ]
    if report.failed:
        counts = report.error_code_counts()
        lines.append("error codes: " + ", ".join(f"{code} {counts[code]}" for code in counts))
    if report.without_parameter:
        lines.append(f"RESULT: NOT DONE ({report.without_parameter} without a parameter)")
    else:
        lines.append("RESULT: OK")
    return lines


def build_clients(
    region: str,
) -> tuple[SecretsManagerListingClientProtocol, ParameterStoreClientProtocol]:
    """Build the two AWS clients of the copy; tests replace this function.

    Args:
        region: AWS region of the tenant secrets and parameters.

    Returns:
        The Secrets Manager client and the Parameter Store client.
    """
    session = boto3.session.Session()
    return (
        cast(
            SecretsManagerListingClientProtocol,
            session.client("secretsmanager", region_name=region),
        ),
        cast(ParameterStoreClientProtocol, session.client("ssm", region_name=region)),
    )


def _region(value: str) -> str:
    """Parse one AWS region name.

    Args:
        value: The raw ``--region`` text.

    Returns:
        The region name.

    Raises:
        argparse.ArgumentTypeError: If the text is not a region name.
    """
    normalized = value.strip()
    if not _REGION_PATTERN.fullmatch(normalized):
        raise argparse.ArgumentTypeError("must be an AWS region name such as us-east-1")
    return normalized


def _secret_prefix(value: str) -> str:
    """Parse the tenant secret prefix the way the hosted server normalizes it.

    Args:
        value: The raw ``--prefix`` text.

    Returns:
        The prefix with exactly one trailing slash.

    Raises:
        argparse.ArgumentTypeError: If the text is not a secret name prefix.
    """
    normalized = value.strip().rstrip("/")
    if not _PREFIX_PATTERN.fullmatch(normalized):
        raise argparse.ArgumentTypeError(
            "must be a Secrets Manager name prefix such as followupboss/prod/tenants/"
        )
    return normalized + "/"


def _positive_integer(value: str) -> int:
    """Parse a write limit of one or more.

    Args:
        value: The raw ``--limit`` text.

    Returns:
        The limit.

    Raises:
        argparse.ArgumentTypeError: If the text is not a whole number of one or
            more.
    """
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number of 1 or more") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a whole number of 1 or more")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    """Build the copy script's argument parser.

    Returns:
        The parser.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Copy each hosted tenant secret from AWS Secrets Manager to a Parameter Store "
            "SecureString parameter. Run it only after the server uses the parameter-store "
            "tenant secret backend. Without --apply nothing is written, and a parameter that "
            "is there is never overwritten. The output holds counts only."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--region",
        required=True,
        type=_region,
        help="AWS region of the tenant secrets, for example us-east-1.",
    )
    parser.add_argument(
        "--prefix",
        required=True,
        type=_secret_prefix,
        help="Tenant secret prefix, the same text as FOLLOWUPBOSS_TENANT_SECRET_PREFIX.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the missing parameters. Without it nothing is written.",
    )
    parser.add_argument(
        "--limit",
        type=_positive_integer,
        help="With --apply, write at most this many parameters in this run.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the copy from the command line and print counts only.

    Args:
        argv: Arguments without the program name; None reads the command line.
        clock: Monotonic clock in seconds.
        sleep: Sleep function in seconds.

    Returns:
        0 when every secret has a parameter, 1 when some have none or the
        listing failed, and 2 on wrong usage or when the AWS clients cannot
        be created.
    """
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        secrets_client, ssm_client = build_clients(args.region)
    except Exception as exc:
        print(
            f"ERROR: the AWS clients could not be created ({_printable_code(exc)}).",
            file=sys.stderr,
        )
        return 2
    print(mode_line(apply=args.apply, limit=args.limit), flush=True)
    report = copy_tenant_secrets(
        secrets_client=secrets_client,
        ssm_client=ssm_client,
        prefix=args.prefix,
        apply=args.apply,
        limit=args.limit,
        clock=clock,
        sleep=sleep,
    )
    for line in report_lines(report):
        print(line)
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
