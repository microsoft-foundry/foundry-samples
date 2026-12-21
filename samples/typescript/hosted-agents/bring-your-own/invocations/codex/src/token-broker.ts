import { randomBytes, timingSafeEqual } from "node:crypto";
import { once } from "node:events";
import { createServer } from "node:http";
import type { AddressInfo } from "node:net";

export type TokenSource = () => Promise<string>;

export interface TokenBroker {
  url: string;
  secret: string;
  close(): Promise<void>;
}

/**
 * Serves Microsoft Entra tokens to the Codex `auth.command` over loopback for one job.
 * Only a caller that knows the per-job secret gets a token. Sandboxed model commands run in a
 * separate network namespace and cannot reach this listener.
 */
export async function startTokenBroker(getToken: TokenSource): Promise<TokenBroker> {
  const secret = randomBytes(32).toString("base64url");
  const expected = Buffer.from(`Bearer ${secret}`);
  const server = createServer(async (request, response) => {
    const provided = Buffer.from(request.headers.authorization ?? "");
    if (
      request.method !== "GET" ||
      request.url !== "/token" ||
      provided.length !== expected.length ||
      !timingSafeEqual(provided, expected)
    ) {
      response.writeHead(404).end();
      return;
    }
    try {
      const token = await getToken();
      response.writeHead(200, { "content-type": "text/plain", "cache-control": "no-store" }).end(token);
    } catch (error) {
      console.error("Could not get a model token:", error instanceof Error ? error.message : error);
      response.writeHead(503).end();
    }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return {
    url: `http://127.0.0.1:${(server.address() as AddressInfo).port}/token`,
    secret,
    close: () => new Promise((resolve) => { server.closeAllConnections(); server.close(() => resolve()); }),
  };
}

/** Node.js script that Codex runs as its auth command. It prints the token to stdout. */
export const tokenCommandScript = [
  "fetch(process.env.CODEX_TOKEN_BROKER_URL, { headers: { authorization: `Bearer ${process.env.CODEX_TOKEN_BROKER_SECRET}` } })",
  ".then(async (r) => { if (!r.ok) throw new Error(`token broker returned ${r.status}`); process.stdout.write(await r.text()); })",
  ".catch((e) => { console.error(e.message); process.exit(1); });",
].join("");
