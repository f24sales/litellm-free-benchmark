"""Private project instructions shared by the runner and the prompt editor."""
import hashlib
import json
import re
import os
from pathlib import Path
from string import Template
from tempfile import NamedTemporaryFile

from fastapi import HTTPException


DEFAULT_ENV = {"PATH": "/instructions", "DATA": "/data", "WORKSPACE": "/workspace", "EXPORT": "$WORKSPACE/exports"}


def read_env(folder):
    path = folder / "env.json"
    if path.is_symlink():
        raise HTTPException(400, "Invalid project variable file.")
    if not path.exists():
        return dict(DEFAULT_ENV)
    try:
        values = json.loads(path.read_text())
        if not isinstance(values, dict):
            raise ValueError("Expected a JSON object")
        return values
    except ValueError as error:
        raise HTTPException(400, "Invalid JSON in env.json.") from error


def env_text(values):
    return json.dumps(values, indent=2, ensure_ascii=False) + "\n"


def render(text, stage, values=None):
    if not text.strip() or len(text) > 16000:
        raise HTTPException(400, "Enter a prompt between 1 and 16000 characters.")
    values = DEFAULT_ENV if values is None else values
    if not isinstance(values, dict) or len(values) > 100 or len(env_text(values)) > 16000:
        raise HTTPException(400, "Use a JSON object with up to 100 variables and 16000 characters.")
    for key, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key == "STAGE" or not isinstance(value, str):
            raise HTTPException(400, "Use named string variables. STAGE is supplied by the runner.")
    resolved = {"STAGE": stage}
    visiting = set()

    def expand(source):
        template = Template(source)
        if not template.is_valid():
            raise HTTPException(400, "Invalid placeholder. Use $$ for a literal dollar sign.")
        length = len(source)
        for match in template.pattern.finditer(source):
            name = match["named"] or match["braced"]
            if name:
                length += len(resolve(name)) - len(match[0])
            if length > 64000:
                raise HTTPException(400, "Expanded prompt or variable is too long.")
        return template.substitute(resolved)

    def resolve(name):
        if name in resolved:
            return resolved[name]
        if name not in values:
            raise HTTPException(400, f"Unknown project variable: {name}")
        if name in visiting:
            raise HTTPException(400, f"Circular project variable: {name}")
        visiting.add(name)
        resolved[name] = expand(values[name])
        visiting.remove(name)
        return resolved[name]

    for key in values:
        resolve(key)
    return expand(text)


def revision(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read(folder):
    path = folder / "prompt.txt"
    if not path.is_file() or path.is_symlink():
        raise HTTPException(404, "Project prompt unavailable.")
    return path.read_text()


def save(folder, text, expected):
    render(text, "stage0.txt", read_env(folder))
    if revision(read(folder)) != expected:
        raise HTTPException(409, "The project prompt changed. Reopen it before saving.")
    write(folder / "prompt.txt", text)


def save_env(folder, values, expected):
    render(read(folder), "stage0.txt", values)
    if revision(env_text(read_env(folder))) != expected:
        raise HTTPException(409, "Variables changed. Reopen settings before saving.")
    write(folder / "env.json", env_text(values))


def write(path, text):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        try:
            out.write(text)
            out.flush()
            os.fchmod(out.fileno(), path.stat().st_mode & 0o777 if path.exists() else 0o644)
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)
