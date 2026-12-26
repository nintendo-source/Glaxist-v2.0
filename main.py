import base64, hashlib, html, json, os, re, shutil, struct, subprocess, sys, threading, time, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import requests, webview

FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable if FROZEN else __file__).resolve().parent
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))
DATA = ROOT / "data"
CACHE, INST, RUNTIMES = DATA / "cache", DATA / "instances", DATA / "runtimes"
THEMES, SKINS = DATA / "themes", DATA / "skins"
LIBS, ASSETS = CACHE / "libraries", CACHE / "assets"
MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
LOADERS = {"fabric": "https://meta.fabricmc.net/v2", "quilt": "https://meta.quiltmc.org/v3"}
DEFAULT_SERVERS_URL = "https://nintendo-source.github.io/Glaxist-v2.0/servers.json"
DEFAULT_UPDATE_URL = "https://nintendo-source.github.io/Glaxist-v2.0/manifest.json"
DISCORD_INVITE = "https://discord.gg/mNYXEav4GQ"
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

def _file_to_data_url(path):
    p = Path(path)
    if not p.exists():
        return ""
    ext = p.suffix.lstrip(".").lower() or "png"
    mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
    return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")

def _avatar_data_url():
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = DATA / f"avatar.{ext}"
        if p.exists():
            return _file_to_data_url(p)
    return ""

def _instance_icon_url(folder):
    for ext in ("png", "jpg", "jpeg", "webp"):
        p = folder / f"icon.{ext}"
        if p.exists():
            return _file_to_data_url(p)
    return ""

def _write_servers_dat(dat_path, entries):
    # Minimal uncompressed Minecraft servers.dat NBT writer so servers show in multiplayer.
    def nbt_str(s):
        b = s.encode("utf-8")
        return struct.pack(">H", len(b)) + b

    def nbt_tag(tag_type, name, payload):
        return bytes([tag_type]) + nbt_str(name) + payload

    server_compounds = bytearray()
    for entry in entries:
        fields = bytearray()
        fields += nbt_tag(8, "name", nbt_str(str(entry.get("name", "Server"))[:64]))
        fields += nbt_tag(8, "ip", nbt_str(str(entry.get("ip", ""))[:128]))
        fields += nbt_tag(1, "acceptTextures", bytes([1]))
        server_compounds += bytes(fields) + bytes([0])

    list_payload = bytes([10]) + struct.pack(">I", len(entries)) + bytes(server_compounds)
    root_payload = bytes([9]) + nbt_str("servers") + list_payload + bytes([0])
    dat_path.parent.mkdir(parents=True, exist_ok=True)
    dat_path.write_bytes(bytes([10]) + nbt_str("") + root_payload)

