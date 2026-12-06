# Copyright (c) Microsoft. All rights reserved.

"""Print a Microsoft Entra access token for Azure OpenAI.

Codex runs this command (see config.toml) to authenticate. In a hosted
container DefaultAzureCredential uses the agent's managed identity; locally it
uses your Azure CLI login.
"""

from azure.identity import DefaultAzureCredential

SCOPE = "https://cognitiveservices.azure.com/.default"

if __name__ == "__main__":
    print(DefaultAzureCredential().get_token(SCOPE).token)
