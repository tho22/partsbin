"""Browse viewable files of a project's Git repository without uploading them.

Supported: github.com, gitlab.com and codeberg.org out of the box, plus self-hosted GitLab, Gitea and
Forgejo instances listed in PARTSBIN_GIT_HOSTS. Only these hosts are ever contacted, whatever links say.

The file tree comes from the host's REST API; file contents are proxied through Partsbin so they share the
app's origin (KiCanvas fetches them, SVGs get the sandbox CSP). Contents are addressed by commit SHA, so a
listing and the files opened from it always belong to the same commit.
"""

import functools
import json
import logging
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

# Path of a repository below the host, and of a branch/subdirectory link. Segments never start with "-",
# so GitLab's "/-/tree/..." is not taken for part of a group path.
_SEGMENT = r"[\w.][\w.-]*"

_listings: dict[str, tuple[float, dict]] = {}
log = logging.getLogger(__name__)


class RepoError(Exception):
    pass


class Provider:
    """One Git host at a base URL. Subclasses map its links and REST API onto branch/commit/tree/raw."""

    kind = ""
    label = ""
    repo_path = rf"{_SEGMENT}/{_SEGMENT}?"  # owner/repo
    tree_link = ""  # URL part between repository and "<branch>[/<subdir>]"

    def __init__(self, base: str, token_env: str = "", token: str = ""):
        self.base = base.rstrip("/")
        parts = urllib.parse.urlsplit(self.base)
        self.netloc = parts.netloc.lower()
        self.name = self.label if self.netloc in BUILTIN_HOSTS else self.netloc
        self.token_env = token_env
        self._token = token
        # Links match with either scheme (and "www." for the public hosts); the API uses the configured one.
        host = re.escape(self.netloc) + re.escape(parts.path)
        www = "(?:www\\.)?" if self.netloc in BUILTIN_HOSTS else ""
        self.url_re = re.compile(
            rf"^https?://{www}{host}/({self.repo_path})(?:\.git)?(?:{self.tree_link}([^/]+)(?:/(.+?))?)?/?$",
            re.IGNORECASE)

    @property
    def token(self) -> str:
        return (os.environ.get(self.token_env, "") if self.token_env else "") or self._token

    @property
    def token_hint(self) -> str:
        return self.token_env or f"a token for {self.netloc} in PARTSBIN_GIT_TOKENS"

    def auth_headers(self) -> dict:
        return {}

    def parse(self, url: str) -> dict | None:
        m = self.url_re.match(url)
        if not m:
            return None
        path, branch, subdir = m.groups()
        owner, _, name = path.rpartition("/")
        return {"host": self.name, "kind": self.kind, "owner": owner, "repo": name, "path": path,
                "branch": branch, "subdir": (subdir or "").strip("/")}

    def default_branch(self, info: dict) -> str:
        return self.get_json(self.api(info))["default_branch"]

    def get_json(self, url: str):
        return json.loads(_request(url, self)[0])


class GitHub(Provider):
    kind = "github"
    label = "GitHub"
    tree_link = "/tree/"

    def auth_headers(self):
        headers = {"Accept": "application/vnd.github+json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def api(self, info):
        return f"https://api.github.com/repos/{info['path']}"

    def commit(self, info, branch):
        return _request(f"{self.api(info)}/commits/{_q(branch, safe='')}", self,
                        accept="application/vnd.github.sha")[0].decode().strip()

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
    kind = "gitlab"
    label = "GitLab"
    repo_path = rf"(?:{_SEGMENT}/)+{_SEGMENT}?"  # group[/subgroup...]/repo
    tree_link = "/-/tree/"

    def auth_headers(self):
        return {"PRIVATE-TOKEN": self.token} if self.token else {}

    def api(self, info):
        return f"{self.base}/api/v4/projects/{_q(info['path'], safe='')}"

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


class Forgejo(Provider):
    """Forgejo and Gitea share this API (Codeberg runs Forgejo)."""

    kind = "forgejo"
    label = "Forgejo"
    tree_link = "/src/branch/"

    def auth_headers(self):
        return {"Authorization": f"token {self.token}"} if self.token else {}

    def api(self, info):
        return f"{self.base}/api/v1/repos/{info['path']}"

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


class Gitea(Forgejo):
    kind = "gitea"
    label = "Gitea"


class Codeberg(Forgejo):
    kind = "codeberg"
    label = "Codeberg"


BUILTIN_HOSTS = {"github.com", "gitlab.com", "codeberg.org"}
KINDS = {"gitlab": GitLab, "gitea": Gitea, "forgejo": Forgejo}


@functools.lru_cache(maxsize=8)
def _providers(hosts: str, tokens: str) -> tuple[Provider, ...]:
    """Built-in hosts plus PARTSBIN_GIT_HOSTS ("kind=base-url", separated by spaces, commas or newlines),
    with tokens from PARTSBIN_GIT_TOKENS ("host[:port]=token")."""
    token_by_host = {}
    for item in re.split(r"[\s,]+", tokens.strip()):
        if item:
            host, sep, token = item.partition("=")
            if not sep or not token:
                raise RepoError("PARTSBIN_GIT_TOKENS entries must look like host=token")
            token_by_host[host.lower()] = token
    found = [GitHub("https://github.com", "PARTSBIN_GITHUB_TOKEN"),
             GitLab("https://gitlab.com", "PARTSBIN_GITLAB_TOKEN"),
             Codeberg("https://codeberg.org", "PARTSBIN_CODEBERG_TOKEN")]
    for item in re.split(r"[\s,]+", hosts.strip()):
        if not item:
            continue
        kind, sep, base = item.partition("=")
        if not sep or kind.lower() not in KINDS:
            raise RepoError(f"PARTSBIN_GIT_HOSTS: '{item}' must be gitlab=URL, gitea=URL or forgejo=URL")
        if "://" not in base:
            base = "https://" + base
        netloc = urllib.parse.urlsplit(base).netloc.lower()
        if not netloc or netloc in BUILTIN_HOSTS:
            raise RepoError(f"PARTSBIN_GIT_HOSTS: invalid or built-in host in '{item}'")
        found.append(KINDS[kind.lower()](base, token=token_by_host.get(netloc, "")))
    # Longest base first, so an instance below a path wins over one at the same host's root.
    return tuple(sorted(found, key=lambda p: -len(p.base)))


def providers() -> tuple[Provider, ...]:
    hosts, tokens = os.environ.get("PARTSBIN_GIT_HOSTS", ""), os.environ.get("PARTSBIN_GIT_TOKENS", "")
    try:
        return _providers(hosts, tokens)
    except RepoError as e:
        if (hosts, tokens) not in _config_errors_logged:
            _config_errors_logged.add((hosts, tokens))
            log.error("%s; only the built-in hosts are used", e)
        return _providers("", "")


_config_errors_logged: set[tuple[str, str]] = set()


def _provider(url: str) -> tuple[Provider, dict]:
    for p in providers():
        info = p.parse(url.strip())
        if info:
            return p, info
    raise RepoError("Not a link to a supported repository host")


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
        name, hint = provider.name, provider.token_hint
        if e.code in (401, 404):
            raise RepoError(f"Not found on {name} (private repositories need {hint})") from e
        if e.code in (403, 429):
            raise RepoError(f"{name} rate limit reached or access denied; try again later or set {hint}") from e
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
