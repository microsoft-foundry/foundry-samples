"""Meeting lifecycle binding and transcript evidence indexing."""

from __future__ import annotations

import hashlib
import logging
import asyncio
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from microsoft_agents.activity import Activity
from microsoft_teams.api.activities.event.meeting_end import MeetingEndEventValue
from microsoft_teams.api.activities.event.meeting_start import MeetingStartEventValue
from microsoft_teams.api.models import ChannelData

from ..state import MeetingEvidence, MeetingOccurrence, WorkstreamState
from .analysis import MAX_SOURCE_CHARS, MeetingEvidenceExtractor
from .workiq import MeetingWorkIQ
from .workiq import WorkIQError

logger = logging.getLogger(__name__)
MAX_NOTIFICATION_CHARS = 64_000
MAX_TRANSCRIPTS = 8
MAX_OCCURRENCES = 20
MAX_EVIDENCE_RECORDS = 20
ARTIFACT_ATTEMPTS = 3
ARTIFACT_RETRY_SECONDS = 5
MEETING_HORIZON = timedelta(hours=24)
TRANSCRIPT_GRACE = timedelta(minutes=5)
INVALID_VIEWER_URL = re.compile(r"[\s\\\x00-\x1f\x7f]")


def _fits_other_occurrence(
    record: MeetingOccurrence, other: MeetingOccurrence, moment: datetime,
) -> bool:
    """Whether another observed occurrence of the same meeting also fits the time."""
    if (
        other.occurrence_id == record.occurrence_id
        or other.chat_id != record.chat_id
        or other.join_url != record.join_url
    ):
        return False
    if other.ended_at is not None:
        latest = other.ended_at + TRANSCRIPT_GRACE
    else:
        latest = other.started_at + MEETING_HORIZON
    return other.started_at <= moment <= latest


def pending_occurrences(
    state: WorkstreamState,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[MeetingOccurrence]:
    if (start is None) != (end is None):
        raise ValueError("Both pending-occurrence bounds are required.")
    start_utc = utc_time(start) if start is not None else None
    end_utc = utc_time(end) if end is not None else None
    return sorted(
        (
            item for item in state.occurrences.values()
            if item.ended_at is not None
            and item.occurrence_id not in state.meeting_evidence
            and (
                start_utc is None
                or start_utc <= utc_time(item.ended_at) < end_utc
            )
        ),
        key=lambda item: item.ended_at,
    )


def utc_time(value: datetime | str) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )
    if parsed.tzinfo is None:
        raise ValueError("Meeting timestamps must include an offset.")
    return parsed.astimezone(timezone.utc)


def trim_meeting_state(state: WorkstreamState) -> None:
    for occurrence_id, occurrence in list(state.occurrences.items()):
        if (
            occurrence.status == "indexed"
            and occurrence_id not in state.meeting_evidence
        ):
            state.occurrences.pop(occurrence_id)

    def retention_time(occurrence_id: str) -> datetime:
        occurrence = state.occurrences.get(occurrence_id)
        if occurrence is not None:
            return occurrence.ended_at or occurrence.started_at
        return state.meeting_evidence[occurrence_id].ended_at

    while len(state.occurrences) > MAX_OCCURRENCES:
        oldest = min(state.occurrences, key=retention_time)
        state.occurrences.pop(oldest)
        state.meeting_evidence.pop(oldest, None)
    while len(state.meeting_evidence) > MAX_EVIDENCE_RECORDS:
        oldest = min(state.meeting_evidence, key=retention_time)
        state.meeting_evidence.pop(oldest)
        state.occurrences.pop(oldest, None)


class RecordingAvailable:
    def __init__(
        self, chat_id: str, started_at: datetime, call_id: str | None,
        viewer_url: str | None,
    ) -> None:
        self.chat_id = chat_id
        self.started_at = started_at
        self.call_id = call_id
        self.viewer_url = viewer_url

    @classmethod
    def from_activity(cls, activity: Activity) -> RecordingAvailable | None:
        text = (activity.text or "").strip()
        if activity.type != "message" or not text.startswith("<URIObject"):
            return None
        if len(text) > MAX_NOTIFICATION_CHARS or "<!DOCTYPE" in text or "<!ENTITY" in text:
            return None
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError:
            return None
        status, content = root.find("RecordingStatus"), root.find("RecordingContent")
        if (
            root.tag != "URIObject"
            or root.get("type") != "Video.2/CallRecording.1"
            or status is None
            or status.get("status") != "Success"
            or content is None
            or "Transcript" not in content.get("contentTypes", "").split("+")
            or activity.conversation is None
            or not activity.conversation.id
        ):
            return None
        timestamp = content.get("timestamp")
        if not timestamp:
            return None
        try:
            started_at = utc_time(timestamp)
        except ValueError:
            return None
        identifier = root.find("./Identifiers/Id[@type='callId']")
        call_id = (identifier.get("value") or "").strip() if identifier is not None else ""
        viewer_url = None
        for item in content.findall("item"):
            if item.get("type") != "onedriveForBusinessVideo":
                continue
            uri = item.get("uri")
            if (
                not isinstance(uri, str)
                or len(uri) > 4096
                or INVALID_VIEWER_URL.search(uri)
            ):
                logger.warning("Ignoring invalid recording viewer link")
                continue
            try:
                parsed = urlsplit(uri)
                host = parsed.hostname or ""
                port = parsed.port
            except ValueError:
                logger.warning("Ignoring invalid recording viewer link")
                continue
            if (
                parsed.scheme == "https"
                and host.endswith(".sharepoint.com")
                and parsed.username is None
                and parsed.password is None
                and port in {None, 443}
            ):
                viewer_url = quote(uri, safe=":/?&=%#@+,$;~-_.")
                break
        return cls(activity.conversation.id, started_at, call_id or None, viewer_url)


