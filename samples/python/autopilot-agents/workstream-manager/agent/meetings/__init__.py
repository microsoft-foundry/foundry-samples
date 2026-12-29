"""Meeting lifecycle, transcript access, and evidence extraction."""

from .analysis import MAX_SOURCE_CHARS, MeetingEvidenceExtractor
from .indexer import (
    MAX_EVIDENCE_RECORDS,
    MAX_OCCURRENCES,
    MeetingIndexer,
    RecordingAvailable,
    is_supported_meeting_activity,
    meeting_chat_id,
    pending_occurrences,
    trim_meeting_state,
)
from .workiq import (
    MAX_MCP_RESPONSE_BYTES,
    WORKIQ_ENDPOINT,
    WORKIQ_SCOPE,
    MeetingWorkIQ,
    WorkIQError,
    bound_response,
)

__all__ = [
    "MAX_EVIDENCE_RECORDS",
    "MAX_MCP_RESPONSE_BYTES",
    "MAX_OCCURRENCES",
    "MAX_SOURCE_CHARS",
    "WORKIQ_ENDPOINT",
    "WORKIQ_SCOPE",
    "MeetingEvidenceExtractor",
    "MeetingIndexer",
    "MeetingWorkIQ",
    "RecordingAvailable",
    "WorkIQError",
    "bound_response",
    "is_supported_meeting_activity",
    "meeting_chat_id",
    "pending_occurrences",
    "trim_meeting_state",
]
