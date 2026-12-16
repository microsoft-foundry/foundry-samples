# Copyright (c) Microsoft. All rights reserved.

import asyncio
import os

from agent_framework import Agent
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import FoundryToolbox, ResponsesHostServer
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


async def main():
    credential = DefaultAzureCredential()

    # FoundryToolbox resolves the toolbox endpoint from the environment
    # (TOOLBOX_ENDPOINT, or FOUNDRY_PROJECT_ENDPOINT + TOOLBOX_NAME) and authenticates
    # every request with the credential. The toolbox proxies the call to the Azure AI
    # Search knowledge base using the agent's managed identity, which is configured on
    # the `knowledge-base-mcp` connection in agent.manifest.yaml. The hosting server
    # enters the agent, which connects the toolbox on first use and closes it at shutdown.
    toolbox = FoundryToolbox(credential, name="knowledge_base")

    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"],
        credential=credential,
    )

    agent = Agent(
        client=client,
        instructions=(
            "You are a helpful assistant. Use the knowledge base tool to answer "
            "user questions. Answer only when the knowledge base tool output "
            "includes retrieved source references; if no matching source citations "
            "are returned or the sources don't answer the question, respond with "
            "'I don't know' and do not answer from general model knowledge. When "
            "you use information from the knowledge base, include citations to "
            "the retrieved sources."
        ),
        tools=toolbox,
        # History will be managed by the hosting infrastructure, thus there
        # is no need to store history by the service. Learn more at:
        # https://developers.openai.com/api/reference/resources/responses/methods/create
        default_options={"store": False},
    )

    server = ResponsesHostServer(agent)
    await server.run_async()


if __name__ == "__main__":
    asyncio.run(main())
