import { lstat, readFile } from "node:fs/promises";
import { join } from "node:path";
import type { Job } from "./request.js";

export interface Dependency {
  section: "dependencies" | "devDependencies";
  /** Version range before the upgrade, such as `6.0.0` or `^6.0.0`. */
  spec: string;
}

const maxManifestBytes = 1024 * 1024;

export async function readManifest(path: string): Promise<Record<string, any>> {
  const info = await lstat(path).catch(() => undefined);
  if (!info?.isFile() || info.size > maxManifestBytes) {
    throw new Error(`${path.split("/").slice(-1)[0]} must be a regular file smaller than 1 MiB.`);
  }
  const value = JSON.parse(await readFile(path, "utf8"));
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("package.json must contain an object.");
  return value;
}

/** Finds the dependency to upgrade. Only direct runtime and development dependencies are supported. */
export async function findDependency(packageDir: string, name: string): Promise<Dependency> {
  const manifest = await readManifest(join(packageDir, "package.json"));
  if (typeof manifest.scripts?.test !== "string" || !manifest.scripts.test.trim()) {
    throw new Error("package.json has no test script.");
  }
  for (const section of ["dependencies", "devDependencies"] as const) {
    const spec = manifest[section]?.[name];
    if (typeof spec === "string") return { section, spec };
  }
  throw new Error(`${name} is not a direct dependency or devDependency in package.json.`);
}

/** Arguments for the dependency bump. Command-line options override the repository's `.npmrc`. */
export function installArguments(job: Job, dependency: Dependency, registry: string): string[] {
  const exact = /^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?$/.test(dependency.spec);
  return [
    "install",
    `${job.package}@${job.version}`,
    dependency.section === "devDependencies" ? "--save-dev" : "--save-prod",
    ...(exact ? ["--save-exact"] : []),
    "--ignore-scripts",
    "--no-audit",
    "--no-fund",
    "--no-update-notifier",
    `--registry=${registry}`,
  ];
}

/** Returns the version that npm installed, or undefined if the package is missing. */
export async function installedVersion(packageDir: string, name: string): Promise<string | undefined> {
  try {
    const manifest = await readManifest(join(packageDir, "node_modules", ...name.split("/"), "package.json"));
    return typeof manifest.version === "string" ? manifest.version : undefined;
  } catch {
    return undefined;
  }
}
