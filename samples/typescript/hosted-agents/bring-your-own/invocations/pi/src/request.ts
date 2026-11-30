import { parseRepository, type Settings } from "./config.js";

export interface Job {
  /** Lower-case `owner/name`. */
  repository: string;
  /** Branch, tag, full commit SHA, or `HEAD` for the default branch. */
  ref: string;
  /** Repository-relative path of the JavaScript module to test. */
  target: string;
}

export class RequestError extends Error {}

const refPattern = /^(?:HEAD|[A-Za-z0-9][A-Za-z0-9._\/-]{0,199})$/;
const targetPattern = /^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*\/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:js|mjs|cjs)$/;

export function isValidRef(ref: string): boolean {
  return refPattern.test(ref) && !/\.\.|\/\/|@\{|\/$|\.lock$|\/\./.test(ref);
}

export function isValidTarget(target: string): boolean {
  if (target.length > 300 || !targetPattern.test(target)) return false;
  const segments = target.split("/");
  return !segments.includes("node_modules") && !/\.(?:test|spec)\.[cm]?js$/.test(target);
}

/** Converts an invocation body into a validated job, or throws a client-facing RequestError. */
export function parseJob(body: unknown, settings: Settings): Job {
  let fields: object = typeof body === "string" ? { target: body.trim() } : (body as object);
  if (!fields || typeof fields !== "object" || Array.isArray(fields)) {
    throw new RequestError('Provide {"target":"path/to/module.mjs"} and optionally "repository" and "ref".');
  }
  // Text clients such as `azd ai agent invoke` may wrap the target path in `input` or `message`.
  const { input, message } = fields as Record<string, unknown>;
  const text = input ?? message;
  if (!("target" in fields) && typeof text === "string") {
    fields = { target: text.trim() };
  }
  const { repository, ref = "HEAD", target } = fields as Record<string, unknown>;

  let name: string | undefined;
  if (repository === undefined) {
    if (settings.repositories.length !== 1) {
      throw new RequestError("Provide repository; more than one repository is allowed.");
    }
    name = settings.repositories[0];
  } else if (typeof repository === "string") {
    name = parseRepository(repository);
  }
  if (!name || !settings.repositories.includes(name)) {
    throw new RequestError("The repository is not in ALLOWED_GITHUB_REPOSITORIES.");
  }
  if (typeof ref !== "string" || !isValidRef(ref)) {
    throw new RequestError("ref must be a branch, tag, commit SHA, or HEAD.");
  }
  if (typeof target !== "string" || !isValidTarget(target)) {
    throw new RequestError(
      "target must be a relative .js, .mjs, or .cjs source path without hidden or node_modules segments.",
    );
  }
  return { repository: name, ref, target };
}

/** The only file Pi may create: a sibling of the target, such as `src/price.pi.test.mjs`. */
export function testFileFor(target: string): string {
  return target.replace(/\.[cm]?js$/, ".pi.test.mjs");
}
