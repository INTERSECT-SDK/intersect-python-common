"""This module contains core messaging definitions relating to user-defined functions.

This module is internal-facing and should not be used directly by users.

Services have two associated channels which handle userspace messages: their request channel
and their response channel. Services always CONSUME messages from these channels, but never PRODUCE messages
on these channels. (A message is always sent in the receiver's namespace).

The response channel is how the service handles external requests, the request channel is used when this service itself
needs to make external requests through INTERSECT.

Services should ALWAYS be CONSUMING from their userspace channel.
They should NEVER be PRODUCING messages on their userspace channel.

Clients should be CONSUMING from their userspace channel, but should only get messages
from services they explicitly messaged.
"""

import datetime
import uuid
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, field_serializer

from ...constants import SYSTEM_OF_SYSTEM_REGEX
from ...core_definitions import (
    IntersectDataHandler,
    IntersectEncryptionScheme,
)
from ...version import intersect_sdk_version_string

MessageState = Literal[
    'ERROR',  # something threw an Exception and this Request/Response chain is OVER
    'DATA_REQUEST_PROCESSING_STARTED',  # calling Data Plane to send the request body
    'USER_FUNCTION_PROCESSING_STARTED',  # calling user function
    'DATA_RESPONSE_PROCESSING_STARTED',  # calling Data Plane to send the response body
    'COMPLETE',  # Response is done. ALWAYS the message state from a Request.
]


class UserspaceMessageHeaders(BaseModel):
    """ALL request/response/command messages must contain this header.

    We do not include the content type of the message in the header, it is handled separately.
    """

    message_id: Annotated[uuid.UUID, Field(description='Unique message ID')]
    """
    ID of the message.
    """

    campaign_id: Annotated[uuid.UUID, Field(description='ID associated with a campaign')]
    """
    ID of the campaign. For Clients, this should be set once per run, and then not changed. For orchestrators, this is associated with a campaign.
    """

    request_id: Annotated[
        uuid.UUID,
        Field(
            description='ID associated with a specific request message and response message sequence'
        ),
    ]
    """
    ID of the request. A Client/orchestrator generates this ID for each request message it sends, and the Service generates a response message with this ID.
    """

    source: Annotated[
        str, Field(description='source of the message', pattern=SYSTEM_OF_SYSTEM_REGEX)
    ]
    """
    source of the message
    """

    destination: Annotated[
        str, Field(description='destination of the message', pattern=SYSTEM_OF_SYSTEM_REGEX)
    ]
    """
    destination of the message
    """

    created_at: Annotated[
        AwareDatetime,
        Field(
            description='the UTC timestamp of message creation',
        ),
    ]
    """
    created timestamp - should meet ISO-8601 format, always in UTC
    """

    sdk_version: Annotated[
        str,
        Field(
            pattern=r'^\d+\.\d+\.\d+$',
            description="SemVer string of SDK's version, used to check for compatibility",
        ),
    ]
    """
    The version of the SDK sending over the messages. Will be used to determine:
    - if two systems can communicate. SDKs will always be compatible if they share minor/bugfix versions.
      SDKs should be assumed NOT to be compatible if they don't share the major version.
    """

    operation_id: Annotated[
        str,
        Field(
            description='Name of capability and operation we want to call, in the format ${CAPABILITY_NAME}.${FUNCTION_NAME}'
        ),
    ]
    """
    The name of the operation we want to call. For Services, this indicates the operation which will be called; for Clients, this is the operation which was called.

    This maps to the format ${CAPABILITY_NAME}.${FUNCTION_NAME} .
    """

    data_handler: Annotated[
        IntersectDataHandler,
        Field(
            IntersectDataHandler.MESSAGE,
            description='Code signifying where data is stored.',
        ),
    ]
    """
    Code signifying where data is stored. If this value = IntersectDataHandler.MESSAGE (0), the data is directly in the payload.

    If the value equals anything else, the payload signifies the _pointer_ to the data. For example, if this value signifies MinIO
    usage, the payload would indicate the URI to where the data is stored on MinIO.
    """

    message_state: Annotated[
        MessageState,
        Field(
            'COMPLETE',
            description='If request message - always COMPLETE. If response message: Current state of the request as handled by the Service. COMPLETE = finished processing with success. ERROR = finished processing with error. Other responses indicate that processing is ongoing.',
        ),
    ]
    """
    Primary control flow logic for Clients/Orchestrators in determining how to handle the message.
    """

    encryption_scheme: Annotated[
        IntersectEncryptionScheme,
        Field(
            'NONE',
            description='How the payload is encrypted. A Service always responds with the scheme of the request, unless it was not able to decrypt the request.',
        ),
    ]
    """
    How the payload is encrypted. If the data is not directly in the payload, this applies to the stored data and not to the pointer.
    """

    requester_public_key: Annotated[
        str | None,
        Field(
            None,
            description='Public key which the Service uses to encrypt its response. Only needed on request messages which use encryption.',
        ),
    ]
    """
    Public key of whoever sent the request, needed if encryption_scheme is not NONE. Services do not set this on responses.
    """

    # make sure all non-string fields are serialized into strings, even in Python code

    @field_serializer('message_id', 'request_id', 'campaign_id', mode='plain')
    def _ser_uuid(self, uuid: uuid.UUID) -> str:
        return str(uuid)

    @field_serializer('created_at', mode='plain')
    def _ser_datetime(self, dt: datetime.datetime) -> str:
        return dt.isoformat()

    # @field_serializer('has_error', mode='plain')
    # def _ser_boolean(self, boolean: bool) -> str:
    #     return str(boolean).lower()

    @field_serializer('data_handler', mode='plain')
    def _ser_enum(self, enum: IntersectDataHandler) -> str:
        return enum.value


def create_userspace_message_headers(
    source: str,
    destination: str,
    operation_id: str,
    data_handler: IntersectDataHandler,
    campaign_id: uuid.UUID,
    request_id: uuid.UUID,
    message_state: MessageState = 'COMPLETE',
    encryption_scheme: IntersectEncryptionScheme = 'NONE',
    requester_public_key: str | None = None,
) -> dict[str, str]:
    """Generate raw headers and write them into a generic data structure which can be handled by any broker protocol."""
    return UserspaceMessageHeaders(
        message_id=uuid.uuid4(),
        campaign_id=campaign_id,
        request_id=request_id,
        source=source,
        destination=destination,
        sdk_version=intersect_sdk_version_string,
        created_at=datetime.datetime.now(tz=datetime.timezone.utc),
        operation_id=operation_id,
        data_handler=data_handler,
        message_state=message_state,
        encryption_scheme=encryption_scheme,
        requester_public_key=requester_public_key,
    ).model_dump(by_alias=True, exclude_none=True)


def encryption_context(headers: UserspaceMessageHeaders | dict[str, str]) -> bytes:
    """Get the 'context' argument for encrypting or decrypting the payload which belongs to these headers.

    This ties the payload to one request, one operation, and one direction.
    """
    if isinstance(headers, UserspaceMessageHeaders):
        headers = headers.model_dump(exclude_none=True)
    return '|'.join(
        headers[key]
        for key in ('encryption_scheme', 'request_id', 'operation_id', 'source', 'destination')
    ).encode()


def validate_userspace_message_headers(raw_headers: dict[str, str]) -> UserspaceMessageHeaders:
    """Validate raw headers and return the object.

    Raises:
      pydantic.ValidationError - if the headers were missing any essential information
    """
    return UserspaceMessageHeaders(**raw_headers)  # type: ignore[arg-type]