def is_supported_meeting_activity(activity: Activity) -> bool:
    conversation = activity.conversation
    tenant_id = activity.get_agentic_tenant_id()
    channel_data = activity.channel_data or {}
    if isinstance(channel_data, ChannelData):
        channel_tenant_id = (
            channel_data.tenant.id if channel_data.tenant else None
        )
    elif isinstance(channel_data, dict):
        channel_tenant = channel_data.get("tenant", {})
        if not isinstance(channel_tenant, dict):
            return False
        channel_tenant_id = channel_tenant.get("id")
    else:
        return False
    tenant_ids = [
        tenant for tenant in (
            conversation.tenant_id if conversation else None,
            channel_tenant_id,
        )
        if tenant is not None
    ]
    return bool(
        activity.channel_id
        and activity.channel_id.channel == "msteams"
        and activity.is_agentic_request()
        and activity.get_agentic_user()
        and activity.get_agentic_instance_id()
        and tenant_id
        and conversation
        and conversation.id
        and conversation.conversation_type != "channel"
        and (conversation.conversation_type == "groupChat" or conversation.is_group is True)
        and tenant_ids
        and all(
            isinstance(tenant, str)
            and tenant.casefold() == tenant_id.casefold()
            for tenant in tenant_ids
        )
    )


def meeting_chat_id(
    activity: Activity, event: MeetingStartEventValue | MeetingEndEventValue,
) -> str:
    if not is_supported_meeting_activity(activity):
        raise ValueError("A consistent authenticated Teams meeting context is required.")
    if any(not value.strip() for value in (
        event.id, event.title, event.meeting_type, event.join_url,
    )):
        raise ValueError("Meeting event fields must not be empty.")
    if event.meeting_type.strip() != "Scheduled":
        raise ValueError("Only scheduled, non-channel meetings are supported.")
    utc_time(event.start_time if isinstance(event, MeetingStartEventValue) else event.end_time)
    return activity.conversation.id


