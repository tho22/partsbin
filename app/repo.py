"""Browse viewable files of a project's GitHub repository without uploading them.

The file tree comes from the GitHub REST API; file contents are proxied through Partsbin so they share the
app's origin (KiCanvas fetches them, SVGs get the sandbox CSP). Contents are addressed by commit SHA, so a
listing and the files opened from it always belong to the same commit.
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
# Optional: needed for private repositories and to lift the API limit of 60 requests/hour.
GITHUB_TOKEN = os.environ.get("PARTSBIN_GITHUB_TOKEN", "")
TIMEOUT = 20
LISTING_TTL = 300
MAX_FILE = 50 * 1024 * 1024

# github.com/owner/repo[.git][/tree/<branch>[/<subdir>]]; branch names with slashes are not supported.
REPO_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([^/]+)(?:/(.+?))?)?/?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

_listings: dict[str, tuple[float, dict]] = {}


class RepoError(Exception):
    pass


def parse(url: str) -> dict | None:
    m = REPO_RE.match(url.strip())
    if not m:
        return None
    owner, name, branch, subdir = m.groups()
    return {"owner": owner, "repo": name, "branch": branch, "subdir": (subdir or "").strip("/")}


def _get(url: str, accept: str = "application/vnd.github+json", limit: int = MAX_FILE) -> bytes:
    headers = {"Accept": accept, "User-Agent": "partsbin"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as res:
            data = res.read(limit + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RepoError("Not found on GitHub (private repositories need PARTSBIN_GITHUB_TOKEN)") from e
        if e.code in (403, 429):
            raise RepoError("GitHub rate limit reached, try again later or set PARTSBIN_GITHUB_TOKEN") from e
        raise RepoError(f"GitHub answered {e.code}") from e
    except (urllib.error.URLError, OSError) as e:
        raise RepoError(f"GitHub not reachable: {e}") from e
    if len(data) > limit:
        raise RepoError("File too large")
    return data


def list_files(url: str, extensions: set[str]) -> dict:
    """Files with one of the given extensions in the repository (or subdirectory) the URL points to."""
    info = parse(url)
    if not info:
        raise RepoError("Not a GitHub repository URL")
    cached = _listings.get(url)
    if cached and time.monotonic() - cached[0] < LISTING_TTL:
        return cached[1]
    base = f"{GITHUB_API}/repos/{info['owner']}/{info['repo']}"
    branch = info["branch"] or json.loads(_get(base))["default_branch"]
    # Pin the commit: file URLs then stay valid and immutable even if the branch moves on.
    sha = _get(f"{base}/commits/{urllib.parse.quote(branch, safe='')}", accept="application/vnd.github.sha").decode().strip()
    if not SHA_RE.match(sha):
        raise RepoError("Unexpected answer from GitHub")
    tree = json.loads(_get(f"{base}/git/trees/{sha}?recursive=1"))
    prefix = info["subdir"] + "/" if info["subdir"] else ""
    files = [
        {"path": e["path"], "size": e.get("size", 0)}
        for e in tree.get("tree", [])
        if e.get("type") == "blob" and e["path"].startswith(prefix)
        and os.path.splitext(e["path"])[1].lower() in extensions
    ]
    result = {**info, "branch": branch, "sha": sha, "truncated": bool(tree.get("truncated")),
              "files": sorted(files, key=lambda f: f["path"].lower())}
    _listings[url] = (time.monotonic(), result)
    return result


def fetch_file(url: str, sha: str, path: str) -> bytes:
    info = parse(url)
    if not info:
        raise RepoError("Not a GitHub repository URL")
    if not SHA_RE.match(sha) or not path or any(p in ("", ".", "..") for p in path.split("/")):
        raise RepoError("Invalid file reference")
    quoted = urllib.parse.quote(path)
    if GITHUB_TOKEN:  # the contents API also serves private repositories
        return _get(f"{GITHUB_API}/repos/{info['owner']}/{info['repo']}/contents/{quoted}?ref={sha}",
                    accept="application/vnd.github.raw")
    return _get(f"{GITHUB_RAW}/{info['owner']}/{info['repo']}/{sha}/{quoted}", accept="*/*")
