"""What was read from the saved descriptions, kept between starts of the application.

Reading every distinct description (is it complete, where is the work, who may apply) takes about
10 seconds, and the answer depends only on the text and the rules. Each reader keeps its answers
by a digest of the exact text, so a new or changed description is always read. Only the readers'
answers are saved here, in one local file outside the database, never the descriptions. A change of any
source file or of the Python version starts from nothing, so changed rules never meet old answers.
A missing, damaged or unwritable file only means that the texts are read again.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import tempfile
from threading import Lock

FORMAT = 1
_readers: dict[str, "TextResults"] = {}
_lock = Lock()
_restored: set[str] = set()


def digest(text) -> str:
    return hashlib.blake2b(str(text).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


class TextResults:
    """One reader's answers by key, for this process and, once saved, the next ones."""

    def __init__(self, name, encode, decode, limit=100_000):
        self.encode, self.decode, self.limit = encode, decode, limit
        self.answers, self.changed = {}, False
        _readers[name] = self

    def get(self, key, read):
        answer = self.answers.get(key)
        if answer is None:
            if len(self.answers) >= self.limit:
                self.answers.clear()
            answer = self.answers[key] = read()
            self.changed = True
        return answer


def results_path() -> Path:
    from src.database import DATABASE_PATH, DEFAULT_DATABASE_PATH
    if DATABASE_PATH == DEFAULT_DATABASE_PATH:
        return Path.home() / ".local/state/job-intelligence/description-readings.json"
    return Path(DATABASE_PATH).with_suffix(".description-readings.json")


def rules_digest() -> str:
    source = hashlib.sha256(f"{FORMAT} {platform.python_version()}".encode())
    root = Path(__file__).resolve().parent
    for path in sorted(root.rglob("*")):        # the place tables are data files
        if path.is_file() and "__pycache__" not in path.parts and not path.name.startswith("test_"):
            source.update(f"\0{path.relative_to(root)}\0".encode() + path.read_bytes())
    return source.hexdigest()


def restore() -> None:
    """Take over the saved answers, once per process and file."""
    path = results_path()
    with _lock:
        if str(path) in _restored:
            return
        _restored.add(str(path))
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["rules"] != rules_digest():
                return
            taken = {name: {key: reader.decode(value) for key, value in saved["readers"].get(name, {}).items()}
                     for name, reader in _readers.items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        for name, answers in taken.items():
            _readers[name].answers = {**answers, **_readers[name].answers}


def save() -> None:
    """Write the answers when a text was read since the last time."""
    with _lock:
        changed = [reader for reader in _readers.values() if reader.changed]
        if not changed:
            return
        for reader in changed:
            reader.changed = False
        path, temporary = results_path(), None
        try:
            content = json.dumps({"rules": rules_digest(), "readers": {
                name: {key: reader.encode(value) for key, value in list(reader.answers.items())}
                for name, reader in _readers.items()}}, separators=(",", ":"))
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=path.name, delete=False) as file:
                temporary = file.name
                file.write(content)
            os.replace(temporary, path)
        except OSError:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
