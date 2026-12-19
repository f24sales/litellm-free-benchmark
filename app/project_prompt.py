"""Private project instructions shared by the runner and the prompt editor."""
import hashlib
import os
from pathlib import Path
from string import Template
from tempfile import NamedTemporaryFile

from fastapi import HTTPException


def render(text, stage):
    if not text.strip() or len(text) > 16000:
        raise HTTPException(400, "Enter a prompt between 1 and 16000 characters.")
    try:
        return Template(text).substitute(PATH="/instructions", STAGE=stage, DATA="/data",
                                         WORKSPACE="/workspace", EXPORT="/workspace/exports")
    except (ValueError, KeyError) as error:
        raise HTTPException(400, "Unknown placeholder. Use $PATH, $STAGE, $DATA, $WORKSPACE or $EXPORT. Use $$ for a literal dollar sign.") from error


def revision(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read(folder):
    path = folder / "prompt.txt"
    if not path.is_file() or path.is_symlink():
        raise HTTPException(404, "Project prompt unavailable.")
    return path.read_text()


def save(folder, text, expected):
    render(text, "stage0.txt")
    if revision(read(folder)) != expected:
        raise HTTPException(409, "The project prompt changed. Reopen it before saving.")
    with NamedTemporaryFile(mode="w", dir=folder, delete=False) as out:
        try:
            out.write(text)
            out.flush()
            os.fchmod(out.fileno(), (folder / "prompt.txt").stat().st_mode & 0o777)
            os.replace(out.name, folder / "prompt.txt")
        finally:
            Path(out.name).unlink(missing_ok=True)