class MeetingIndexer:
    def __init__(
        self, state: WorkstreamState, workiq: MeetingWorkIQ,
        analysis: MeetingEvidenceExtractor,
    ) -> None:
        self.state = state
        self.workiq = workiq
        self.analysis = analysis

    async def start(self, event: MeetingStartEventValue, chat_id: str) -> None:
        join_url = event.join_url.strip()
        started_at = utc_time(event.start_time)
        occurrence_id = hashlib.sha256(
            f"{chat_id}\n{join_url}\n{started_at.isoformat()}".encode()
        ).hexdigest()
        if occurrence_id in self.state.occurrences:
            return
        if any(
            item.chat_id == chat_id
            and item.ended_at is None
            and item.started_at >= started_at - MEETING_HORIZON
            for item in self.state.occurrences.values()
        ):
            raise ValueError("A prior meeting occurrence has no observed end.")
        source_url = f"https://teams.microsoft.com/l/chat/{quote(chat_id, safe='')}/conversations"
        self.state.occurrences[occurrence_id] = MeetingOccurrence(
            occurrence_id=occurrence_id,
            meeting_id=None,
            chat_id=chat_id,
            join_url=join_url,
            started_at=started_at,
            source_url=source_url,
        )
        self._trim()

    async def end(self, event: MeetingEndEventValue, chat_id: str) -> None:
        ended_at = utc_time(event.end_time)
        join_url = event.join_url.strip()
        if any(
            item.chat_id == chat_id
            and item.join_url == join_url
            and item.ended_at == ended_at
            for item in self.state.occurrences.values()
        ):
            logger.info("Ignoring repeated meeting end.")
            return
        matches = [
            item for item in self.state.occurrences.values()
            if item.chat_id == chat_id
            and item.join_url == join_url
            and item.ended_at is None
            and timedelta(0) <= ended_at - item.started_at <= MEETING_HORIZON
        ]
        if len(matches) != 1:
            raise ValueError("No unique observed start matches this meeting end.")
        matches[0].ended_at = ended_at
        matches[0].status = "ended"

    async def recording_available(self, signal: RecordingAvailable) -> bool:
        matches = [
            item for item in self.state.occurrences.values()
            if item.chat_id == signal.chat_id
            and item.ended_at is not None
            and item.started_at <= signal.started_at <= item.ended_at
        ]
        if len(matches) != 1:
            logger.info("Transcript notification did not match one ended occurrence.")
            return False
        record = matches[0]
        if record.status == "indexed":
            return True
        if signal.call_id:
            if record.call_id and record.call_id != signal.call_id:
                raise ValueError("The occurrence call binding changed.")
            record.call_id = signal.call_id
        for attempt in range(ARTIFACT_ATTEMPTS):
            try:
                if await self._index_occurrence(record, signal.viewer_url):
                    return True
            except WorkIQError as error:
                if error.status != 404:
                    raise
                logger.warning(
                    "Meeting transcript is not readable yet after notification: "
                    "status=%s code=%s correlation_id=%s",
                    error.status, error.code, error.correlation_id,
                )
            if attempt < ARTIFACT_ATTEMPTS - 1:
                await asyncio.sleep(ARTIFACT_RETRY_SECONDS)
        logger.warning("Meeting transcript remained unavailable after readiness retries.")
        return False

    async def refresh_pending(
        self, occurrences: list[MeetingOccurrence],
    ) -> int:
        """Index newly available transcripts for observed ended occurrences."""
        indexed = 0
        # Indexing trims state; keep the competing windows stable for the batch.
        observed = list(self.state.occurrences.values())
        for record in occurrences:
            try:
                if await self._index_occurrence(record, None, observed):
                    indexed += 1
            except ValueError as error:
                logger.warning(
                    "Pending meeting refresh skipped: error=%s status=none "
                    "correlation_id=none",
                    type(error).__name__,
                )
            except WorkIQError as error:
                if error.status != 404:
                    raise
                logger.warning(
                    "Pending meeting refresh skipped: error=%s status=%s "
                    "correlation_id=%s",
                    type(error).__name__,
                    error.status,
                    error.correlation_id,
                )
        return indexed

    async def _index_occurrence(
        self, record: MeetingOccurrence, viewer_url: str | None,
        observed: list[MeetingOccurrence] | None = None,
    ) -> bool:
        if record.status == "indexed":
            return True
        if observed is None:
            observed = list(self.state.occurrences.values())
        meeting = await self.workiq.meeting_in_chat(record.join_url, record.chat_id)
        if record.meeting_id is None:
            record.meeting_id = meeting["id"]
            logger.info("Completed deferred meeting binding.")
        elif meeting["id"] != record.meeting_id:
            raise ValueError("The meeting binding changed.")
        meeting_id = record.meeting_id
        if meeting_id is None:
            raise ValueError("The meeting binding is unavailable.")
        listing = await self.workiq.list_transcripts(
            meeting_id, call_id=record.call_id,
        )
        if listing["has_more"]:
            raise ValueError("Transcript listing is incomplete.")
        selected: list[dict] = []
        for item in listing["items"]:
            if not isinstance(item, dict) or not item.get("id"):
                raise ValueError("Transcript metadata is incomplete.")
            if record.call_id:
                if not item.get("callId"):
                    raise ValueError(
                        "A transcript lacks its call ID; refusing to guess."
                    )
                if item.get("callId") != record.call_id:
                    continue
            else:
                raw_time = item.get("endDateTime") or item.get("createdDateTime")
                if not raw_time:
                    raise ValueError("Transcript metadata lacks occurrence time.")
                transcript_time = utc_time(raw_time)
                if not record.started_at <= transcript_time <= record.ended_at + TRANSCRIPT_GRACE:
                    continue
                if any(
                    _fits_other_occurrence(record, other, transcript_time)
                    for other in observed
                ):
                    logger.info(
                        "A transcript fits two observed occurrences; "
                        "waiting for the call ID."
                    )
                    return False
            selected.append(item)
        if not selected:
            return False
        if len(selected) > MAX_TRANSCRIPTS:
            raise ValueError("Too many transcript segments for complete indexing.")
        sources = {
            f"transcript:{item['id']}": await self.workiq.get_transcript(
                meeting_id, item["id"],
            )
            for item in selected
        }
        if sum(len(text) for text in sources.values()) > MAX_SOURCE_CHARS:
            raise ValueError("Meeting transcripts exceed the complete-analysis limit.")
        facts = await self.analysis.extract(sources)
        source_url = (
            viewer_url
            if len(selected) == 1 and viewer_url is not None
            else record.source_url
        )
        self.state.meeting_evidence[record.occurrence_id] = MeetingEvidence(
            occurrence_id=record.occurrence_id,
            meeting_id=meeting_id,
            chat_id=record.chat_id,
            call_id=record.call_id,
            started_at=record.started_at,
            ended_at=record.ended_at,
            source_url=source_url,
            transcript_ids=[item["id"] for item in selected],
            facts=facts,
            indexed_at=datetime.now(timezone.utc),
        )
        record.status = "indexed"
        self._trim()
        return True

    def _trim(self) -> None:
        trim_meeting_state(self.state)
