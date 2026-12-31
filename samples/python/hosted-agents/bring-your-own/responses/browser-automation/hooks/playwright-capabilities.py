import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlencode, urljoin, urlsplit
import uuid

from terminal_ui import choose, clean_label, confirm, is_interactive, loading


API_VERSION = "2026-12-01-preview"
ARM_VERSION = "2026-11-10-preview"
OPTIONS = (
    ("browser profile", "browserProfile", "browser-profiles", "browserProfileId", "PLAYWRIGHT_BROWSER_PROFILE_ID"),
    ("proxy configuration", "browserProxy", "proxy-configs", "proxyConfigId", "PLAYWRIGHT_PROXY_CONFIG_ID"),
    ("secret store", None, "secret-stores", "secretStoreId", "PLAYWRIGHT_SECRET_STORE_ID"),
)
RECORDING_ENV = "PLAYWRIGHT_ENABLE_RECORDING"
RESOURCE_ENV = "PLAYWRIGHT_CAPABILITIES_RESOURCE_ID"


def command(*args):
    executable = shutil.which(args[0])
    if not executable:
        raise RuntimeError(f"{args[0]} is required for Playwright capability configuration.")
    invocation = [executable, *args[1:]]
    if args[0] == "az" and Path(executable).suffix.lower() == ".cmd":
        python = Path(executable).resolve().parents[1] / "python.exe"
        if not python.is_file():
            raise RuntimeError("The Windows Azure CLI launcher has no bundled Python executable.")
        # Avoid cmd.exe interpreting '&' in pagination URLs.
        invocation = [str(python), "-IBm", "azure.cli", *args[1:]]
    result = subprocess.run(invocation, capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed: {result.stderr.strip()}")
    return result.stdout


def environment():
    values = {}
    for line in command("azd", "env", "get-values").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value.removeprefix('"').removesuffix('"')
    return values


def authenticated_get(url, audience):
    return json.loads(command("az", "rest", "--method", "GET", "--url", url,
                              "--resource", audience, "--output", "json", "--only-show-errors"))


def validate_endpoint(endpoint):
    parsed = urlsplit(endpoint)
    if (parsed.scheme != "https" or not parsed.hostname
            or not parsed.hostname.endswith(".api.playwright.microsoft.com")
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.query or parsed.fragment):
        raise RuntimeError("Workspace returned an invalid Playwright data-plane endpoint.")
    return endpoint.rstrip("/")


def list_entities(endpoint, collection):
    url = f"{endpoint}/{collection}?{urlencode({'api-version': API_VERSION, 'top': 20, 'skip': 0})}"
    origin = urlsplit(endpoint)
    seen_urls = set()
    entities = {}
    skip = 0
    while url:
        parsed = urlsplit(url)
        if ((parsed.scheme, parsed.netloc, parsed.path) !=
                (origin.scheme, origin.netloc, f"{origin.path}/{collection}")):
            raise RuntimeError("Entity pagination returned a URL outside the selected workspace.")
        if url in seen_urls:
            raise RuntimeError("Entity pagination repeated a page.")
        seen_urls.add(url)
        page = authenticated_get(url, "https://management.core.windows.net")
        values = page.get("value")
        if not isinstance(values, list):
            raise RuntimeError(f"{collection} response has no entity list.")
        previous_count = len(entities)
        for entity in values:
            entity_id = entity.get("id")
            uuid.UUID(entity_id)
            entities[entity_id] = {"id": entity_id, "name": entity["name"]}
        if values and len(entities) == previous_count:
            raise RuntimeError("Entity pagination returned only previously listed IDs.")
        skip += len(values)
        next_link = page.get("nextLink")
        url = urljoin(url, next_link) if next_link else None
        # Some deployments return top/skip pages with count instead of nextLink.
        if not url and values and isinstance(page.get("count"), int) and page["count"] > skip:
            url = f"{endpoint}/{collection}?{urlencode({'api-version': API_VERSION, 'top': 20, 'skip': skip})}"
        elif not url and len(values) == 20 and "count" not in page:
            url = f"{endpoint}/{collection}?{urlencode({'api-version': API_VERSION, 'top': 20, 'skip': skip})}"
        if url and not values:
            raise RuntimeError("Entity pagination returned an empty page with more results.")
    return sorted(entities.values(), key=lambda entity: (entity["name"].casefold(), entity["id"]))


def select_authentication(existing):
    labels = ["Project Managed Identity (recommended)", "Agent Identity"]
    values = ["ProjectManagedIdentity", "AgenticIdentityToken"]
    if existing:
        labels.append("API Key")
        values.append("ApiKey")
    return values[choose("Select authentication type:", labels, required=False)]


def select_region(subscription_id):
    if not subscription_id:
        raise RuntimeError("AZURE_SUBSCRIPTION_ID is required to discover workspace regions. "
                           "Set it or set PLAYWRIGHT_REGION explicitly.")
    with loading("Loading available Playwright workspace regions..."):
        provider = json.loads(command(
            "az", "provider", "show", "--namespace", "Microsoft.LoadTestService",
            "--subscription", subscription_id, "--output", "json", "--only-show-errors"))
    resource_types = provider.get("resourceTypes") if isinstance(provider, dict) else None
    if not isinstance(resource_types, list):
        raise RuntimeError("Playwright provider response has no resource types.")
    regions = next((entry.get("locations") for entry in resource_types
                    if isinstance(entry, dict) and entry.get("resourceType") == "playwrightWorkspaces"), None)
    if (not isinstance(regions, list) or not regions
            or any(not isinstance(region, str) or not region.strip() for region in regions)):
        raise RuntimeError("No valid Playwright workspace regions were returned for this subscription. "
                           "Check provider access or set PLAYWRIGHT_REGION explicitly.")
    regions = list(dict.fromkeys(regions))
    selected = choose("Select region for the new workspace:", regions, required=False, searchable=True)
    return "".join(regions[selected].lower().split())


def enabled(properties, field):
    return properties.get(field) == "Enabled"


def configure(resource_id, env, interactive):
    stored_resource = env.get(RESOURCE_ENV)
    if stored_resource and stored_resource.casefold() != resource_id.casefold():
        raise RuntimeError(
            "Workspace changed. Review or reset PLAYWRIGHT_BROWSER_PROFILE_ID, "
            "PLAYWRIGHT_PROXY_CONFIG_ID, PLAYWRIGHT_SECRET_STORE_ID, and "
            f'{RECORDING_ENV} for the new workspace, then run '
            f'azd env set {RESOURCE_ENV} "" and rerun setup. '
            "Existing selections have not been changed.")
    if not resource_id:
        if any(env.get(option[4]) for option in OPTIONS) or env.get(RECORDING_ENV, "").lower() == "true":
            raise RuntimeError("Configure capabilities on an existing workspace before selecting them for the agent.")
        return {"enableRecording": "false"} if env.get(RECORDING_ENV, "").lower() == "false" else {}
    print(file=sys.stderr)
    print("Workspace capabilities:", file=sys.stderr)
    for description in (
            "Browser profiles: Reuse saved browser state, such as signed-in sessions.",
            "Proxies: Route browser traffic through a configured proxy.",
            "Secret stores: Supply stored secrets to browser automation.",
            "Recording: Capture sessions, including sensitive page/network data."):
        print(f"  {description}", file=sys.stderr)
    print(file=sys.stderr)
    with loading("  Loading workspace capabilities..."):
        workspace = authenticated_get(
            f"https://management.azure.com{resource_id}?api-version={ARM_VERSION}",
            "https://management.azure.com")
    properties = workspace["properties"]
    endpoint = validate_endpoint(properties["dataplaneUri"])
    for label, field in (("Browser profiles", "browserProfile"), ("Proxy", "browserProxy"),
                         ("Secret stores", None), ("Recording", "sessionArtifacts")):
        status = properties.get(field, "Not available") if field else "Enabled (no workspace toggle)"
        print(f"  {label}: {status}", file=sys.stderr)
    portal = f"https://portal.azure.com/#@/resource{resource_id}"
    print(f"  Configure workspace: {portal}", file=sys.stderr)
    metadata = {}
    for label, flag, collection, key, env_key in OPTIONS:
        selected = env.get(env_key, "")
        if flag and not enabled(properties, flag):
            if selected:
                raise RuntimeError(f"{env_key} is set, but the workspace capability is not enabled.")
            continue
        print(file=sys.stderr)
        try:
            with loading(f"  Loading {collection}..."):
                entities = list_entities(endpoint, collection)
        except (RuntimeError, ValueError) as error:
            print(f"  Failed to load {label} list: {error}", file=sys.stderr)
            if selected or not interactive:
                raise
            decision = choose(f"Unable to load {label}.", ["Retry", "Continue without this capability"])
            if decision == 0:
                with loading(f"  Retrying {collection}..."):
                    entities = list_entities(endpoint, collection)
            else:
                continue
        if selected:
            if selected not in {entity["id"] for entity in entities}:
                raise RuntimeError(f"{env_key} does not belong to the selected workspace's {collection}.")
            metadata[key] = selected
            entity = next(entity for entity in entities if entity["id"] == selected)
            print(f"  Using {clean_label(entity['name'])} ({selected}).", file=sys.stderr)
        elif entities and interactive:
            if confirm(f"Use a {label} for this agent?"):
                choice = choose(f"Select a {label} (required):",
                                [f"{entity['name']} ({entity['id']})" for entity in entities], searchable=True)
                metadata[key] = entities[choice]["id"]
        elif not entities:
            print(f"  No {collection} configured. Create one in the workspace before opting in.", file=sys.stderr)
    recording = env.get(RECORDING_ENV, "").lower()
    if recording not in ("", "true", "false"):
        raise RuntimeError(f"{RECORDING_ENV} must be true or false.")
    metadata["enableRecording"] = "false"
    if recording == "true" and not enabled(properties, "sessionArtifacts"):
        raise RuntimeError("Recording was requested, but sessionArtifacts is not enabled on the workspace.")
    if enabled(properties, "sessionArtifacts"):
        if recording == "true":
            metadata["enableRecording"] = "true"
        elif not recording and interactive:
            if confirm("Record this agent's browser sessions?"):
                metadata["enableRecording"] = "true"
    return metadata


def persist(resource_id, metadata):
    for _, _, _, key, env_key in OPTIONS:
        command("azd", "env", "set", env_key, metadata.get(key, ""))
    command("azd", "env", "set", RECORDING_ENV, metadata.get("enableRecording", ""))
    command("azd", "env", "set", RESOURCE_ENV, resource_id)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("configure", "persist", "auth", "region"))
    parser.add_argument("--existing", action="store_true")
    parser.add_argument("--subscription-id", default="")
    parser.add_argument("--resource-id", default="")
    parser.add_argument("--file", required=True)
    args = parser.parse_args()
    path = Path(args.file)
    if args.action != "persist":
        env = environment()
        for key in ("AZD_NO_PROMPT", "AZD_NON_INTERACTIVE", "CI"):
            if key in env:
                os.environ.setdefault(key, env[key])
    if args.action == "auth":
        path.write_text(select_authentication(args.existing), encoding="utf-8")
    elif args.action == "region":
        path.write_text(select_region(args.subscription_id), encoding="utf-8")
    elif args.action == "persist":
        persist(args.resource_id, json.loads(path.read_text(encoding="utf-8-sig")))
    else:
        metadata = configure(args.resource_id, env, is_interactive())
        path.write_text(json.dumps(metadata), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, KeyError, OSError) as error:
        print(f"Playwright capability configuration failed: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Playwright capability configuration cancelled.", file=sys.stderr)
        sys.exit(1)
