"""Offline checks for replay, overlapping Activities and uncertain writes."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import unittest

from agent.idempotency import IdempotencyError, IdempotencyStore
from agent.mcp_client import BASE_FIELDS, MUTABLE_FIELDS, Conflict, UnknownEffect
from agent.models import Caller, Item, ModelInterpretation, MutationResult, Scope
from agent.settings import Settings
from agent.workflow import DevOpsWorkflow, TurnProgress, replay

TENANT = "22222222-2222-4333-8444-555555555555"
CALLER = Caller("77777777-2222-4333-8444-555555555555", TENANT, "44444444-2222-4333-8444-555555555555",
                "conversation-1", "activity-1", "33333333-2222-4333-8444-555555555555")
SETTINGS = Settings(project_endpoint="https://example.services.ai.azure.com/api/projects/sample", model="offline-model",
    runtime_client_id="11111111-2222-4333-8444-555555555555", hosted_tenant=TENANT,
    scope=Scope("sample-org", "SampleProject", "SampleTeam", "Microsoft.RequirementCategory",
                item_type="Issue", area="SampleProject\\Board", iteration="SampleProject"))
METADATA = {"name": "Issue", "fields": [{"referenceName": name} for name in sorted(set(BASE_FIELDS) | MUTABLE_FIELDS)],
            "states": [{"name": "To Do"}, {"name": "Done"}]}
MESSAGE = 'Create an Issue titled "Offline save crash"'
UPDATE = 'Set #101 title to "Offline save crash"'


class Reasoner:
    async def interpret(self, message):
        result = ({"kind": "change", "speech_act": "action_request", "request": {
            "action": "fields", "target_id": 101, "fields": {"title": "Offline save crash"}}}
            if message == UPDATE else {"kind": "create", "speech_act": "action_request",
                "fields": {"title": "Offline save crash"}})
        return ModelInterpretation.model_validate({"result": result}).result


class FakeAdo:
    def __init__(self, *, failure=None, hold=False):
        self.failure, self.writes, self.hold = failure, 0, hold
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def backlog_metadata(self, **_kwargs):
        return {"id": "Microsoft.RequirementCategory", "workItemTypes": [{"name": "Issue"}]}

    async def type_metadata(self, _kind=None):
        return METADATA

    async def validate(self, fields, target=None, *, item_type=None):
        pass

    async def create(self, fields, *, item_type=None):
        return await self.dispatch(301, 1)

    async def update(self, target, fields, *, board=None):
        return await self.dispatch(target.id, target.revision + 1)

    async def dispatch(self, item_id, revision):
        self.writes += 1
        self.entered.set()
        if self.hold:
            await self.release.wait()
        if self.failure is not None:
            raise self.failure
        return MutationResult(id=item_id, revision=revision,
            url=f"https://dev.azure.com/sample-org/SampleProject/_workitems/edit/{item_id}")

    async def get_scoped(self, item_id, *, board=None):
        return Item(id=item_id, revision=1, item_type="Issue", title="Old title", state="To Do",
                    area="SampleProject\\Board", iteration="SampleProject", field_names=["System.Title"],
                    url=f"https://dev.azure.com/sample-org/SampleProject/_workitems/edit/{item_id}")

    async def get_item(self, item_id, **_kwargs):
        return (await self.get_scoped(item_id)).model_copy(update={"title": "Offline save crash"})


async def deliver(store, ado, caller=CALLER, message=MESSAGE):
    operation, acquired = await store.begin(caller, message)
    if not acquired:
        return replay(operation)

    async def reasoner():
        return Reasoner()

    @asynccontextmanager
    async def connection():
        yield ado

    workflow = DevOpsWorkflow(SETTINGS, store, progress=TurnProgress(), reasoner_factory=reasoner,
                             ado_context=connection)
    return await workflow.handle(caller, message, token=operation.token)


class IdempotencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_identical_activity_replays_without_second_write(self):
        store, ado = IdempotencyStore(), FakeAdo()
        first = await deliver(store, ado)
        self.assertEqual("confirmed", first.effect)
        self.assertEqual(first, await deliver(store, ado))
        self.assertEqual(1, ado.writes)

    async def test_reused_activity_id_with_different_content_keeps_original_result(self):
        store, ado = IdempotencyStore(), FakeAdo()
        first = await deliver(store, ado)
        with self.assertRaisesRegex(IdempotencyError, "different content"):
            await deliver(store, ado, message='Create an Issue titled "Other"')
        self.assertEqual(first, await deliver(store, ado))
        self.assertEqual(1, ado.writes)

    async def test_overlapping_activity_cannot_dispatch_a_second_write(self):
        store, ado = IdempotencyStore(), FakeAdo(hold=True)
        first = asyncio.create_task(deliver(store, ado))
        try:
            await asyncio.wait_for(ado.entered.wait(), timeout=2)
            with self.assertRaisesRegex(IdempotencyError, "in flight"):
                await asyncio.wait_for(deliver(store, ado, caller=replace(CALLER, activity="activity-2")), timeout=2)
        finally:
            ado.release.set()
            reply = await first
        self.assertEqual("confirmed", reply.effect)
        self.assertEqual(reply, await deliver(store, ado))
        self.assertEqual(1, ado.writes)

    async def test_revision_conflict_is_terminal_without_retry(self):
        store, ado = IdempotencyStore(), FakeAdo(failure=Conflict("revision changed"))
        first = await deliver(store, ado, message=UPDATE)
        self.assertEqual("none", first.effect)
        self.assertIn("changed", first.text)
        self.assertEqual(first, await deliver(store, ado, message=UPDATE))
        saved, acquired = await store.begin(CALLER, UPDATE)
        self.assertFalse(acquired)
        self.assertEqual("failed", saved.status)
        self.assertEqual(1, ado.writes)

    async def test_timeout_after_dispatch_preserves_unknown_effect_without_retry(self):
        store, ado = IdempotencyStore(), FakeAdo(failure=UnknownEffect("timed out after dispatch"))
        first = await deliver(store, ado)
        self.assertEqual("unknown", first.effect)
        self.assertEqual(first, await deliver(store, ado))
        saved, acquired = await store.begin(CALLER, MESSAGE)
        self.assertFalse(acquired)
        self.assertEqual(("uncertain", first), (saved.status, saved.reply))
        self.assertEqual(1, ado.writes)


if __name__ == "__main__":
    unittest.main()
