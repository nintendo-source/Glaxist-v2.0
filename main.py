import base64, hashlib, json, os, re, shutil, subprocess, sys, threading, time, uuid, zipfile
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
LAUNCHER_VERSION = "2.0.0"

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
    r = requests.get(url, headers=headers or {}, params=params or {}, timeout=30)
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
        # Uses pre-installed loader profile JSON inside the instance if present; otherwise falls back to vanilla.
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

class Api:
    """Methods exposed to the UI."""
    def __init__(self):
        self._status = "Ready"
        self._search_cache = {}

    def state(self):
        items = [dict(read(p, {}), id=p.parent.name) for p in INST.glob("*/instance.json")]
        settings = read(DATA / "settings.json", {"ram_mb": 4096, "update_url": DEFAULT_UPDATE_URL})
        return {
            "instances": items,
            "status": self._status,
            "user": read(DATA / "user.json", "Glaxist"),
            "settings": settings,
        }

    def offline_uuid(self, username):
        clean = (username or "Glaxist").strip() or "Glaxist"
        return offline_uuid_hex(clean)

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
        d = INST / Path(iid).name / "minecraft" / "mods"
        d.mkdir(parents=True, exist_ok=True)
        return sorted(p.name for p in d.iterdir() if p.name.endswith((".jar", ".jar.disabled")))

    def toggle(self, iid, mod):
        p = INST / Path(iid).name / "minecraft" / "mods" / Path(mod).name
        p.rename(p.with_name(p.name[:-9] if p.name.endswith(".disabled") else p.name + ".disabled"))

    def open_folder(self, iid):
        os.startfile(INST / Path(iid).name)

    def log(self, iid):
        p = INST / Path(iid).name / "launcher.log"
        return p.read_text("utf-8", "replace")[-8000:] if p.exists() else "No log yet"

    def explore_search(self, source, category, query):
        q = (query or "").strip()
        if source == "modrinth":
            facets = [f'["project_type:{category}"]']
            data = get_json("https://api.modrinth.com/v2/search", params={"query": q, "facets": json.dumps(facets), "limit": 24})
            results = []
            for hit in data.get("hits", []):
                item_id = f"mr:{hit['project_id']}"
                self._search_cache[item_id] = {"source": "modrinth", "project_id": hit["project_id"], "category": category}
                results.append({"id": item_id, "title": hit["title"], "summary": hit.get("description", "")})
            return results
        if source == "curseforge":
            settings = read(DATA / "settings.json", {})
            local_cfg = read(ROOT / "config.local.json", {})
            key = os.getenv("CURSEFORGE_API_KEY") or settings.get("curseforge_key") or local_cfg.get("CURSEFORGE_API_KEY")
            if not key:
                return [{"id": "", "title": "CurseForge API key required", "summary": "Add your key in Settings -> General & Integrations."}]
            class_map = {"mod": 6, "modpack": 4471, "datapack": 6945, "plugin": 5, "map": 17, "resourcepack": 12, "shader": 6552}
            data = get_json(
                "https://api.curseforge.com/v1/mods/search",
                headers={"x-api-key": key},
                params={"gameId": 432, "classId": class_map.get(category, 6), "searchFilter": q, "pageSize": 20},
            )
            results = []
            for hit in data.get("data", []):
                item_id = f"cf:{hit['id']}"
                self._search_cache[item_id] = {"source": "curseforge", "mod_id": hit["id"], "category": category}
                results.append({"id": item_id, "title": hit["name"], "summary": hit.get("summary", "")})
            return results
        return [{"id": "", "title": "Planet Minecraft", "summary": "Open planetminecraft.com in your browser or use Modrinth/CurseForge for direct installs."}]

    def explore_install(self, item_id, instance_id):
        meta = self._search_cache.get(item_id)
        if not meta or not instance_id:
            return
        inst_game = INST / Path(instance_id).name / "minecraft"
        folder_map = {"mod": "mods", "modpack": "mods", "datapack": "datapacks", "plugin": "plugins", "map": "saves", "resourcepack": "resourcepacks", "shader": "shaderpacks"}
        target_dir = inst_game / folder_map.get(meta["category"], "mods")
        target_dir.mkdir(parents=True, exist_ok=True)
        if meta["source"] == "modrinth":
            versions = get_json(f"https://api.modrinth.com/v2/project/{meta['project_id']}/version")
            if not versions:
                raise RuntimeError("No downloadable files found")
            file_info = versions[0]["files"][0]
            download(file_info["url"], target_dir / file_info["filename"], file_info.get("hashes", {}).get("sha1"))
            self._status = f"Installed {file_info['filename']}"

    def servers(self):
        settings = read(DATA / "settings.json", {})
        url = settings.get("servers_url") or DEFAULT_SERVERS_URL
        try:
            return get_json(url)
        except requests.RequestException:
            return {"sponsored": [], "community": []}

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
        self._status = f"Imported {src.name} into {folder}"

    def inject_skin(self, instance_id, data_url, model):
        if not instance_id or "," not in data_url:
            return
        raw = base64.b64decode(data_url.split(",", 1)[1])
        skin_path = SKINS / f"{Path(instance_id).name}.png"
        skin_path.parent.mkdir(parents=True, exist_ok=True)
        skin_path.write_bytes(raw)
        # Creates a local single-player skin override resource pack inside the instance.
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
        current.update(cfg or {})
        write(DATA / "settings.json", current)

    def save_theme(self, preset):
        write(THEMES / "active.json", preset or {})

    def check_update(self, url):
        target = url or DEFAULT_UPDATE_URL
        try:
            remote = get_json(target)
            latest = str(remote.get("launcher_version", LAUNCHER_VERSION))
            if latest != LAUNCHER_VERSION:
                return f"Update available: v{latest}"
            return f"Up to date (v{LAUNCHER_VERSION})"
        except requests.RequestException:
            return "Update check offline"

if __name__ == "__main__":
    for d in (INST, CACHE, RUNTIMES, THEMES, SKINS):
        d.mkdir(parents=True, exist_ok=True)
    webview.create_window("Glaxist", str(BUNDLE / "ui" / "index.html"), js_api=Api(), width=1120, height=740)
    webview.start()
