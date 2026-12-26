import base64
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import webview

FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable if FROZEN else __file__).resolve().parent
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))
DATA = ROOT / "data"
CACHE = DATA / "cache"
INST = DATA / "instances"
RUNTIMES = DATA / "runtimes"
THEMES = DATA / "themes"
SKINS = DATA / "skins"
LOGOS = DATA / "instance_logos"
LIBS = CACHE / "libraries"
ASSETS = CACHE / "assets"

MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
LOADERS = {
    "fabric": "https://meta.fabricmc.net/v2",
    "quilt": "https://meta.quiltmc.org/v3",
}
DEFAULT_SERVERS_URL = "https://nintendo-source.github.io/Glaxist-v2.0/servers.json"
DEFAULT_UPDATE_URL = "https://nintendo-source.github.io/Glaxist-v2.0/manifest.json"
DISCORD_INVITE_URL = "https://discord.gg/mNYXEav4GQ"
LAUNCHER_VERSION = "2.0.0"

SCRAPE_SOURCES = [
    ("minecraft-servers.gg", "https://minecraft-servers.gg/cracked-servers"),
    ("TopMinecraftServers", "https://topminecraftservers.org/type/Cracked"),
    ("Minecraft-ServerList", "https://minecraft-serverlist.com/list/edition/java/cracked"),
    ("TopG", "https://topg.org/minecraft-servers/type/cracked/"),
]

HOST_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:net|org|com|gg|fun|host|mc|eu|us|io|xyz|top|cc|co|me|online|live|play|craft)"
    r"(?::\d{2,5})?\b",
    re.I,
)
BLOCKED_HOSTS = {
    "minecraft-servers.gg", "topminecraftservers.org", "minecraft-serverlist.com",
    "topg.org", "discord.gg", "discord.com", "youtube.com", "youtu.be",
    "cloudflare.com", "jsdelivr.net", "mojang.com", "modrinth.com",
}


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return default


def write(path, value):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value, indent=2), "utf-8")


def get_json(url, headers=None, params=None):
    r = requests.get(url, headers=headers or {}, params=params or {}, timeout=25)
    r.raise_for_status()
    return r.json()


def digest(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, path, checksum=None, algo="sha1"):
    if path.exists() and (not checksum or digest(path, algo) == checksum):
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
    with requests.get(url, stream=True, timeout=60) as r, open(part, "wb") as f:
        r.raise_for_status()
        for chunk in r.iter_content(1 << 20):
            f.write(chunk)
    if checksum and digest(part, algo) != checksum:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"Checksum mismatch: {url}")
    os.replace(part, path)
    return path


def offline_uuid_hex(name):
    return uuid.UUID(bytes=hashlib.md5(f"OfflinePlayer:{name}".encode()).digest(), version=3).hex


def offline_uuid_dashed(name):
    return str(uuid.UUID(bytes=hashlib.md5(f"OfflinePlayer:{name}".encode()).digest(), version=3))


def file_to_data_url(path):
    p = Path(path)
    if not p.exists() or not p.is_file():
        return ""
    ext = p.suffix.lstrip(".").lower() or "png"
    mime_map = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "svg": "image/svg+xml", "webp": "image/webp"}
    mime = mime_map.get(ext, f"image/{ext}")
    return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")


def _avatar_data_url():
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = DATA / f"avatar.{ext}"
        if p.exists():
            return file_to_data_url(p)
    return ""


def manifest():
    cached = CACHE / "versions.json"
    try:
        write(cached, get_json(MANIFEST))
    except requests.RequestException:
        if not cached.exists():
            raise
    return read(cached)


def vanilla(mc):
    entry = next(v for v in manifest()["versions"] if v["id"] == mc)
    return read(download(entry["url"], CACHE / "meta" / f"{mc}.json", entry["sha1"]))


