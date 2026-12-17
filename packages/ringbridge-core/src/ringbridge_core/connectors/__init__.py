"""The connector SDK: provider protocols, domain types, errors and the registry (ADR-0007).

Write a connector by implementing one or more protocols, wrapping it in a `ConnectorFactory`,
and registering the factory under the `ringbridge.connectors` entry point. Prove it with the
contract suite in `ringbridge_connectors.testing`. Guide: docs/connectors/authoring.md.
"""

from ringbridge_core.connectors.errors import (
    AuthError,
    ConfigError,
    ConflictError,
    ConnectorError,
    InvalidRequestError,
    NotFoundError,
    UnavailableError,
)
from ringbridge_core.connectors.hours import OpeningHours
from ringbridge_core.connectors.protocols import (
    AnyProvider,
    CalendarProvider,
    CRMProvider,
    MessagingProvider,
)
from ringbridge_core.connectors.registry import (
    ENTRY_POINT_GROUP,
    PROTOCOLS,
    ChannelRouter,
    ConnectorContext,
    ConnectorFactory,
    Registry,
)
from ringbridge_core.connectors.types import (
    KINDS,
    Appointment,
    Attendee,
    AvailabilityQuery,
    BookingRequest,
    CallNote,
    Channel,
    Contact,
    ContactInput,
    Kind,
    Message,
    SendResult,
    TimeSlot,
    e164,
)

__all__ = [
    "ENTRY_POINT_GROUP",
    "KINDS",
    "PROTOCOLS",
    "AnyProvider",
    "Appointment",
    "Attendee",
    "AuthError",
    "AvailabilityQuery",
    "BookingRequest",
    "CRMProvider",
    "CalendarProvider",
    "CallNote",
    "Channel",
    "ChannelRouter",
    "ConfigError",
    "ConflictError",
    "ConnectorContext",
    "ConnectorError",
    "ConnectorFactory",
    "Contact",
    "ContactInput",
    "InvalidRequestError",
    "Kind",
    "Message",
    "MessagingProvider",
    "NotFoundError",
    "OpeningHours",
    "Registry",
    "SendResult",
    "TimeSlot",
    "UnavailableError",
    "e164",
]
