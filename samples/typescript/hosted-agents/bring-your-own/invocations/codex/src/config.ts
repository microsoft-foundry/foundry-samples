import { fileURLToPath } from "node:url";

export interface Settings {
  projectEndpoint: string;
  model: string;
  /** Lower-case `owner/name` values that callers may request. */
  repositories: string[];
  port: number;
  /** Git remote base. Tests replace it with a local `file://` URL. */
  gitBaseUrl: string;
  /** npm registry used for the dependency bump. The repository's `.npmrc` registry is ignored. */
  registry: string;
  /** Command and leading arguments that start the Codex CLI. */
  codex: string[];
}

const repositoryPattern = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9_.-]{1,100}$/;

export function parseRepository(value: string): string | undefined {
  const repository = value.trim();
  if (!repositoryPattern.test(repository)) return undefined;
  const name = repository.split("/")[1];
  if (name === "." || name === ".." || name.endsWith(".git")) return undefined;
  return repository.toLowerCase();
}

/** Runs the pinned `@openai/codex` launcher with the current Node.js binary. */
export function defaultCodexCommand(): string[] {
  return [process.execPath, fileURLToPath(import.meta.resolve("@openai/codex/bin/codex.js"))];
}

export function loadSettings(env: NodeJS.ProcessEnv): Settings {
  const endpoint = env.FOUNDRY_PROJECT_ENDPOINT ?? env.AZURE_AI_PROJECT_ENDPOINT;
  const model = env.AZURE_AI_MODEL_DEPLOYMENT_NAME;
  const port = Number(env.PORT ?? "8088");

  if (!endpoint) {
    throw new Error("FOUNDRY_PROJECT_ENDPOINT or AZURE_AI_PROJECT_ENDPOINT is required.");
  }
  const url = new URL(endpoint);
  if (
    url.protocol !== "https:" ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    !/^\/api\/projects\/[^/]+\/?$/.test(url.pathname)
  ) {
    throw new Error("The project endpoint must be an HTTPS Foundry project endpoint.");
  }
  if (!model || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(model)) {
    throw new Error("AZURE_AI_MODEL_DEPLOYMENT_NAME must be a model deployment name.");
  }
  const entries = (env.ALLOWED_GITHUB_REPOSITORIES ?? "").split(",").filter((entry) => entry.trim());
  const repositories = entries.map(parseRepository);
  if (repositories.length === 0 || repositories.some((repository) => !repository)) {
    throw new Error("ALLOWED_GITHUB_REPOSITORIES must list one or more owner/repository names.");
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("PORT must be an integer between 1 and 65535.");
  }

  return {
    projectEndpoint: url.toString().replace(/\/$/, ""),
    model,
    repositories: [...new Set(repositories as string[])],
    port,
    gitBaseUrl: "https://github.com",
    registry: "https://registry.npmjs.org/",
    codex: defaultCodexCommand(),
  };
}
