import hashlib, json, os, re, shutil, subprocess, sys, threading, time, uuid, zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import requests, webview

FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable if FROZEN else __file__).resolve().parent
BUNDLE = Path(getattr(sys, "_MEIPASS", ROOT))
DATA = ROOT / "data"
CACHE, INST, RUNTIMES = DATA / "cache", DATA / "instances", DATA / "runtimes"
LIBS, ASSETS = CACHE / "libraries", CACHE / "assets"
MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
LOADERS = {"fabric": "https://meta.fabricmc.net/v2", "quilt": "https://meta.quiltmc.org/v3"}

def read(path, default=None):
    try: return json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError): return default

def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), "utf-8")

def get_json(url):
    r = requests.get(url, timeout=30); r.raise_for_status(); return r.json()

def digest(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()

def download(url, path, checksum=None, algo="sha1"):
    if path.exists() and (not checksum or digest(path, algo) == checksum): return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
    with requests.get(url, stream=True, timeout=60) as r, open(part, "wb") as f:
        r.raise_for_status()
        for chunk in r.iter_content(1 << 20): f.write(chunk)
    if checksum and digest(part, algo) != checksum:
        part.unlink(); raise RuntimeError(f"Checksum mismatch: {url}")
    os.replace(part, path)
    return path

def offline_uuid(name):
    return uuid.UUID(bytes=hashlib.md5(f"OfflinePlayer:{name}".encode()).digest(), version=3).hex

def manifest():
    cached = CACHE / "versions.json"
    try: write(cached, get_json(MANIFEST))
    except requests.RequestException:
        if not cached.exists(): raise
    return read(cached)

def vanilla(mc):
    entry = next(v for v in manifest()["versions"] if v["id"] == mc)
    return read(download(entry["url"], CACHE / "meta" / f"{mc}.json", entry["sha1"]))

def java(major):
    major = 17 if major == 16 else major
    home = RUNTIMES / str(major)
    found = next(home.glob("*/bin/javaw.exe"), None)
    if found: return found
    pkg = get_json(f"https://api.adoptium.net/v3/assets/latest/{major}/hotspot?os=windows&architecture=x64&image_type=jre")[0]["binary"]["package"]
    archive = download(pkg["link"], CACHE / pkg["name"], pkg["checksum"], "sha256")
    with zipfile.ZipFile(archive) as z: z.extractall(home)
    archive.unlink()
    return next(home.glob("*/bin/javaw.exe"))

def allowed(rules):
    if not rules: return True
    ok = False
    for rule in rules:
        os_rule = rule.get("os", {})
        if "features" in rule or os_rule.get("name", "windows") != "windows" or os_rule.get("arch") == "x86": continue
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
    with ThreadPoolExecutor(16) as pool: list(pool.map(fetch, index["objects"].items()))
    return info["id"]

def arguments(items, values):
    out = []
    for a in items:
        if isinstance(a, str): out.append(a)
        elif allowed(a.get("rules")):
            out += a["value"] if isinstance(a["value"], list) else [a["value"]]
    return [re.sub(r"\$\{(\w+)\}", lambda m: values.get(m[1], ""), a) for a in out]

def launch(folder, username):
    cfg = read(folder / "instance.json")
    mc, loader = cfg["version"], cfg["loader"]
    game, natives = folder / "minecraft", folder / "natives"
    game.mkdir(exist_ok=True); natives.mkdir(exist_ok=True)
    meta = vanilla(mc)
    entries, extra_jvm, extra_game, main = meta["libraries"], [], [], meta["mainClass"]
    if loader != "vanilla":
        base = f"{LOADERS[loader]}/versions/loader/{mc}"
        builds = get_json(base)
        if not builds: raise RuntimeError(f"{loader} does not support {mc}")
        build = next((b for b in builds if "-" not in b["loader"]["version"]), builds[0])["loader"]["version"]
        profile = get_json(f"{base}/{build}/profile/json")
        entries = entries + profile["libraries"]
        main = profile["mainClass"]
        extra_jvm = profile.get("arguments", {}).get("jvm", [])
        extra_game = profile.get("arguments", {}).get("game", [])
    client = meta["downloads"]["client"]
    cp = libraries(entries, natives)
    cp.append(str(download(client["url"], CACHE / "clients" / f"{mc}.jar", client["sha1"])))
    index = assets(meta, game)
    values = dict(auth_player_name=username, version_name=mc, game_directory=str(game),
        assets_root=str(ASSETS), game_assets=str(ASSETS / "virtual" / index), assets_index_name=index,
        auth_uuid=offline_uuid(username), auth_access_token="0", auth_session="0", user_type="legacy",
        user_properties="{}", version_type=meta["type"], natives_directory=str(natives),
        launcher_name="Glaxist", launcher_version="1.0.0", classpath=";".join(cp),
        classpath_separator=";", library_directory=str(LIBS))
    modern = meta.get("arguments")
    jvm = modern["jvm"] if modern else ["-Djava.library.path=${natives_directory}", "-cp", "${classpath}"]
    game_args = modern["game"] if modern else meta["minecraftArguments"].split()
    cmd = [str(java(meta.get("javaVersion", {}).get("majorVersion", 8))), f"-Xmx{cfg['ram']}M",
           *arguments(jvm + extra_jvm, values), main, *arguments(game_args + extra_game, values)]
    with open(folder / "launcher.log", "w", encoding="utf-8") as log:
        subprocess.Popen(cmd, cwd=game, stdout=log, stderr=subprocess.STDOUT)

def ms_post(url, **kw):
    r = requests.post(url, timeout=30, **kw)
    body = r.json()
    if not r.ok and body.get("error") != "authorization_pending":
        raise RuntimeError(body.get("error_description") or f"Sign-in failed ({r.status_code})")
    return body

def client_id():
    value = os.getenv("MS_CLIENT_ID") or read(ROOT / "config.local.json", {}).get("MS_CLIENT_ID")
    if not value: raise RuntimeError("Set MS_CLIENT_ID in config.local.json")
    return value

class Api:
    """Methods exposed to the UI."""
    def __init__(self):
        self._status, self._device = "Ready", None

    def state(self):
        items = [dict(read(p), id=p.parent.name) for p in INST.glob("*/instance.json")]
        return {"instances": items, "status": self._status,
                "owned": (DATA / "owner.json").exists(), "user": read(DATA / "user.json", "Glaxist")}

    def versions(self, query, kind):
        return [v["id"] for v in manifest()["versions"] if v["type"] == kind and query in v["id"]][:60]

    def create(self, name, version, loader):
        folder = INST / (re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or uuid.uuid4().hex[:8])
        if folder.exists(): raise RuntimeError("An instance with that name exists")
        write(folder / "instance.json", {"name": name or version, "version": version, "loader": loader, "ram": 4096})

    def sign_in_start(self):
        self._device = ms_post("https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode",
            data={"client_id": client_id(), "scope": "XboxLive.signin"})
        return self._device["message"]

    def sign_in_finish(self):
        token = ms_post("https://login.microsoftonline.com/consumers/oauth2/v2.0/token", data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id(), "device_code": self._device["device_code"]})
        if "access_token" not in token: raise RuntimeError("Finish signing in in your browser first")
        xbl = ms_post("https://user.auth.xboxlive.com/user/authenticate", json={"RelyingParty": "http://auth.xboxlive.com", "TokenType": "JWT",
            "Properties": {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com", "RpsTicket": "d=" + token["access_token"]}})
        xsts = ms_post("https://xsts.auth.xboxlive.com/xsts/authorize", json={"RelyingParty": "rp://api.minecraftservices.com/", "TokenType": "JWT",
            "Properties": {"SandboxId": "RETAIL", "UserTokens": [xbl["Token"]]}})
        mc = ms_post("https://api.minecraftservices.com/authentication/login_with_xbox",
            json={"identityToken": f"XBL3.0 x={xsts['DisplayClaims']['xui'][0]['uhs']};{xsts['Token']}"})
        r = requests.get("https://api.minecraftservices.com/minecraft/profile",
            headers={"Authorization": "Bearer " + mc["access_token"]}, timeout=30)
        if r.status_code != 200: raise RuntimeError("This account has no Minecraft: Java Edition profile")
        write(DATA / "owner.json", {"verified": int(time.time())})

    def play(self, iid, username):
        if not (DATA / "owner.json").exists(): raise RuntimeError("Verify game ownership first")
        if not re.fullmatch(r"\w{3,16}", username, re.ASCII): raise RuntimeError("Username: 3-16 letters, digits or _")
        write(DATA / "user.json", username)
        def work():
            try:
                self._status = "Downloading and starting..."
                launch(INST / Path(iid).name, username)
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

if __name__ == "__main__":
    INST.mkdir(parents=True, exist_ok=True)
    webview.create_window("Glaxist", str(BUNDLE / "ui" / "index.html"), js_api=Api(), width=1000, height=680)
    webview.start()
