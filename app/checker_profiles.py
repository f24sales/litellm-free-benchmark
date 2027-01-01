"""Resolve a project's runner access on the host. Never serialize a connection."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException as HTTPClientError
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fastapi import HTTPException

from . import plot_setup, runner
from .candidate_runner import candidate_env


class VisionError(ValueError):
    """Image input is unavailable or cannot be verified."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


@dataclass(frozen=True)
class Connection:
    base: str
    key: str = field(repr=False)
    responses: bool = False

    def send(self, path, timeout, body=None):
        headers = {"Authorization": "Bearer " + self.key, "User-Agent": "Benchmark-Judge/1.0"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = Request(self.base.removesuffix("/v1") + path, data, headers)
        with build_opener(NoRedirect).open(request, timeout=timeout) as response:
            return json.loads(response.read(65536 if data else 16 * 1024 * 1024))

    def vision(self, timeout):
        groups = {}
        for row in self.send("/model/info", timeout)["data"]:
            info = row.get("model_info") or {}
            supported = info.get("supports_vision") is True or "image" in (info.get("input_modalities") or [])
            groups.setdefault(row["model_name"], []).append(supported)
        return {name for name, flags in groups.items() if all(flags)}


def connection(profile, env, access, option):
    catalog = Path(profile["models"])
    if option.get("pi_provider"):
        directory = Path(profile["pi_profiles"][access])
        catalog, env = directory / "models.json", directory / ".env"
    elif access in profile.get("key_files", {}):
        env = Path(profile["key_files"][access])
    # Installed Pi profiles may link to the operator's shared LiteLLM credentials.
    env = env.resolve(strict=True)
    if not env.is_file() or env.stat().st_uid != os.getuid() or env.stat().st_mode & 0o077:
        raise ValueError("Invalid profile permissions")
    values = {key: value.strip().strip("\"'") for line in env.read_text().splitlines()
              for key, sep, value in [line.partition("=")] if sep and key in
              ("OPENAI_V1_URL", "OPENAI_V1_KEY", "PI_PROVIDER_ALIAS")}
    providers = json.loads(catalog.read_bytes())["providers"]
    provider = providers[option.get("pi_provider") or values["PI_PROVIDER_ALIAS"]]
    base = (values.get("OPENAI_V1_URL") or provider["baseUrl"]).rstrip("/")
    # Podman DNS names may need a host-side HTTPS origin. Only the operator can map them.
    path = runner.DATA / "profile-origins.json"
    if path.is_file():
        base = json.loads(path.read_bytes()).get(base, base).rstrip("/")
    url = urlsplit(base)
    if (not url.hostname or url.username or url.password or url.query or url.fragment or
            not (url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")))
            or not values["OPENAI_V1_KEY"]):
        raise ValueError("Invalid runner endpoint")
    eligible = {model["id"] for model in provider["models"]
                if "input" not in model or "image" in model["input"]}
    return Connection(base, values["OPENAI_V1_KEY"], provider.get("api") == "openai-responses"), eligible


def entries(project):
    root, name = runner.ROOT, project["name"]
    installed = plot_setup.creation_templates(root, project) or plot_setup.profiles(root, project)
    if not installed:
        return
    profiles = plot_setup.choices(root, project, runner.PROJECTS / name)
    for row in profiles:
        key = row["name"]
        if key not in installed:
            continue
        profile = installed[key]
        env = profile.get("_template_env") or candidate_env(root, project, key)
        for platform, accesses in row["access"].items():
            for access, option in accesses.items():
                # OAuth sessions belong to interactive clients, never to the judge.
                if option.get("provider") or access == "mistral_oauth":
                    continue
                try:
                    client, eligible = connection(profile, env, access, option)
                except (KeyError, OSError, TypeError, ValueError):
                    continue
                yield dict(profile=key, platform=platform, access=access, label=option["label"],
                           models=[model for model in option["models"] if model in eligible],
                           thinking=option.get("thinking")), client


def matches(row, options):
    return (all(options[key] == row[key] for key in ("profile", "platform", "access"))
            and options["model"] in row["models"] and
            (not options["thinking"] or not row["thinking"] or options["thinking"] in row["thinking"]))


def choices(project):
    rows = list(entries(project))

    def fetch(client):
        try:
            return client.vision(6)
        except (OSError, HTTPClientError, KeyError, TypeError, ValueError):
            return set()

    with ThreadPoolExecutor(max_workers=5) as pool:
        clients = list(dict.fromkeys(client for _, client in rows))
        supported = dict(zip(clients, pool.map(fetch, clients)))
    result = []
    for row, client in rows:
        models = [m for m in row["models"] if m in supported[client]]
        if models:
            result.append(dict(row, models=models))
    return result


def select(project, options):
    for row, client in entries(runner.load_project(project)):
        if matches(row, options):
            if options["model"] in client.vision(options["timeout_seconds"]):
                return client
            break
    raise VisionError


def validate(policy, profiles):
    for candidate in ["", *policy.candidates]:
        local = policy.candidates.get(candidate)
        for stage in {"*", *policy.stages, *(local.stages if local else {})}:
            options = policy.resolve(candidate, stage)
            if options["enabled"] and not any(matches(row, options) for row in profiles):
                raise HTTPException(400, "Select a verified vision model and thinking level for each enabled judge.")
