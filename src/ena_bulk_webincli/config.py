"""Settings shared by every backend: account, service and run mode."""

import os
from dataclasses import dataclass, field
from enum import StrEnum

USERNAME_ENV: str = "WEBIN_USERNAME"
"""Environment variable holding the Webin account name."""

PASSWORD_ENV: str = "WEBIN_PASSWORD"  # noqa: S105 - a variable name
"""Environment variable holding the Webin account password."""


class Environment(StrEnum):
    """Which ENA submission service to use."""

    TEST = "test"
    PRODUCTION = "production"


class Mode(StrEnum):
    """What to ask the submission service to do."""

    VALIDATE = "validate"
    SUBMIT = "submit"


class CredentialsError(Exception):
    """Raised when Webin credentials are missing."""


@dataclass(frozen=True)
class Credentials:
    """A Webin submission account.

    The password is excluded from ``repr`` so that it cannot leak into
    logs or tracebacks. Never write it to a file or a command line.
    """

    username: str
    password: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "Credentials":
        """Read credentials from the environment.

        Returns:
            Credentials built from ``WEBIN_USERNAME`` and
            ``WEBIN_PASSWORD``.

        Raises:
            CredentialsError: If either variable is unset or empty.
        """
        username = os.environ.get(USERNAME_ENV, "").strip()
        password = os.environ.get(PASSWORD_ENV, "")
        missing = [
            name
            for name, value in (
                (USERNAME_ENV, username),
                (PASSWORD_ENV, password),
            )
            if not value
        ]
        if missing:
            raise CredentialsError(
                "Missing environment variable(s): " + ", ".join(missing)
            )
        return cls(username=username, password=password)
