export type TomlValue = string | number | boolean | string[] | TomlTable;
export interface TomlTable {
  [key: string]: TomlValue;
}

// JSON string escapes are a subset of TOML basic-string escapes.
const quote = (value: string) => JSON.stringify(value);

function scalar(value: Exclude<TomlValue, TomlTable>): string {
  if (Array.isArray(value)) return `[${value.map(quote).join(", ")}]`;
  if (typeof value === "string") return quote(value);
  if (typeof value === "number" && !Number.isFinite(value)) throw new Error("TOML numbers must be finite.");
  return String(value);
}

/** Serializes a table of strings, numbers, booleans, string arrays, and nested tables to TOML. */
export function toToml(table: TomlTable, path: string[] = []): string {
  const lines: string[] = [];
  const tables: [string, TomlTable][] = [];
  for (const [key, value] of Object.entries(table)) {
    if (typeof value === "object" && !Array.isArray(value)) tables.push([key, value]);
    else lines.push(`${quote(key)} = ${scalar(value)}`);
  }
  let text = "";
  if (path.length > 0 && (lines.length > 0 || tables.length === 0)) text += `[${path.map(quote).join(".")}]\n`;
  if (lines.length > 0) text += `${lines.join("\n")}\n`;
  for (const [key, value] of tables) text += `${text ? "\n" : ""}${toToml(value, [...path, key])}`;
  return text;
}
