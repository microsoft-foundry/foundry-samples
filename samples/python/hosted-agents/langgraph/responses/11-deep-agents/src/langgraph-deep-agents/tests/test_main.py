"""Verify additive Blob-tool wiring without changing the existing agent setup."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent
import main


class BlobToolWiringTests(unittest.TestCase):
    def test_research_only_prompt_omits_publication_instructions(self) -> None:
        for explicit_none in (False, True):
            with (
                self.subTest(explicit_none=explicit_none),
                patch.object(agent, "create_deep_agent") as create,
            ):
                tools = [MagicMock()]
                arguments = {"report_export_tool": None} if explicit_none else {}
                agent.build_agent(MagicMock(), MagicMock(), tools, **arguments)
                instructions = create.call_args.kwargs["system_prompt"]
                self.assertNotIn("publish_report", instructions)
                self.assertNotIn("## Report publication", instructions)
                self.assertNotIn("7. **Publish**", instructions)
                self.assertIn("6. **Verify**", instructions)
                self.assertIn("## Report Writing Guidelines", instructions)
                self.assertIs(create.call_args.kwargs["tools"], tools)

    def test_export_tool_enables_publication_step_and_revision_instructions(
        self,
    ) -> None:
        export_tool = MagicMock()
        export_tool.__bool__.return_value = False
        tools = [MagicMock()]
        with patch.object(agent, "create_deep_agent") as create:
            agent.build_agent(MagicMock(), MagicMock(), tools, export_tool)
            instructions = create.call_args.kwargs["system_prompt"]
            self.assertIn("7. **Publish**", instructions)
            self.assertIn("## Report publication", instructions)
            self.assertIn('publish_report(report_name="report-v1.md")', instructions)
            self.assertIn('publish_report(report_name="report-v2.md")', instructions)
            self.assertIn("Microsoft Entra", instructions)
            self.assertIn("--auth-mode login", instructions)
            self.assertNotIn("its expiry", instructions)
            self.assertEqual(create.call_args.kwargs["tools"], [*tools, export_tool])
            self.assertIs(create.call_args.kwargs["subagents"][0]["tools"], tools)

    def test_existing_graph_call_remains_valid_and_researcher_tools_are_unchanged(
        self,
    ) -> None:
        model = MagicMock()
        checkpointer = MagicMock()
        tools = [MagicMock()]
        export_tool = MagicMock()
        with patch.object(agent, "create_deep_agent") as create:
            agent.build_agent(model, checkpointer, tools)
            self.assertIs(create.call_args.kwargs["tools"], tools)
            agent.build_agent(model, checkpointer, tools, export_tool)
            self.assertEqual(create.call_args.kwargs["tools"], [*tools, export_tool])
            researcher = create.call_args.kwargs["subagents"][0]
            self.assertIs(researcher["tools"], tools)
            self.assertEqual(agent.MAX_CONCURRENT_RESEARCH_UNITS, 3)
            self.assertEqual(agent.MAX_RESEARCHER_ITERATIONS, 3)


class BlobCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_credential_is_scoped_to_host_success_and_failure(
        self,
    ) -> None:
        for failure in (False, True):
            with self.subTest(failure=failure):
                exits: list[str] = []
                credential_scope = MagicMock()
                credential_scope.__exit__.side_effect = (
                    lambda *args: exits.append("credential") or False
                )
                credential = credential_scope.__enter__.return_value
                checkpoint_scope = MagicMock()
                checkpoint_scope.__aenter__ = AsyncMock()
                checkpoint_scope.__aexit__ = AsyncMock(
                    side_effect=lambda *args: exits.append("checkpointer") or False
                )
                checkpointer = checkpoint_scope.__aenter__.return_value
                tools = [MagicMock()]
                model = MagicMock()
                model.root_client = MagicMock()
                model.root_client.__exit__.side_effect = (
                    lambda *args: exits.append("root_client") or False
                )
                model.root_async_client = MagicMock()
                model.root_async_client.__aenter__ = AsyncMock(
                    return_value=model.root_async_client
                )
                model.root_async_client.__aexit__ = AsyncMock(
                    side_effect=lambda *args: exits.append("root_async_client")
                    or False
                )
                graph = MagicMock()
                export_tool = MagicMock()
                host = MagicMock()
                host.run_async = AsyncMock(
                    side_effect=RuntimeError("host failed") if failure else None
                )
                with (
                    patch.dict(os.environ, {"PORT": "8091"}),
                    patch.object(main.logging, "basicConfig"),
                    patch.object(
                        main, "DefaultAzureCredential", return_value=credential_scope
                    ),
                    patch.object(
                        main, "FoundryCheckpointSaver", return_value=checkpoint_scope
                    ) as checkpoint_factory,
                    patch.object(
                        main, "load_tools", new=AsyncMock(return_value=tools)
                    ) as load_tools_mock,
                    patch.object(
                        main, "build_chat_model", return_value=model
                    ) as build_model,
                    patch.object(
                        main, "create_report_export_tool", return_value=export_tool
                    ) as create_export,
                    patch.object(main, "build_agent", return_value=graph) as build,
                    patch.object(
                        main, "ResponsesHostServer", return_value=host
                    ) as main_host,
                ):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, "host failed"):
                            await main.main()
                    else:
                        await main.main()
                    checkpoint_factory.assert_called_once_with(user_isolation=True)
                    load_tools_mock.assert_awaited_once_with(credential)
                    build_model.assert_called_once_with(credential)
                    main_host.assert_called_once_with(graph)
                    create_export.assert_called_once_with(credential)
                    build.assert_called_once_with(
                        model, checkpointer, tools, export_tool
                    )
                    host.run_async.assert_awaited_once_with(port=8091)
                    model.root_client.__exit__.assert_called_once()
                    model.root_async_client.__aexit__.assert_awaited_once()
                    credential_scope.__exit__.assert_called_once()
                    checkpoint_scope.__aexit__.assert_awaited_once()
                    self.assertEqual(
                        exits,
                        ["root_async_client", "root_client", "credential", "checkpointer"],
                    )

    async def test_toolbox_startup_failure_cleans_up_credential_and_checkpointer(
        self,
    ) -> None:
        exits: list[str] = []
        credential_scope = MagicMock()
        credential_scope.__exit__.side_effect = (
            lambda *args: exits.append("credential") or False
        )
        credential = credential_scope.__enter__.return_value
        checkpoint_scope = MagicMock()
        checkpoint_scope.__aenter__ = AsyncMock()
        checkpoint_scope.__aexit__ = AsyncMock(
            side_effect=lambda *args: exits.append("checkpointer") or False
        )
        with (
            patch.object(main.logging, "basicConfig"),
            patch.object(
                main, "DefaultAzureCredential", return_value=credential_scope
            ),
            patch.object(
                main, "FoundryCheckpointSaver", return_value=checkpoint_scope
            ),
            patch.object(
                main,
                "load_tools",
                new=AsyncMock(side_effect=RuntimeError("toolbox failed")),
            ) as load_tools_mock,
            patch.object(main, "build_chat_model") as build_model,
            patch.object(main, "create_report_export_tool") as create_export,
            patch.object(main, "build_agent") as build,
            patch.object(main, "ResponsesHostServer") as main_host,
        ):
            with self.assertRaisesRegex(RuntimeError, "toolbox failed"):
                await main.main()
            load_tools_mock.assert_awaited_once_with(credential)
            build_model.assert_not_called()
            create_export.assert_not_called()
            build.assert_not_called()
            main_host.assert_not_called()
            self.assertEqual(exits, ["credential", "checkpointer"])


if __name__ == "__main__":
    unittest.main()