def java(major):
    major = 17 if major == 16 else major
    home = RUNTIMES / str(major)
    found = next(home.glob("*/bin/javaw.exe"), None)
    if found:
        return found
    pkg = get_json(
        f"https://api.adoptium.net/v3/assets/latest/{major}/hotspot?os=windows&architecture=x64&image_type=jre"
    )[0]["binary"]["package"]
    archive = download(pkg["link"], CACHE / pkg["name"], pkg["checksum"], "sha256")
    with zipfile.ZipFile(archive) as z:
        z.extractall(home)
    archive.unlink(missing_ok=True)
    return next(home.glob("*/bin/javaw.exe"))


def allowed(rules):
    if not rules:
        return True
    ok = False
    for rule in rules:
        os_rule = rule.get("os", {})
        if "features" in rule or os_rule.get("name", "windows") != "windows" or os_rule.get("arch") == "x86":
            continue
        ok = rule["action"] == "allow"
    return ok


def libraries(entries, natives):
    paths = {}
    for lib in filter(lambda l: allowed(l.get("rules")), entries):
        parts = lib["name"].split(":")
        dl = lib.get("downloads", {})
        art = dl.get("artifact")
        if not art and "url" in lib:
            file = "-".join(parts[1:]) + ".jar"
            rel = f"{parts[0].replace('.', '/')}/{parts[1]}/{parts[2]}/{file}"
            art = {"path": rel, "url": lib["url"].rstrip("/") + "/" + rel, "sha1": lib.get("sha1")}
        if art:
            key = ":".join(parts[:2] + parts[3:])
            paths[key] = download(art["url"], LIBS / art["path"], art.get("sha1"))
        classifier = lib.get("natives", {}).get("windows")
        if classifier:
            art = dl["classifiers"][classifier.replace("${arch}", "64")]
            jar = download(art["url"], LIBS / art["path"], art["sha1"])
            with zipfile.ZipFile(jar) as z:
                z.extractall(natives, [n for n in z.namelist() if n.endswith(".dll")])
    return [str(p) for p in paths.values()]


def assets(meta, game):
    info = meta["assetIndex"]
    index = read(download(info["url"], ASSETS / "indexes" / f"{info['id']}.json", info["sha1"]))

    def fetch(item):
        name, obj = item
        h = obj["hash"]
        src = download(f"https://resources.download.minecraft.net/{h[:2]}/{h}", ASSETS / "objects" / h[:2] / h, h)
        if index.get("virtual") or index.get("map_to_resources"):
            dest = (game / "resources" if index.get("map_to_resources") else ASSETS / "virtual" / info["id"]) / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)

    with ThreadPoolExecutor(16) as pool:
        list(pool.map(fetch, index["objects"].items()))
    return info["id"]


def arguments(items, values):
    out = []
    for a in items:
        if isinstance(a, str):
            out.append(a)
        elif allowed(a.get("rules")):
            out += a["value"] if isinstance(a["value"], list) else [a["value"]]
    return [re.sub(r"\$\{(\w+)\}", lambda m: values.get(m[1], ""), a) for a in out]


