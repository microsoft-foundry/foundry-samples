import { parseRepository, type Settings } from "./config.js";

export interface Job {
  /** Lower-case `owner/name`. */
  repository: string;
  /** Branch, tag, full commit SHA, or `HEAD` for the default branch. */
  ref: string;
  /** Repository-relative directory that contains `package.json`, or `.` for the root. */
  directory: string;
  /** npm package to upgrade. */
  package: string;
  /** Exact target version. */
  version: string;
}

export class RequestError extends Error {}

const refPattern = /^(?:HEAD|[A-Za-z0-9][A-Za-z0-9._\/-]{0,199})$/;
const directoryPattern = /^(?:\.|(?:[A-Za-z0-9_][A-Za-z0-9_.-]*)(?:\/[A-Za-z0-9_][A-Za-z0-9_.-]*)*)$/;
const packagePattern = /^(?:@[a-z0-9][a-z0-9._~-]*\/)?[a-z0-9][a-z0-9._~-]*$/;
const versionPattern = /^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$/;
const textPattern = /^(\S+)@(\S+)(?:\s+(?:in\s+)?(\S+))?$/;

export function isValidRef(ref: string): boolean {
  return refPattern.test(ref) && !/\.\.|\/\/|@\{|\/$|\.lock$|\/\./.test(ref);
}

export function isValidDirectory(directory: string): boolean {
  return directory.length <= 200 && directoryPattern.test(directory) && !directory.split("/").includes("node_modules");
}

export function isValidPackage(name: string): boolean {
  return name.length <= 214 && packagePattern.test(name);
}

export function isExactVersion(version: string): boolean {
  return version.length <= 64 && versionPattern.test(version);
}

/** Parses `name@version` or `name@version in directory`, as sent by text clients. */
function parseText(text: string): Record<string, unknown> | undefined {
  const match = textPattern.exec(text.trim());
  if (!match) return undefined;
  // Scoped names start with `@`, so split at the last `@` instead of the first.
  const spec = `${match[1]}@${match[2]}`;
  const at = spec.lastIndexOf("@");
  return { package: spec.slice(0, at), version: spec.slice(at + 1), ...(match[3] ? { directory: match[3] } : {}) };
}

const usage =
  'Provide {"package":"name","version":"1.2.3"} and optionally "repository", "ref", and "directory", or text such as "name@1.2.3 in path/to/package".';

/** Converts an invocation body into a validated job, or throws a client-facing RequestError. */
export function parseJob(body: unknown, settings: Settings): Job {
  let fields: unknown = body;
  if (typeof body === "string") fields = parseText(body);
  if (!fields || typeof fields !== "object" || Array.isArray(fields)) throw new RequestError(usage);
  // Text clients such as `azd ai agent invoke` may wrap the request in `input` or `message`.
  const { input, message } = fields as Record<string, unknown>;
  const text = input ?? message;
  if (!("package" in fields) && typeof text === "string") {
    fields = parseText(text);
    if (!fields) throw new RequestError(usage);
  }
  const { repository, ref = "HEAD", directory = ".", package: name, version } = fields as Record<string, unknown>;

  let repositoryName: string | undefined;
  if (repository === undefined) {
    if (settings.repositories.length !== 1) {
      throw new RequestError("Provide repository; more than one repository is allowed.");
    }
    repositoryName = settings.repositories[0];
  } else if (typeof repository === "string") {
    repositoryName = parseRepository(repository);
  }
  if (!repositoryName || !settings.repositories.includes(repositoryName)) {
    throw new RequestError("The repository is not in ALLOWED_GITHUB_REPOSITORIES.");
  }
  if (typeof ref !== "string" || !isValidRef(ref)) {
    throw new RequestError("ref must be a branch, tag, commit SHA, or HEAD.");
  }
  if (typeof directory !== "string" || !isValidDirectory(directory)) {
    throw new RequestError("directory must be . or a relative path without hidden or node_modules segments.");
  }
  if (typeof name !== "string" || !isValidPackage(name)) {
    throw new RequestError("package must be a valid npm package name.");
  }
  if (typeof version !== "string" || !isExactVersion(version)) {
    throw new RequestError("version must be an exact semantic version such as 11.5.4.");
  }
  return { repository: repositoryName, ref, directory, package: name, version };
}
