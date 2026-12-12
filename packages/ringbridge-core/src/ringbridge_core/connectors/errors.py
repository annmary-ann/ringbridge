"""Errors connectors raise. `retryable` tells the outbox whether trying again can help."""

from __future__ import annotations


class ConnectorError(Exception):
    """Base for everything a connector raises on purpose."""

    retryable = False


class InvalidRequestError(ConnectorError):
    """The request can never succeed as given (bad argument, unsupported channel)."""


class NotFoundError(ConnectorError):
    """The appointment or contact doesn't exist (or no longer does)."""


class ConflictError(ConnectorError):
    """The time is taken, or the change clashes with something else."""


class AuthError(ConnectorError):
    """Credentials are missing, wrong or expired. Needs a person to fix the configuration."""


class UnavailableError(ConnectorError):
    """The provider is down, slow or rate-limiting. Trying again later may work."""

    retryable = True


class ConfigError(ConnectorError):
    """The connector block in the AgentSpec, or its environment, is wrong."""
