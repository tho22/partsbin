"""Browse viewable files of a project's Git repository (GitHub, GitLab, Codeberg) without uploading them.

The file tree comes from the host's REST API; file contents are proxied through Partsbin so they share the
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

TIMEOUT = 20
LISTING_TTL = 300
MAX_FILE = 50 * 1024 * 1024
MAX_PAGES = 50  # tree pages fetched per listing; larger repositories are listed incompletely
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_q = urllib.parse.quote

_listings: dict[str, tuple[float, dict]] = {}


class RepoError(Exception):
    pass


class Provider:
    """One Git host. Subclasses map its URLs and REST API onto parse/branch/commit/tree/raw."""

    name = ""
    token_env = ""
    url_re: re.Pattern

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "")

    def auth_headers(self) -> dict:
        return {}

    def parse(self, url: str) -> dict | None:
        m = self.url_re.match(url)
        if not m:
            return None
        path, branch, subdir = m.groups()
        owner, _, name = path.rpartition("/")
        return {"host": self.name, "owner": owner, "repo": name, "path": path, "branch": branch,
                "subdir": (subdir or "").strip("/")}

    def default_branch(self, info: dict) -> str:
        return self.get_json(self.api(info))["default_branch"]

    def get_json(self, url: str):
        return json.loads(_request(url, self)[0])


class GitHub(Provider):
    name = "GitHub"
    token_env = "PARTSBIN_GITHUB_TOKEN"
    # github.com/owner/repo[.git][/tree/<branch>[/<subdir>]]
    url_re = re.compile(
        r"^https?://(?:www\.)?github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?:/tree/([^/]+)(?:/(.+?))?)?/?$")

    def auth_headers(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"} if self.token \
            else {"Accept": "application/vnd.github+json"}

    def api(self, info):
        return f"https://api.github.com/repos/{info['path']}"

    def commit(self, info, branch):
        sha = _request(f"{self.api(info)}/commits/{_q(branch, safe='')}", self,
                       accept="application/vnd.github.sha")[0].decode().strip()
        return sha

    def tree(self, info, sha):
        tree = self.get_json(f"{self.api(info)}/git/trees/{sha}?recursive=1")
        files = [{"path": e["path"], "size": e.get("size")} for e in tree.get("tree", []) if e.get("type") == "blob"]
        return files, bool(tree.get("truncated"))

    def raw(self, info, sha, path):
        if self.token:  # the contents API also serves private repositories
            return _request(f"{self.api(info)}/contents/{_q(path)}?ref={sha}", self,
                            accept="application/vnd.github.raw")[0]
        return _request(f"https://raw.githubusercontent.com/{info['path']}/{sha}/{_q(path)}", self, accept="*/*")[0]


class GitLab(Provider):
    name = "GitLab"
    token_env = "PARTSBIN_GITLAB_TOKEN"
    # gitlab.com/group[/subgroup...]/repo[.git][/-/tree/<branch>[/<subdir>]]; segments never start with "-".
    url_re = re.compile(
        r"^https?://(?:www\.)?gitlab\.com/((?:[\w.][\w.-]*/)+[\w.][\w.-]*?)(?:\.git)?(?:/-/tree/([^/]+)(?:/(.+?))?)?/?$")

    def auth_headers(self):
        return {"PRIVATE-TOKEN": self.token} if self.token else {}

    def api(self, info):
        return f"https://gitlab.com/api/v4/projects/{_q(info['path'], safe='')}"

    def commit(self, info, branch):
        return self.get_json(f"{self.api(info)}/repository/commits/{_q(branch, safe='')}")["id"]

    def tree(self, info, sha):
        # The tree is paginated (100 entries max) and carries no file sizes.
        files, page = [], "1"
        for _ in range(MAX_PAGES):
            data, headers = _request(
                f"{self.api(info)}/repository/tree?recursive=true&per_page=100&ref={sha}&page={page}", self)
            files += [{"path": e["path"], "size": None} for e in json.loads(data) if e.get("type") == "blob"]
            page = headers.get("x-next-page") or ""
            if not page:
                return files, False
        return files, True

    def raw(self, info, sha, path):
        return _request(f"{self.api(info)}/repository/files/{_q(path, safe='')}/raw?ref={sha}", self, accept="*/*")[0]


class Codeberg(Provider):
    name = "Codeberg"
    token_env = "PARTSBIN_CODEBERG_TOKEN"
    # codeberg.org/owner/repo[.git][/src/branch/<branch>[/<subdir>]]
    url_re = re.compile(
        r"^https?://(?:www\.)?codeberg\.org/([\w.-]+/[\w.-]+?)(?:\.git)?(?:/src/branch/([^/]+)(?:/(.+?))?)?/?$")

    def auth_headers(self):
        return {"Authorization": f"token {self.token}"} if self.token else {}

    def api(self, info):
        return f"https://codeberg.org/api/v1/repos/{info['path']}"

    def commit(self, info, branch):
        return self.get_json(f"{self.api(info)}/branches/{_q(branch, safe='')}")["commit"]["id"]

    def tree(self, info, sha):
        files, seen = [], 0
        for page in range(1, MAX_PAGES + 1):
            tree = self.get_json(f"{self.api(info)}/git/trees/{sha}?recursive=true&per_page=1000&page={page}")
            entries = tree.get("tree") or []
            seen += len(entries)
            files += [{"path": e["path"], "size": e.get("size")} for e in entries if e.get("type") == "blob"]
            if not entries or seen >= (tree.get("total_count") or 0):
                return files, bool(tree.get("truncated"))
        return files, True

    def raw(self, info, sha, path):
        return _request(f"{self.api(info)}/raw/{_q(path)}?ref={sha}", self, accept="*/*")[0]


PROVIDERS = [GitHub(), GitLab(), Codeberg()]


def _provider(url: str) -> tuple[Provider, dict]:
    for p in PROVIDERS:
        info = p.parse(url.strip())
        if info:
            return p, info
    raise RepoError("Not a GitHub, GitLab or Codeberg repository URL")


def parse(url: str) -> dict | None:
    try:
        return _provider(url)[1]
    except RepoError:
        return None


def _request(url: str, provider: Provider, accept: str = "", limit: int = MAX_FILE) -> tuple[bytes, dict]:
    headers = {"User-Agent": "partsbin", **provider.auth_headers()}
    if accept:
        headers["Accept"] = accept
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as res:
            data = res.read(limit + 1)
            res_headers = {k.lower(): v for k, v in res.headers.items()}
    except urllib.error.HTTPError as e:
        name, env = provider.name, provider.token_env
        if e.code in (401, 404):
            raise RepoError(f"Not found on {name} (private repositories need {env})") from e
        if e.code in (403, 429):
            raise RepoError(f"{name} rate limit reached, try again later or set {env}") from e
        raise RepoError(f"{name} answered {e.code}") from e
    except (urllib.error.URLError, OSError) as e:
        raise RepoError(f"{provider.name} not reachable: {e}") from e
    if len(data) > limit:
        raise RepoError("File too large")
    return data, res_headers


def list_files(url: str, extensions: set[str]) -> dict:
    """Files with one of the given extensions in the repository (or subdirectory) the URL points to."""
    provider, info = _provider(url)
    cached = _listings.get(url)
    if cached and time.monotonic() - cached[0] < LISTING_TTL:
        return cached[1]
    branch = info["branch"] or provider.default_branch(info)
    # Pin the commit: file URLs then stay valid and immutable even if the branch moves on.
    sha = provider.commit(info, branch)
    if not SHA_RE.match(sha or ""):
        raise RepoError(f"Unexpected answer from {provider.name}")
    files, truncated = provider.tree(info, sha)
    prefix = info["subdir"] + "/" if info["subdir"] else ""
    files = [f for f in files
             if f["path"].startswith(prefix) and os.path.splitext(f["path"])[1].lower() in extensions]
    result = {**info, "branch": branch, "sha": sha, "truncated": truncated,
              "files": sorted(files, key=lambda f: f["path"].lower())}
    _listings[url] = (time.monotonic(), result)
    return result


def fetch_file(url: str, sha: str, path: str) -> bytes:
    provider, info = _provider(url)
    if not SHA_RE.match(sha) or not path or any(p in ("", ".", "..") for p in path.split("/")):
        raise RepoError("Invalid file reference")
    return provider.raw(info, sha, path)
