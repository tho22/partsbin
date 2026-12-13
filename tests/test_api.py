import io
import threading
import time

from PIL import Image

from app import recognize as rec


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "red").save(buf, format="JPEG")
    return buf.getvalue()


def test_part_lifecycle_and_stock(client):
    box = client.post("/api/locations", json={"name": "Box A"}).json()
    drawer = client.post("/api/locations", json={"name": "Drawer 1", "parent_id": box["id"]}).json()
    assert drawer["path"] == "Box A › Drawer 1"

    part = client.post("/api/parts", json={
        "name": "10k resistor", "category": "resistor", "value": "10 kΩ", "quantity": 20,
        "min_quantity": 10, "location_id": drawer["id"],
        "links": [{"label": "Shop", "url": "https://example.com"}],
    }).json()
    assert part["location_path"] == "Box A › Drawer 1"
    assert part["links"][0]["url"] == "https://example.com"

    part = client.post(f"/api/parts/{part['id']}/stock", json={"delta": -12}).json()
    assert part["quantity"] == 8
    assert [p["id"] for p in client.get("/api/parts?low_stock=true").json()] == [part["id"]]

    # Stock never goes negative.
    assert client.post(f"/api/parts/{part['id']}/stock", json={"delta": -100}).json()["quantity"] == 0
    assert client.get("/api/parts?q=10k").json()[0]["id"] == part["id"]


def test_location_cycle_rejected(client):
    a = client.post("/api/locations", json={"name": "A"}).json()
    b = client.post("/api/locations", json={"name": "B", "parent_id": a["id"]}).json()
    r = client.put(f"/api/locations/{a['id']}", json={"name": "A", "parent_id": b["id"]})
    assert r.status_code == 400


def test_project_reserve_and_consume(client):
    part = client.post("/api/parts", json={"name": "ESP32-DevKitC", "category": "dev-board", "quantity": 3}).json()
    pr = client.post("/api/projects", json={"name": "Weather station"}).json()
    pr = client.post(f"/api/projects/{pr['id']}/parts", json={"part_id": part["id"], "quantity": 2}).json()
    assert client.get(f"/api/parts/{part['id']}").json()["reserved"] == 2

    entry = pr["parts"][0]["entry_id"]
    client.post(f"/api/projects/{pr['id']}/parts/{entry}/consume")
    client.post(f"/api/projects/{pr['id']}/parts/{entry}/consume")  # idempotent
    p = client.get(f"/api/parts/{part['id']}").json()
    assert p["quantity"] == 1 and p["reserved"] == 0


def test_scan_and_qr(client):
    loc = client.post("/api/locations", json={"name": "Shelf"}).json()
    assert client.get(f"/api/scan?code=PB:L:{loc['id']}").json() == {"kind": "location", "id": loc["id"]}
    assert client.get("/api/scan?code=PB:L:99999").status_code == 404
    client.post("/api/parts", json={"name": "Timer", "mpn": "NE555P"})
    r = client.get("/api/scan?code=NE555P").json()
    assert r["kind"] == "search" and r["parts"][0]["mpn"] == "NE555P"
    svg = client.get(f"/api/qr/location/{loc['id']}.svg")
    assert svg.status_code == 200 and "<svg" in svg.text
    # Must be standalone (renders as <img>) and a regular 21x21 QR (+2 quiet zone), not Micro QR.
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg.text
    assert 'viewBox="0 0 100 100"' in svg.text


def test_image_upload_and_path_traversal(client):
    r = client.post("/api/images", files={"file": ("x.jpg", _jpeg(), "image/jpeg")})
    name = r.json()["image"]
    assert client.get(f"/api/images/{name}").status_code == 200
    assert client.get("/api/images/..%2Fpartsbin.db").status_code == 404
    assert client.post("/api/images", files={"file": ("x.txt", b"hi", "text/plain")}).status_code == 415


def test_recognize_with_matches(client, monkeypatch):
    existing = client.post("/api/parts", json={"name": "Timer IC", "category": "ic", "mpn": "NE555P"}).json()

    def fake(data, hint):
        assert hint == "bag"
        return rec.Recognition(hint="", candidates=[rec.Candidate(
            name="NE555 timer", category="ic", value="", package="DIP-8", manufacturer="TI", mpn="NE555P",
            description="Timer", markings="NE555P", quantity=5, confidence="high", datasheet_url="")])

    monkeypatch.setattr(rec, "recognize", fake)
    start = client.post("/api/recognize", files={"file": ("x.jpg", _jpeg(), "image/jpeg")}, data={"hint": "bag"})
    assert start.status_code == 202
    r = _wait_for_job(client, start.json()["job_id"])
    assert r["status"] == "done"
    assert existing["id"] in [m["id"] for m in r["candidates"][0]["matches"]]


