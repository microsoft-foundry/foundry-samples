# Copyright (c) Microsoft. All rights reserved.

"""Hybrid LangGraph Responses agent for Foundry and on-premises hosts."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack
from pathlib import Path

from azure.ai.agentserver.core import AgentConfig
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_azure_ai.agents.hosting import ResponsesHostServer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.store.sqlite import AsyncSqliteStore
from langmem import create_manage_memory_tool, create_search_memory_tool
from model import build_chat_model, get_api_key
from sqlite_conversation_chain_store import SqliteConversationChainStore
from sqlite_response_store import SqliteResponseStore

load_dotenv()

tools = [
    create_manage_memory_tool(
        namespace="memories",
        instructions="Save, update, or delete facts only when the user asks.",
    ),
    create_search_memory_tool(
        namespace="memories",
        instructions=(
            "Retrieve saved facts when the user asks what you remember. "
            "This sample has no vector index; results are not similarity-ranked."
        ),
    ),
]


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    state_root = Path.home() if AgentConfig.from_env().is_hosted else Path.cwd()
    async with AsyncExitStack() as stack:
        if get_api_key():
            model = build_chat_model()
            if model.http_client is not None:
                stack.enter_context(model.root_client)
            if model.http_async_client is not None:
                await stack.enter_async_context(model.root_async_client)
        else:
            credential = stack.enter_context(DefaultAzureCredential())
            model = build_chat_model(credential)
            stack.enter_context(model.root_client)
            await stack.enter_async_context(model.root_async_client)
        conversation_chain_store = await stack.enter_async_context(
            SqliteConversationChainStore(state_root / "conversation_chains.sqlite")
        )
        checkpointer = await stack.enter_async_context(
            AsyncSqliteSaver.from_conn_string(str(state_root / "checkpoints.sqlite"))
        )
        memory_store = await stack.enter_async_context(
            AsyncSqliteStore.from_conn_string(str(state_root / "memories.sqlite"))
        )
        response_store = await stack.enter_async_context(
            SqliteResponseStore(state_root / "responses.sqlite")
        )
        await memory_store.setup()
        graph = create_agent(
            model,
            tools=tools,
            system_prompt=(
                "Use manage_memory only when the user asks to remember, update, "
                "or forget a fact. Use search_memory when asked about saved facts."
            ),
            checkpointer=checkpointer,
            store=memory_store,
        )
        server = ResponsesHostServer(
            graph,
            store=response_store,
            conversation_chain_store=conversation_chain_store,
        )
        await server.run_async(port=int(os.environ.get("PORT", "8088")))


if __name__ == "__main__":
    asyncio.run(main())
