# Copyright (c) Microsoft. All rights reserved.

"""A hosted agent that uses a model behind your own gateway (bring your own model).

The model is referenced as ``<connection-name>/<model-name>``. The Foundry project
resolves the connection and forwards each request to your gateway, so the agent code
is the same as for a model deployed in Foundry.
"""

import logging
import os

from agent_framework import Agent, tool
from agent_framework.foundry import FoundryChatClient
from agent_framework_foundry_hosting import ResponsesHostServer
from azure.identity import DefaultAzureCredential
from dotenv import load_dotenv
from pydantic import Field
from typing_extensions import Annotated

# Load environment variables from .env file
load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("connected_model_agent")

ORDERS = {
    "ORD-1001": "shipped on 2 December with tracking code TRK-7731",
    "ORD-1002": "being packed and ships within one business day",
}


@tool(approval_mode="never_require")
def get_order_status(
    order_id: Annotated[str, Field(description="The order ID, such as ORD-1001.")],
) -> str:
    """Look up the shipping status of an order."""
    status = ORDERS.get(order_id.strip().upper())
    return f"Order {order_id} is {status}." if status else f"No order with ID {order_id} was found."


def main():
    model = os.environ["AZURE_AI_MODEL_DEPLOYMENT_NAME"]
    if "/" not in model:
        raise RuntimeError(
            "Set AZURE_AI_MODEL_DEPLOYMENT_NAME to <connection-name>/<model-name>, "
            "for example byom-gateway/gpt-4o."
        )
    logger.info("Using connected model %s", model)

    client = FoundryChatClient(
        project_endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"],
        model=model,
        credential=DefaultAzureCredential(),
    )

    agent = Agent(
        client=client,
        instructions=(
            "You are an order support assistant. Use the get_order_status tool to answer "
            "questions about orders, and include the tracking code when there is one. "
            "Keep your answers brief."
        ),
        tools=[get_order_status],
        # History will be managed by the hosting infrastructure, thus there
        # is no need to store history by the service. Learn more at:
        # https://developers.openai.com/api/reference/resources/responses/methods/create
        default_options={"store": False},
    )

    server = ResponsesHostServer(agent)
    server.run()


if __name__ == "__main__":
    main()
