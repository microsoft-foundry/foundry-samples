"""Handle a Teams direct message with a single GitHub Copilot SDK turn."""

import logging
import os
from functools import partial
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from azure.ai.agentserver.activity import ActivityAgentServerHost
from azure.ai.agentserver.core import configure_observability
from azure.identity.aio import DefaultAzureCredential
from copilot import CopilotClient, ProviderConfig, ToolSet
from copilot.generated.rpc import PermissionDecisionUserNotAvailable
from microsoft_agents.hosting.core import AgentApplication, TurnContext, TurnState

logger = logging.getLogger(__name__)


async def ask_copilot(prompt: str) -> str:
    endpoint = os.environ["FOUNDRY_PROJECT_ENDPOINT"].rstrip("/")
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise ValueError("FOUNDRY_PROJECT_ENDPOINT must be an HTTPS project endpoint")
    model = os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"]
    async with DefaultAzureCredential() as credential:
        token = await credential.get_token("https://ai.azure.com/.default")
    provider = ProviderConfig(
        type="azure",
        base_url=endpoint,
        wire_api="responses",
        bearer_token=token.token,
    )

    # Discard the CLI's local turn data when the request finishes.
    with TemporaryDirectory(prefix="copilot-autopilot-") as turn_dir:
        async with CopilotClient(
            mode="empty",
            base_directory=turn_dir,
            working_directory=turn_dir,
            use_logged_in_user=False,
            log_level="error",
        ) as client:
            async with await client.create_session(
                model=model,
                provider=provider,
                system_message={
                    "mode": "replace",
                    "content": "Answer the Teams message concisely. You can only respond with text.",
                },
                available_tools=[],
                excluded_tools=ToolSet().add_builtin("*").add_custom("*").add_mcp("*"),
                on_permission_request=lambda _request, _invocation: (
                    PermissionDecisionUserNotAvailable()
                ),
                enable_config_discovery=False,
                streaming=False,
            ) as session:
                reply = await session.send_and_wait(prompt, timeout=45)
    if reply is None or not (text := (reply.data.content or "").strip()):
        raise RuntimeError("Copilot returned no text")
    return text


def is_teams_direct_message(context: TurnContext) -> bool:
    activity = context.activity
    return (
        activity.type == "message"
        and activity.channel_id is not None
        and activity.channel_id.channel == "msteams"
        and activity.conversation is not None
        and activity.conversation.conversation_type == "personal"
    )


def register_handlers(agent: AgentApplication[TurnState]) -> None:
    async def on_direct_message(context: TurnContext, _state: TurnState) -> None:
        if not (prompt := (context.activity.text or "").strip()):
            return
        try:
            reply = await ask_copilot(prompt)
        except Exception as error:
            logger.warning("Copilot turn failed: %s", type(error).__name__)
            reply = "Sorry, I couldn't answer that message. Try again shortly."
        await context.send_activity(reply)

    agent.add_route(is_teams_direct_message, on_direct_message)


def build_app() -> ActivityAgentServerHost:
    host = ActivityAgentServerHost(
        digital_worker=True,
        configure_observability=partial(
            configure_observability,
            instrumentation_options={"openai_agents": {"enabled": False}},
        ),
    )
    register_handlers(host.agent_app)
    return host


if __name__ == "__main__":
    build_app().run()
