import type { AccessToken, GetTokenOptions } from "@azure/identity";
import { DefaultAzureCredential } from "@azure/identity";
import type { Api, Model } from "@earendil-works/pi-ai";
import { streamSimple } from "@earendil-works/pi-ai/api/openai-responses";
import type { ModelRuntime } from "@earendil-works/pi-coding-agent";

export interface TokenProvider {
  getToken(scope: string, options?: GetTokenOptions): Promise<AccessToken | null>;
}

export const providerId = "foundry";
const tokenScope = "https://ai.azure.com/.default";
// The OpenAI client always sends a key. The Foundry fetch below replaces it with an Entra token.
const placeholderKey = "managed-identity";

/**
 * Returns a fetch that only reaches the project's Responses endpoint and authenticates with a
 * Microsoft Entra token instead of an API key.
 */
export function createFoundryFetch(
  projectEndpoint: string,
  tokenProvider: TokenProvider,
  fetcher: typeof fetch = fetch,
): typeof fetch {
  const responsesUrl = `${projectEndpoint}/openai/v1/responses`;
  return async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    if (request.url !== responsesUrl || request.method !== "POST") {
      throw new Error("Pi attempted a request outside the configured Foundry Responses endpoint.");
    }
    const body = await request.json() as { input?: unknown };
    if (Array.isArray(body.input)) {
      // Foundry requires an explicit item type on role-based input messages.
      body.input = body.input.map((item: unknown) =>
        item && typeof item === "object" && "role" in item && !("type" in item) ? { ...item, type: "message" } : item,
      );
    }
    const token = await tokenProvider.getToken(tokenScope, { abortSignal: request.signal });
    if (!token) throw new Error("Could not acquire a Foundry model-inference token.");
    const headers = new Headers(request.headers);
    headers.delete("api-key");
    headers.set("authorization", `Bearer ${token.token}`);
    return fetcher(responsesUrl, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
      redirect: "error",
      signal: request.signal,
    });
  };
}

/** Registers the Foundry deployment as a Pi provider and returns the Pi model for it. */
export function registerFoundryModel(
  modelRuntime: ModelRuntime,
  projectEndpoint: string,
  deployment: string,
  tokenProvider: TokenProvider = new DefaultAzureCredential(),
  fetcher: typeof fetch = fetch,
): Model<Api> {
  const foundryFetch = createFoundryFetch(projectEndpoint, tokenProvider, fetcher);
  modelRuntime.registerProvider(providerId, {
    name: "Microsoft Foundry",
    baseUrl: `${projectEndpoint}/openai/v1`,
    apiKey: placeholderKey,
    api: "openai-responses",
    streamSimple: (model, context, options) =>
      streamSimple(model as Model<"openai-responses">, context, {
        ...options,
        apiKey: placeholderKey,
        fetch: foundryFetch,
        cacheRetention: "none",
      }),
    models: [
      {
        id: deployment,
        name: deployment,
        reasoning: false,
        input: ["text"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        contextWindow: 128_000,
        maxTokens: 16_384,
      },
    ],
  });
  const model = modelRuntime.getModel(providerId, deployment);
  if (!model) throw new Error("Could not register the Foundry model with Pi.");
  return model;
}