def test_recognize_slow_job_reports_pending(client, monkeypatch):
    release = threading.Event()

    def slow(data, hint):
        release.wait(5)
        return rec.Recognition(hint="", candidates=[])

    monkeypatch.setattr(rec, "recognize", slow)
    job_id = client.post("/api/recognize", files={"file": ("x.jpg", _jpeg(), "image/jpeg")}).json()["job_id"]
    assert client.get(f"/api/recognize/{job_id}").json()["status"] == "pending"
    release.set()
    assert _wait_for_job(client, job_id)["status"] == "done"


def test_recognize_error_reported_by_job(client, monkeypatch):
    def boom(data, hint):
        raise rec.RecognitionError("Anthropic API key is missing or invalid")
    monkeypatch.setattr(rec, "recognize", boom)
    job_id = client.post("/api/recognize", files={"file": ("x.jpg", _jpeg(), "image/jpeg")}).json()["job_id"]
    r = _wait_for_job(client, job_id)
    assert r["status"] == "error" and "API key" in r["error"]
    assert client.get("/api/recognize/doesnotexist").status_code == 404


def _wait_for_job(client, job_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(f"/api/recognize/{job_id}").json()
        if r["status"] != "pending":
            return r
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_prepare_image_downscales():
    buf = io.BytesIO()
    Image.new("RGBA", (4000, 3000)).save(buf, format="PNG")
    b64, media = rec._prepare_image(buf.getvalue())
    import base64
    img = Image.open(io.BytesIO(base64.b64decode(b64)))
    assert media == "image/jpeg" and max(img.size) == rec.MAX_EDGE


def test_spa_fallback(client):
    assert "Partsbin" in client.get("/some/deep/link").text
    assert client.get("/api/does-not-exist").status_code == 404
    assert client.get("/sw.js").status_code == 200


def test_multiple_images(client):
    up = lambda: client.post("/api/images", files={"file": ("x.jpg", _jpeg(), "image/jpeg")}).json()["image"]
    a, b, c = up(), up(), up()
    part = client.post("/api/parts", json={"name": "Pi 5", "images": [a, b, a]}).json()
    assert part["images"] == [a, b] and part["image"] == a
    assert client.get("/api/parts?q=Pi 5").json()[0]["image"] == a

    # Reorder (new cover) and swap one photo: the dropped file is deleted.
    part = client.put(f"/api/parts/{part['id']}", json={"name": "Pi 5", "images": [c, b]}).json()
    assert part["images"] == [c, b] and part["image"] == c
    assert client.get(f"/api/images/{a}").status_code == 404

    # Legacy client sending only the unchanged cover keeps all photos.
    part = client.put(f"/api/parts/{part['id']}", json={"name": "Pi 5", "image": c}).json()
    assert part["images"] == [c, b]

    assert client.post("/api/parts", json={"name": "x", "images": ["../partsbin.db"]}).status_code == 400
    client.delete(f"/api/parts/{part['id']}")
    assert client.get(f"/api/images/{b}").status_code == 404 and client.get(f"/api/images/{c}").status_code == 404


def test_legacy_image_migration(client):
    from app import db
    name = client.post("/api/images", files={"file": ("x.jpg", _jpeg(), "image/jpeg")}).json()["image"]
    with db.connect() as conn:
        pid = conn.execute("INSERT INTO parts(name, image) VALUES ('old', ?)", (name,)).lastrowid
    db.init_db()
    db.init_db()
    assert client.get(f"/api/parts/{pid}").json()["images"] == [name]


def test_static_files_revalidate(client):
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert client.get("/api/meta").json()["version"]


def test_project_links(client):
    pr = client.post("/api/projects", json={
        "name": "Audio sync", "links": [{"label": "Git", "url": "https://git.example.com/audio-sync"}]}).json()
    assert pr["links"][0]["label"] == "Git"
    # Updating without links keeps them, an explicit list replaces them.
    pr = client.put(f"/api/projects/{pr['id']}", json={"name": "Audio sync", "status": "active"}).json()
    assert len(pr["links"]) == 1
    pr = client.put(f"/api/projects/{pr['id']}", json={"name": "Audio sync", "links": []}).json()
    assert pr["links"] == []
    assert client.put("/api/projects/99999", json={"name": "x"}).status_code == 404


def test_project_files(client):
    from app.db import FILE_DIR

    pr = client.post("/api/projects", json={"name": "Board"}).json()
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    pr = client.post(f"/api/projects/{pr['id']}/files",
                     files={"file": ("../../wiring diagram.svg", svg, "image/svg+xml")}).json()
    f = pr["files"][0]
    assert f["filename"] == "wiring diagram.svg" and f["size"] == len(svg)

    res = client.get(f"/api/projects/{pr['id']}/files/{f['id']}/{f['filename']}")
    assert res.content == svg
    assert res.headers["content-type"].startswith("image/svg+xml")
    assert "sandbox" in res.headers["content-security-policy"]

    sch = b"(kicad_sch (version 20231120))"
    pr = client.post(f"/api/projects/{pr['id']}/files", files={"file": ("main.kicad_sch", sch)}).json()
    kf = next(x for x in pr["files"] if x["filename"] == "main.kicad_sch")
    res = client.get(f"/api/projects/{pr['id']}/files/{kf['id']}/main.kicad_sch?download=true")
    assert res.content == sch and res.headers["content-type"].startswith("text/plain")
    assert "attachment" in res.headers["content-disposition"]

    assert client.post(f"/api/projects/{pr['id']}/files", files={"file": ("x.exe", b"MZ")}).status_code == 415
    assert client.post("/api/projects/99999/files", files={"file": ("a.svg", svg)}).status_code == 404
    # A file id of another project is not served.
    other = client.post("/api/projects", json={"name": "Other"}).json()
    assert client.get(f"/api/projects/{other['id']}/files/{f['id']}/x.svg").status_code == 404

    stored = {p.name for p in FILE_DIR.iterdir()}
    pr = client.delete(f"/api/projects/{pr['id']}/files/{f['id']}").json()
    assert [x["filename"] for x in pr["files"]] == ["main.kicad_sch"]
    assert len({p.name for p in FILE_DIR.iterdir()}) == len(stored) - 1
    client.delete(f"/api/projects/{pr['id']}")
    assert len({p.name for p in FILE_DIR.iterdir()}) == len(stored) - 2


def test_project_repo_files(client, monkeypatch):
    import json as _json

    from app import repo

    sha = "a" * 40
    calls = []

    def fake_request(url, provider, accept="", limit=0):
        calls.append(url)
        if url.endswith("/repos/me/board"):
            return _json.dumps({"default_branch": "main"}).encode(), {}
        if url.endswith("/commits/main"):
            return sha.encode(), {}
        if f"/git/trees/{sha}" in url:
            return _json.dumps({"sha": "t" * 40, "truncated": False, "tree": [
                {"type": "blob", "path": "hw/board.kicad_sch", "size": 10},
                {"type": "blob", "path": "hw/wiring.svg", "size": 20},
                {"type": "blob", "path": "fw/main.c", "size": 30},
                {"type": "tree", "path": "hw"},
            ]}).encode(), {}
        if url == f"https://raw.githubusercontent.com/me/board/{sha}/hw/wiring.svg":
            return b"<svg/>", {}
        raise AssertionError(url)

    monkeypatch.setattr(repo, "_request", fake_request)
    monkeypatch.setattr(repo, "_listings", {})
    pr = client.post("/api/projects", json={"name": "Board", "links": [
        {"label": "Git", "url": "https://github.com/me/board"}, {"label": "Shop", "url": "https://shop.example"}]}).json()
    repos = client.get(f"/api/projects/{pr['id']}/repos").json()
    assert len(repos) == 1 and repos[0]["sha"] == sha
    assert [f["path"] for f in repos[0]["files"]] == ["hw/board.kicad_sch", "hw/wiring.svg"]

    # Listings are cached.
    n = len(calls)
    client.get(f"/api/projects/{pr['id']}/repos")
    assert len(calls) == n

    link_id = repos[0]["link_id"]
    res = client.get(f"/api/projects/{pr['id']}/repos/{link_id}/{sha}/hw/wiring.svg")
    assert res.content == b"<svg/>" and "sandbox" in res.headers["content-security-policy"]
    assert client.get(f"/api/projects/{pr['id']}/repos/{link_id}/{sha}/fw/main.c").status_code == 415
    # Path traversal and non-SHA refs are refused before anything is fetched.
    n = len(calls)
    for bad_sha, bad_path in ((sha, "hw/../x.svg"), (sha, "/etc/x.svg"), ("main", "hw/wiring.svg")):
        try:
            repo.fetch_file("https://github.com/me/board", bad_sha, bad_path)
            raise AssertionError(bad_path)
        except repo.RepoError:
            pass
    assert len(calls) == n
    assert client.get(f"/api/projects/{pr['id']}/repos/{link_id}/nothex/hw/wiring.svg").status_code == 502
    shop = pr["links"][1]["id"]
    assert client.get(f"/api/projects/{pr['id']}/repos/{shop}/{sha}/hw/wiring.svg").status_code == 404


def test_repo_url_parsing():
    from app import repo

    assert repo.parse("https://github.com/me/board.git")["repo"] == "board"
    assert repo.parse("https://github.com/me/board/tree/dev/hw/") == {
        "host": "GitHub", "kind": "github", "owner": "me", "repo": "board", "path": "me/board",
        "branch": "dev", "subdir": "hw"}
    gl = repo.parse("https://gitlab.com/group/sub/board/-/tree/main/pcb")
    assert (gl["host"], gl["path"], gl["repo"], gl["branch"], gl["subdir"]) == (
        "GitLab", "group/sub/board", "board", "main", "pcb")
    assert repo.parse("https://gitlab.com/group/board.git")["path"] == "group/board"
    cb = repo.parse("https://codeberg.org/me/board/src/branch/dev/hw")
    assert (cb["host"], cb["path"], cb["branch"], cb["subdir"]) == ("Codeberg", "me/board", "dev", "hw")
    assert repo.parse("https://example.com/me/board") is None
    assert repo.parse("https://github.com/me") is None


def test_gitlab_listing_paginates(monkeypatch):
    import json as _json

    from app import repo

    sha = "b" * 40
    api = "https://gitlab.com/api/v4/projects/group%2Fsub%2Fboard"

    def fake_request(url, provider, accept="", limit=0):
        if url == api:
            return _json.dumps({"default_branch": "main"}).encode(), {}
        if url == f"{api}/repository/commits/main":
            return _json.dumps({"id": sha}).encode(), {}
        if url.startswith(f"{api}/repository/tree?") and f"ref={sha}" in url:
            page = url.rsplit("page=", 1)[1]
            entries = {"1": [{"type": "blob", "path": "pcb/a.kicad_sch"}, {"type": "tree", "path": "pcb"}],
                       "2": [{"type": "blob", "path": "pcb/a.kicad_pcb"}, {"type": "blob", "path": "README.md"}]}[page]
            return _json.dumps(entries).encode(), {"x-next-page": "2" if page == "1" else ""}
        if url == f"{api}/repository/files/pcb%2Fa.kicad_pcb/raw?ref={sha}":
            return b"(kicad_pcb)", {}
        raise AssertionError(url)

    monkeypatch.setattr(repo, "_request", fake_request)
    monkeypatch.setattr(repo, "_listings", {})
    r = repo.list_files("https://gitlab.com/group/sub/board", {".kicad_sch", ".kicad_pcb"})
    assert r["sha"] == sha and not r["truncated"]
    assert [f["path"] for f in r["files"]] == ["pcb/a.kicad_pcb", "pcb/a.kicad_sch"]
    assert repo.fetch_file("https://gitlab.com/group/sub/board", sha, "pcb/a.kicad_pcb") == b"(kicad_pcb)"


def test_codeberg_listing(monkeypatch):
    import json as _json

    from app import repo

    sha = "c" * 40
    api = "https://codeberg.org/api/v1/repos/me/board"

    def fake_request(url, provider, accept="", limit=0):
        if url == f"{api}/branches/dev":
            return _json.dumps({"commit": {"id": sha}}).encode(), {}
        if url.startswith(f"{api}/git/trees/{sha}?"):
            page = url.rsplit("page=", 1)[1]
            entries = {"1": [{"type": "blob", "path": "hw/x.svg", "size": 5}],
                       "2": [{"type": "blob", "path": "hw/y.svg", "size": 6}]}[page]
            return _json.dumps({"tree": entries, "total_count": 2, "truncated": False}).encode(), {}
        if url == f"{api}/raw/hw/x.svg?ref={sha}":
            return b"<svg/>", {}
        raise AssertionError(url)

    monkeypatch.setattr(repo, "_request", fake_request)
    monkeypatch.setattr(repo, "_listings", {})
    url = "https://codeberg.org/me/board/src/branch/dev/hw"
    r = repo.list_files(url, {".svg"})
    assert r["branch"] == "dev" and [f["size"] for f in r["files"]] == [5, 6]
    assert repo.fetch_file(url, sha, "hw/x.svg") == b"<svg/>"


def test_self_hosted_instances(monkeypatch):
    import json as _json

    from app import repo

    monkeypatch.setenv("PARTSBIN_GIT_HOSTS", "gitea=http://gitea.lan:3000, gitlab=git.example.org/gitlab\nforgejo=forge.example.org")
    monkeypatch.setenv("PARTSBIN_GIT_TOKENS", "gitea.lan:3000=secret-gitea")
    gt = repo.parse("http://gitea.lan:3000/me/board/src/branch/main/hw")
    assert (gt["kind"], gt["host"], gt["path"], gt["subdir"]) == ("gitea", "gitea.lan:3000", "me/board", "hw")
    # A link may use the other scheme; GitLab below a path prefix keeps its group path.
    gl = repo.parse("http://git.example.org/gitlab/team/hw/board/-/tree/dev")
    assert (gl["kind"], gl["path"], gl["branch"]) == ("gitlab", "team/hw/board", "dev")
    assert repo.parse("https://forge.example.org/me/board")["kind"] == "forgejo"
    assert repo.parse("https://unknown.example.org/me/board") is None

    sha = "d" * 40
    seen_headers = []

    def fake_request(url, provider, accept="", limit=0):
        seen_headers.append(provider.auth_headers())
        api = "http://gitea.lan:3000/api/v1/repos/me/board"
        if url == api:
            return _json.dumps({"default_branch": "main"}).encode(), {}
        if url == f"{api}/branches/main":
            return _json.dumps({"commit": {"id": sha}}).encode(), {}
        if url.startswith(f"{api}/git/trees/{sha}?"):
            return _json.dumps({"tree": [{"type": "blob", "path": "a.kicad_sch", "size": 3}], "total_count": 1}).encode(), {}
        raise AssertionError(url)

    monkeypatch.setattr(repo, "_request", fake_request)
    monkeypatch.setattr(repo, "_listings", {})
    r = repo.list_files("http://gitea.lan:3000/me/board", {".kicad_sch"})
    assert r["sha"] == sha and r["files"][0]["path"] == "a.kicad_sch"
    assert seen_headers[0] == {"Authorization": "token secret-gitea"}


def test_bad_git_host_config_keeps_builtin_hosts(monkeypatch):
    from app import repo

    monkeypatch.setenv("PARTSBIN_GIT_HOSTS", "svn=https://svn.example.org")
    assert repo.parse("https://github.com/me/board")["kind"] == "github"
    assert repo.parse("https://svn.example.org/me/board") is None
    monkeypatch.setenv("PARTSBIN_GIT_HOSTS", "gitea=https://github.com")  # built-in hosts cannot be redefined
    assert repo.parse("https://github.com/me/board")["kind"] == "github"


def test_project_links_carry_repo_kind(client, monkeypatch):
    monkeypatch.setenv("PARTSBIN_GIT_HOSTS", "gitea=http://gitea.lan:3000")
    pr = client.post("/api/projects", json={"name": "Kinds", "links": [
        {"url": "http://gitea.lan:3000/me/board"}, {"url": "https://gitlab.com/g/sub/board"},
        {"url": "https://shop.example.com/cart"}]}).json()
    assert [link["kind"] for link in pr["links"]] == ["gitea", "gitlab", None]


def test_part_links_carry_repo_kind(client, monkeypatch):
    monkeypatch.setenv("PARTSBIN_GIT_HOSTS", "forgejo=https://forge.example.org")
    part = client.post("/api/parts", json={"name": "Breakout", "links": [
        {"label": "Design", "url": "https://forge.example.org/me/breakout"},
        {"label": "Shop", "url": "https://shop.example.com/breakout"}]}).json()
    assert [link["kind"] for link in part["links"]] == ["forgejo", None]
    assert [link["kind"] for link in client.get(f"/api/parts/{part['id']}").json()["links"]] == ["forgejo", None]