def launch(folder, username):
    cfg = read(folder / "instance.json", {})
    mc, loader = cfg["version"], cfg["loader"]
    game, natives = folder / "minecraft", folder / "natives"
    game.mkdir(exist_ok=True)
    natives.mkdir(exist_ok=True)
    meta = vanilla(mc)
    entries, extra_jvm, extra_game, main = meta["libraries"], [], [], meta["mainClass"]
    if loader in LOADERS:
        base = f"{LOADERS[loader]}/versions/loader/{mc}"
        builds = get_json(base)
        if not builds:
            raise RuntimeError(f"{loader} does not support {mc}")
        build = next((b for b in builds if "-" not in b["loader"]["version"]), builds[0])["loader"]["version"]
        profile = get_json(f"{base}/{build}/profile/json")
        entries = entries + profile["libraries"]
        main = profile["mainClass"]
        extra_jvm = profile.get("arguments", {}).get("jvm", [])
        extra_game = profile.get("arguments", {}).get("game", [])
    elif loader in ("forge", "neoforge"):
        local_profile = folder / f"{loader}-profile.json"
        if local_profile.exists():
            profile = read(local_profile, {})
            entries = entries + profile.get("libraries", [])
            main = profile.get("mainClass", main)
            extra_jvm = profile.get("arguments", {}).get("jvm", [])
            extra_game = profile.get("arguments", {}).get("game", [])
    client = meta["downloads"]["client"]
    cp = libraries(entries, natives)
    cp.append(str(download(client["url"], CACHE / "clients" / f"{mc}.jar", client["sha1"])))
    index = assets(meta, game)
    values = dict(
        auth_player_name=username,
        version_name=mc,
        game_directory=str(game),
        assets_root=str(ASSETS),
        game_assets=str(ASSETS / "virtual" / index),
        assets_index_name=index,
        auth_uuid=offline_uuid_dashed(username),
        auth_access_token="0",
        auth_session="0",
        user_type="legacy",
        user_properties="{}",
        version_type=meta["type"],
        natives_directory=str(natives),
        launcher_name="Glaxist",
        launcher_version=LAUNCHER_VERSION,
        classpath=";".join(cp),
        classpath_separator=";",
        library_directory=str(LIBS),
    )
    modern = meta.get("arguments")
    jvm = modern["jvm"] if modern else ["-Djava.library.path=${natives_directory}", "-cp", "${classpath}"]
    game_args = modern["game"] if modern else meta["minecraftArguments"].split()
    ram = int(cfg.get("ram") or read(DATA / "settings.json", {}).get("ram_mb", 4096))
    cmd = [
        str(java(meta.get("javaVersion", {}).get("majorVersion", 8))),
        f"-Xmx{ram}M",
        *arguments(jvm + extra_jvm, values),
        main,
        *arguments(game_args + extra_game, values),
    ]
    with open(folder / "launcher.log", "w", encoding="utf-8") as log:
        subprocess.Popen(cmd, cwd=game, stdout=log, stderr=subprocess.STDOUT)


def _clean_text(raw_html):
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw_html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _attach_server_icons(servers):
    for srv in servers:
        if srv.get("icon"):
            continue
        host = (srv.get("ip") or "").split(":")[0].strip()
        if host:
            srv["icon"] = f"https://api.mcstatus.io/v2/icon/{host}"
    return servers


def _scrape_cracked_servers(limit=60):
    servers = []
    seen = set()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    for source_name, url in SCRAPE_SOURCES:
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            resp.raise_for_status()
            page = resp.text
        except requests.RequestException:
            continue

        blocks = re.findall(r"<(?:tr|li|article|div)[^>]*>.*?</(?:tr|li|article|div)>", page, flags=re.S | re.I)
        for block in blocks:
            text = _clean_text(block)
            if len(text) < 8 or len(text) > 600:
                continue
            matches = [m.group(0).lower() for m in HOST_RE.finditer(text)]
            ip = next((h for h in matches if h.split(":")[0] not in BLOCKED_HOSTS), "")
            if not ip or ip in seen:
                continue
            seen.add(ip)

            img_match = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', block, flags=re.I)
            icon_url = html.unescape(img_match.group(1)) if img_match else ""
            if icon_url.startswith("//"):
                icon_url = "https:" + icon_url
            elif icon_url.startswith("/"):
                icon_url = ""

            players_match = re.search(r"\b(\d{1,5})\s*/\s*(\d{1,5})\b", text)
            players = f"{players_match.group(1)}/{players_match.group(2)}" if players_match else ""
            ver_match = re.search(r"\b(26\.\d+(?:\.\d+)?|1\.\d{1,2}(?:\.\d+)?)\b", text)
            version = ver_match.group(1) if ver_match else ""
            before_ip = text.split(ip, 1)[0] if ip in text else text
            name = re.sub(r"^[#*\d\.\-\s|]+", "", before_ip).strip(" -|•")[:44] or ip
            servers.append({
                "name": name,
                "ip": ip,
                "icon": icon_url,
                "mode": f"Cracked · {source_name}",
                "version": version,
                "players": players,
            })
            if len(servers) >= limit:
                return _attach_server_icons(servers)
    return _attach_server_icons(servers)


