"""Check tracked text for machine-local paths, credential formats and configured terms."""
import os
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "machine-local path": re.compile(
        r"(?i)(?:\b[a-z]:[\\/]+|/(?:home|Users|private/var/folders|mnt/[a-z])/)[^\s`'\"<>]+"
    ),
    "credential format": re.compile(
        r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{36}|"
        r"github_pat_[A-Za-z0-9_]{30,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b"
    ),
}


def main():
    terms = [term.strip().casefold() for term in os.environ.get("LAYERLAB_PRIVATE_TERMS", "").splitlines()
             if term.strip()]
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).split(b"\0")
    failures = 0
    for entry in filter(None, paths):
        path = Path(os.fsdecode(entry))
        if any(term in path.as_posix().casefold() for term in terms):
            print("A tracked path contains a configured private term.")
            failures += 1
            continue
        try:
            data = (ROOT / path).read_bytes()
            encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            if encoding == "utf-8-sig" and b"\0" in data:
                continue
            content = data.decode(encoding)
        except (FileNotFoundError, UnicodeDecodeError):
            continue
        for number, line in enumerate(content.splitlines(), 1):
            for label, pattern in PATTERNS.items():
                if pattern.search(line):
                    print(f"{path.as_posix()}:{number}: {label}")
                    failures += 1
            if any(term in line.casefold() for term in terms):
                print(f"{path.as_posix()}:{number}: configured private term")
                failures += 1
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