def _read_servers_txt(txt_path):
    rows = []
    if not txt_path.exists():
        return rows
    for line in txt_path.read_text("utf-8", "replace").splitlines():
        if ":" in line:
            name, ip = line.split(":", 1)
            rows.append({"name": name.strip(), "ip": ip.strip()})
    return rows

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
    extra_jvm_user = [x for x in (cfg.get("jvm_args") or "").split() if x]
    cmd = [
        str(java(meta.get("javaVersion", {}).get("majorVersion", 8))),
        f"-Xmx{ram}M",
        *extra_jvm_user,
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

            img_match = re.search(r'<img[^>]+src=["\']([^"\']+(?:png|jpg|jpeg|webp)[^"\']*)["\']', block, re.I)
            icon = html.unescape(img_match.group(1)) if img_match else ""
            if icon.startswith("//"):
                icon = "https:" + icon
            elif icon.startswith("/"):
                icon = ""

            players_match = re.search(r"\b(\d{1,5})\s*/\s*(\d{1,5})\b", text)
            players = f"{players_match.group(1)}/{players_match.group(2)}" if players_match else ""
            ver_match = re.search(r"\b(26\.\d+(?:\.\d+)?|1\.\d{1,2}(?:\.\d+)?)\b", text)
            version = ver_match.group(1) if ver_match else ""
            before_ip = text.split(ip, 1)[0] if ip in text else text
            name = re.sub(r"^[#*\d\.\-\s|]+", "", before_ip).strip(" -|•")[:44] or ip
            servers.append({
                "name": name,
                "ip": ip,
                "icon": icon,
                "mode": f"Cracked · {source_name}",
                "version": version,
                "players": players,
            })
            if len(servers) >= limit:
                return servers
    return servers

class Api:
    """Methods exposed to the UI."""
    def __init__(self):
        self._status = "Ready"
        self._search_cache = {}

    def state(self):
        items = []
        for p in INST.glob("*/instance.json"):
            folder = p.parent
            cfg = dict(read(p, {}), id=folder.name)
            cfg["icon"] = _instance_icon_url(folder)
            items.append(cfg)
        settings = read(DATA / "settings.json", {"ram_mb": 4096})
        settings.pop("update_url", None)
        return {
            "instances": items,
            "status": self._status,
            "user": read(DATA / "user.json", "Glaxist"),
            "avatar": _avatar_data_url(),
            "settings": settings,
            "version": LAUNCHER_VERSION,
            "discord_url": DISCORD_INVITE,
        }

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

    def set_instance_icon(self, iid, data_url):
        if not iid or not data_url or "," not in data_url:
            return ""
        folder = INST / Path(iid).name
        if not folder.exists():
            return ""
        header, b64 = data_url.split(",", 1)
        ext = "jpg" if ("jpeg" in header or "jpg" in header) else ("webp" if "webp" in header else "png")
        for old in folder.glob("icon.*"):
            old.unlink(missing_ok=True)
        target = folder / f"icon.{ext}"
        target.write_bytes(base64.b64decode(b64))
        self._status = "Instance logo updated"
        return _instance_icon_url(folder)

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
            "jvm_args": "",
        })

    def save_instance_config(self, iid, patch):
        folder = INST / Path(iid).name
        cfg_path = folder / "instance.json"
        cfg = read(cfg_path, {})
        for k in ("name", "loader", "ram", "jvm_args"):
            if k in (patch or {}):
                cfg[k] = patch[k]
        cfg["ram"] = int(cfg.get("ram") or 4096)
        write(cfg_path, cfg)
        self._status = f"Saved {cfg.get('name', iid)}"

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

    def instance_items(self, iid, kind):
        game = INST / Path(iid).name / "minecraft"
        if kind == "mods":
            d = game / "mods"
            d.mkdir(parents=True, exist_ok=True)
            return [{"name": p.name, "enabled": not p.name.endswith(".disabled")}
                    for p in sorted(d.iterdir()) if p.name.endswith((".jar", ".jar.disabled"))]
        if kind == "resourcepacks":
            d = game / "resourcepacks"
            d.mkdir(parents=True, exist_ok=True)
            return [{"name": p.name, "enabled": not p.name.endswith(".disabled")}
                    for p in sorted(d.iterdir()) if p.is_dir() or p.suffix in (".zip", ".disabled")]
        if kind == "shaderpacks":
            d = game / "shaderpacks"
            d.mkdir(parents=True, exist_ok=True)
            return [{"name": p.name, "enabled": not p.name.endswith(".disabled")}
                    for p in sorted(d.iterdir()) if p.suffix in (".zip", ".disabled")]
        if kind == "saves":
            d = game / "saves"
            d.mkdir(parents=True, exist_ok=True)
            return [{"name": p.name, "enabled": not p.name.endswith(".disabled")}
                    for p in sorted(d.iterdir()) if p.is_dir()]
        return []

    def toggle_instance_item(self, iid, kind, name):
        game = INST / Path(iid).name / "minecraft"
        folder_map = {"mods": "mods", "resourcepacks": "resourcepacks", "shaderpacks": "shaderpacks", "saves": "saves"}
        p = game / folder_map.get(kind, "mods") / Path(name).name
        if not p.exists():
            return
        if p.name.endswith(".disabled"):
            p.rename(p.with_name(p.name[:-9]))
        else:
            p.rename(p.with_name(p.name + ".disabled"))

    def delete_instance_mod(self, iid, name):
        p = INST / Path(iid).name / "minecraft" / "mods" / Path(name).name
        if p.exists():
            p.unlink()
            self._status = f"Removed {p.name}"

    def mods(self, iid):
        return [x["name"] for x in self.instance_items(iid, "mods")]

    def toggle(self, iid, mod):
        self.toggle_instance_item(iid, "mods", mod)

    def open_folder(self, iid):
        os.startfile(INST / Path(iid).name)

    def log(self, iid):
        p = INST / Path(iid).name / "launcher.log"
        return p.read_text("utf-8", "replace")[-8000:] if p.exists() else "No log yet"

    def explore_search(self, source, category, query, index="relevance", game_version="", loader=""):
        q = (query or "").strip()
        if source == "modrinth":
            facet_groups = []
            if category:
                facet_groups.append([f"project_type:{category}"])
            if game_version:
                facet_groups.append([f"versions:{game_version}"])
            if loader and category in ("mod", "modpack"):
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
                self._search_cache[item_id] = {"source": "modrinth", "project_id": hit["project_id"], "category": category}
                results.append({
                    "id": item_id,
                    "title":