def _list_folder_items(folder, exts):
    folder.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file():
            continue
        name = p.name
        disabled = name.endswith(".disabled")
        clean_name = name[:-9] if disabled else name
        if not any(clean_name.lower().endswith(ext) for ext in exts):
            continue
        items.append({"name": name, "label": clean_name, "enabled": not disabled})
    return items


class Api:
    """Methods exposed to the UI."""

    def __init__(self, window=None):
        self._window = window
        self._status = "Ready"
        self._search_cache = {}

    def attach_window(self, window):
        self._window = window

    def state(self):
        items = []
        for p in sorted(INST.glob("*/instance.json")):
            cfg = dict(read(p, {}), id=p.parent.name)
            logo_file = next((LOGOS / f"{p.parent.name}.{ext}" for ext in ("png", "jpg", "jpeg", "webp") if (LOGOS / f"{p.parent.name}.{ext}").exists()), None)
            cfg["logo"] = file_to_data_url(logo_file) if logo_file else ""
            items.append(cfg)
        settings = read(DATA / "settings.json", {"ram_mb": 4096})
        settings.pop("update_url", None)
        return {
            "instances": items,
            "status": self._status,
            "user": read(DATA / "user.json", "Glaxist"),
            "avatar": _avatar_data_url(),
            "discord_url": DISCORD_INVITE_URL,
            "settings": settings,
            "version": LAUNCHER_VERSION,
        }

    def open_discord(self):
        os.startfile(DISCORD_INVITE_URL) if os.name == "nt" else None
        return DISCORD_INVITE_URL

    def pick_file(self, mode="image"):
        if not self._window:
            return ""
        filters = {
            "image": ("Images (*.png;*.jpg;*.jpeg;*.webp)", "*.png;*.jpg;*.jpeg;*.webp"),
            "font": ("Fonts (*.ttf;*.otf;*.woff2)", "*.ttf;*.otf;*.woff2"),
            "audio": ("Audio (*.mp3;*.wav;*.ogg)", "*.mp3;*.wav;*.ogg"),
            "mc_asset": ("Minecraft Files (*.jar;*.zip;*.mrpack)", "*.jar;*.zip;*.mrpack"),
        }
        ft = filters.get(mode, ("All files (*.*)", "*.*"))
        selected = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=[f"{ft[0]}"])
        if not selected:
            return ""
        path = selected[0]
        if mode in ("image", "font", "audio"):
            return {"path": path, "data_url": file_to_data_url(path) if mode == "image" else ""}
        return {"path": path, "name": Path(path).name}

    def offline_uuid(self, username):
        clean = (username or "Glaxist").strip() or "Glaxist"
        return offline_uuid_hex(clean)

    def set_avatar(self, data_url):
        if not data_url or "," not in data_url:
            return ""
        header, b64 = data_url.split(",", 1)
        ext = "jpg" if ("jpeg" in header or "jpg" in header) else ("webp" if "webp" in header else "png")
        for old in DATA.glob("avatar.*"):
            old.unlink(missing_ok=True)
        target = DATA / f"avatar.{ext}"
        target.write_bytes(base64.b64decode(b64))
        self._status = "Profile picture saved"
        return _avatar_data_url()

    def clear_avatar(self):
        for old in DATA.glob("avatar.*"):
            old.unlink(missing_ok=True)
        self._status = "Profile picture removed"
        return ""

    def versions(self, query, kind):
        q = (query or "").lower()
        return [v["id"] for v in manifest()["versions"] if v["type"] == kind and q in v["id"].lower()][:80]

    def create(self, name, version, loader):
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", (name or version)).strip("-") or uuid.uuid4().hex[:8]
        folder = INST / slug
        if folder.exists():
            raise RuntimeError("An instance with that name exists")
        settings = read(DATA / "settings.json", {})
        write(folder / "instance.json", {
            "name": name or version,
            "version": version,
            "loader": loader,
            "ram": int(settings.get("ram_mb", 4096)),
        })

    def set_instance_logo(self, iid, data_url):
        slug = Path(iid).name
        if not slug or "," not in data_url:
            return ""
        header, b64 = data_url.split(",", 1)
        ext = "jpg" if ("jpeg" in header or "jpg" in header) else ("webp" if "webp" in header else "png")
        for old in LOGOS.glob(f"{slug}.*"):
            old.unlink(missing_ok=True)
        target = LOGOS / f"{slug}.{ext}"
        target.write_bytes(base64.b64decode(b64))
        self._status = "Instance logo updated"
        return file_to_data_url(target)

    def update_instance_settings(self, iid, ram_mb, loader):
        folder = INST / Path(iid).name
        cfg_path = folder / "instance.json"
        cfg = read(cfg_path, {})
        cfg["ram"] = max(1024, int(ram_mb or 4096))
        if loader:
            cfg["loader"] = loader
        write(cfg_path, cfg)
        self._status = f"Saved {cfg.get('name', iid)} settings"

    def instance_contents(self, iid):
        game = INST / Path(iid).name / "minecraft"
        return {
            "mods": _list_folder_items(game / "mods", (".jar",)),
            "resourcepacks": _list_folder_items(game / "resourcepacks", (".zip",)),
            "shaderpacks": _list_folder_items(game / "shaderpacks", (".zip",)),
            "saves": [
                {"name": p.name, "label": p.name, "enabled": True}
                for p in sorted((game / "saves").iterdir() if (game / "saves").exists() else [], key=lambda x: x.name.lower())
                if p.is_dir()
            ],
        }

    def toggle_item(self, iid, category, filename):
        folder_map = {"mods": "mods", "resourcepacks": "resourcepacks", "shaderpacks": "shaderpacks"}
        sub = folder_map.get(category)
        if not sub:
            return
        p = INST / Path(iid).name / "minecraft" / sub / Path(filename).name
        if not p.exists():
            return
        p.rename(p.with_name(p.name[:-9] if p.name.endswith(".disabled") else p.name + ".disabled"))

    def play(self, iid, username):
        user = (username or "Glaxist").strip() or "Glaxist"
        if not re.fullmatch(r"\w{3,16}", user, re.ASCII):
            raise RuntimeError("Username: 3-16 letters, digits or _")
        write(DATA / "user.json", user)

        def work():
            try:
                self._status = "Downloading and starting..."
                launch(INST / Path(iid).name, user)
                self._status = "Game started"
            except Exception as e:
                self._status = f"Launch failed: {e}"

        threading.Thread(target=work, daemon=True).start()

    def mods(self, iid):
        return [x["name"] for x in self.instance_contents(iid)["mods"]]

    def toggle(self, iid, mod):
        self.toggle_item(iid, "mods", mod)

    def open_folder(self, iid):
        folder = INST / Path(iid).name
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    def log(self, iid):
        p = INST / Path(iid).name / "launcher.log"
        return p.read_text("utf-8", "replace")[-8000:] if p.exists() else "No log yet"

    def explore_search(self, source, category, query, index="relevance", game_version="", loader=""):
        q = (query or "").strip()
        if source == "modrinth":
            facet_groups = []
            if category == "map":
                facet_groups.append(["project_type:datapack", "categories:worldgen"])
            elif category:
                facet_groups.append([f"project_type:{category}"])
            if game_version:
                facet_groups.append([f"versions:{game_version}"])
            if loader:
                facet_groups.append([f"categories:{loader}"])
            params = {"limit": 24, "index": index or "relevance"}
            if q:
                params["query"] = q
            if facet_groups:
                params["facets"] = json.dumps(facet_groups)
            data = get_json("https://api.modrinth.com/v2/search", params=params)
            results = []
            for hit in data.get("hits", []):
                item_id = f"mr:{hit['project_id']}"
                self._search_cache[item_id] = {
                    "source": "modrinth",
                    "project_id": hit["project_id"],
                    "category": category,
                }
                results.append({
                    "id": item_id,
                    "title": hit["title"],
                    "author": hit.get("author", ""),
                    "icon": hit.get("icon_url", ""),
                    "downloads": hit.get("downloads", 0),
                    "loaders": hit.get("display_categories", [])[:3],
                    "summary": hit.get("description", ""),
                })
            return results

        if source == "curseforge":
            settings = read(DATA / "settings.json", {})
            local_cfg = read(ROOT / "config.local.json", {})
            key = os.getenv("CURSEFORGE_API_KEY") or settings.get("curseforge_key") or local_cfg.get("CURSEFORGE_API_KEY")
            if not key:
                return [{"id": "", "title": "CurseForge API key required", "author": "CurseForge", "icon": "", "downloads": 0, "loaders": [], "summary": "Add your key in Settings -> General & Integrations."}]
            class_map = {"mod": 6, "modpack": 4471, "datapack": 6945, "plugin": 5, "map": 17, "resourcepack": 12, "shader": 6552}
            data = get_json(
                "https://api.curseforge.com/v1/mods/search",
                headers={"x-api-key": key},
                params={"gameId": 432, "classId": class_map.get(category, 6), "searchFilter": q, "pageSize": 20},
            )
            results = []
            for hit in data.get("data", []):
                item_id = f"cf:{hit['id']}"
                self._search_cache[item_id] = {
                    "source": "curseforge",
                    "mod_id": hit["id"],
                    "category": category,
                }
                logo = (hit.get("logo") or {}).get("url", "")
                results.append({
                    "id": item_id,
                    "title": hit["name"],
                    "author": "CurseForge",
                    "icon": logo,
                    "downloads": hit.get("downloadCount", 0),
                    "loaders": [category],
                    "summary": hit.get("summary", ""),
                })
            return results

        return [{"id": "", "title": "Planet Minecraft", "author": "PMC", "icon": "", "downloads": 0, "loaders": [], "summary": "Use Modrinth or CurseForge for direct installs."}]

    def explore_install(self, item_id, instance_id):
        meta = self._search_cache.get(item_id)
        if not meta or not instance_id:
            return
        inst_game = INST / Path(instance_id).name / "minecraft"
        folder_map = {
            "mod": "mods",
            "modpack": "mods",
            "datapack": "datapacks",
            "plugin": "plugins",
            "map": "saves",
            "resourcepack": "resourcepacks",
            "shader": "shaderpacks",
        }
        target_dir = inst_game / folder_map.get(meta["category"], "mods")
        target_dir.mkdir(parents=True, exist_ok=True)
        if meta["source"] == "modrinth":
            versions = get_json(f"https://api.modrinth.com/v2/project/{meta['project_id']}/version")
            if not versions:
                raise RuntimeError("No downloadable files found")
            file_info = versions[0]["files"][0]
            dest = target_dir / file_info["filename"]
            download(file_info["url"], dest, file_info.get("hashes", {}).get("sha1"))
            if meta["category"] == "map" and dest.suffix.lower() == ".zip":
                extract_dir = target_dir / dest.stem
                extract_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(dest) as z:
                    z.extractall(extract_dir)
            self._status = f"Installed {file_info['filename']}"

    def servers(self, force_refresh=False):
        sponsored = []
        community = []
        settings = read(DATA / "settings.json", {})
        try:
            remote = get_json(DEFAULT_SERVERS_URL)
            if isinstance(remote, dict):
                sponsored = remote.get("sponsored") or []
                community = remote.get("community") or remote.get("servers") or []
        except requests.RequestException:
            pass

        feed_url = settings.get("community_servers_url")
        if not community and feed_url:
            try:
                feed = get_json(feed_url)
                community = feed if isinstance(feed, list) else (feed.get("community") or feed.get("servers") or [])
            except requests.RequestException:
                pass

        cache_file = CACHE / "cracked_servers.json"
        cached = read(cache_file, {})
        if not community:
            fresh = (not force_refresh) and cached.get("items") and (time.time() - cached.get("ts", 0)) < 900
            if fresh:
                community = cached["items"]
            else:
                scraped = _scrape_cracked_servers()
                if scraped:
                    write(cache_file, {"ts": int(time.time()), "items": scraped})
                    community = scraped
                elif cached.get("items"):
                    community = cached["items"]
        return {"sponsored": _attach_server_icons(sponsored), "community": _attach_server_icons(community)}

    def add_server(self, instance_id, name, ip):
        if not instance_id:
            return
        servers_txt = INST / Path(instance_id).name / "minecraft" / "servers.txt"
        servers_txt.parent.mkdir(parents=True, exist_ok=True)
        with open(servers_txt, "a", encoding="utf-8") as f:
            f.write(f"{name}: {ip}\n")
        self._status = f"Added {name} ({ip})"

    def upload_file(self, instance_id, folder, file_path):
        if not instance_id or not file_path:
            return
        src = Path(file_path)
        if not src.exists():
            return
        dest = INST / Path(instance_id).name / "minecraft" / Path(folder).name / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        if folder == "saves" and dest.suffix.lower() == ".zip":
            with zipfile.ZipFile(dest) as z:
                z.extractall(dest.parent / dest.stem)
        self._status = f"Imported {src.name} into {folder}"

    def inject_skin(self, instance_id, data_url, model):
        if not instance_id or "," not in data_url:
            return
        raw = base64.b64decode(data_url.split(",", 1)[1])
        skin_path = SKINS / f"{Path(instance_id).name}.png"
        skin_path.parent.mkdir(parents=True, exist_ok=True)
        skin_path.write_bytes(raw)
        pack_dir = INST / Path(instance_id).name / "minecraft" / "resourcepacks" / "GlaxistSkinOverride"
        textures_dir = pack_dir / "assets" / "minecraft" / "textures" / "entity"
        textures_dir.mkdir(parents=True, exist_ok=True)
        write(pack_dir / "pack.mcmeta", {"pack": {"pack_format": 15, "description": "Glaxist single-player skin override"}})
        target_name = "player_slim.png" if model == "slim" else "player_wide.png"
        shutil.copy2(skin_path, textures_dir / target_name)
        shutil.copy2(skin_path, textures_dir / "steve.png")
        self._status = f"Skin override written ({model})"

    def save_settings(self, cfg):
        current = read(DATA / "settings.json", {})
        clean = dict(cfg or {})
        clean.pop("update_url", None)
        current.update(clean)
        write(DATA / "settings.json", current)

    def save_theme(self, preset):
        write(THEMES / "active.json", preset or {})

    def check_update(self):
        try:
            remote = get_json(DEFAULT_UPDATE_URL)
            latest = str(remote.get("launcher_version", LAUNCHER_VERSION))
            if latest != LAUNCHER_VERSION:
                return f"Update available: v{latest}"
            return f"Up to date (v{LAUNCHER_VERSION})"
        except requests.RequestException:
            return "Update check offline"


if __name__ == "__main__":
    for d in (INST, CACHE, RUNTIMES, THEMES, SKINS, LOGOS):
        d.mkdir(parents=True, exist_ok=True)
    api = Api()
    win = webview.create_window("Glaxist", str(BUNDLE / "ui" / "index.html"), js_api=api, width=1220, height=780)
    api.attach_window(win)
    webview.start()
