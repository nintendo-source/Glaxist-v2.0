import base64
import hashlib
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
import zipfile
from pathlib import Path

import minecraft_launcher_lib
import webview


def get_base_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def get_data_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "GlaxistApp"
    return Path(__file__).resolve().parent / "data"


BASE_DIR = get_base_dir()
DATA_DIR = get_data_dir()
INSTANCES_DIR = DATA_DIR / "instances"
ICONS_DIR = DATA_DIR / "icons"
RUNTIMES_DIR = DATA_DIR / "runtimes"
WEBVIEW_DIR = DATA_DIR / "webview"
CONFIG_FILE = DATA_DIR / "launcher.json"
UI_FILE = BASE_DIR / "ui" / "index.html"

DISCORD_URL = "https://discord.gg/v4hBkPauQ2"
SERVERS_JSON_URL = "https://raw.githubusercontent.com/nintendo-source/Glaxist-v2.0/main/docs/servers.json"

DEFAULT_CONFIG = {
    "user": "Glaxist",
    "avatar": "",
    "ram_mb": 4096,
    "theme": {},
    "instances": [],
    "cracked_servers": [],
}


def offline_uuid_from_name(username: str) -> str:
    raw = f"OfflinePlayer:{username}".encode("utf-8")
    digest = hashlib.md5(raw).hexdigest()
    return str(uuid.UUID(digest))


def target_java_major(version_str: str) -> int:
    if version_str:
        parts = version_str.split(".")
        try:
            first = int(parts[0])
            if first >= 26:
                return 25
            if first == 1 and len(parts) >= 2:
                minor = int(parts[1])
                patch = int(parts[2]) if len(parts[2]) >= 3 and parts[2].isdigit() else 0
                if minor < 20 or (minor == 20 and patch < 5):
                    return 17
        except ValueError:
            pass
    return 21


def _find_javaw(base_dir: Path) -> str | None:
    if not base_dir.exists():
        return None
    for root, _, files in os.walk(base_dir):
        if "javaw.exe" in files:
            return str(Path(root) / "javaw.exe")
    return None


def get_or_install_java(version_str: str, log_fn=None) -> str:
    major = target_java_major(version_str)
    install_dir = RUNTIMES_DIR / f"java-{major}"

    existing = _find_javaw(install_dir)
    if existing:
        return existing

    appdata = os.environ.get("APPDATA", "")
    modrinth_java = Path(appdata) / "ModrinthApp" / "meta" / "java_versions"
    if modrinth_java.exists():
        for root, _, files in os.walk(modrinth_java):
            if "javaw.exe" in files:
                low = root.lower()
                if f"zulu{major}" in low or f"jre{major}" in low or f"java-{major}" in low:
                    return str(Path(root) / "javaw.exe")

    RUNTIMES_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = RUNTIMES_DIR / f"temurin-{major}.zip"
    api_url = (
        f"https://api.adoptium.net/v3/binary/latest/{major}/ga/"
        f"windows/x64/jre/hotspot/normal/eclipse"
    )
    if log_fn:
        log_fn(f"Downloading Java {major} runtime from Adoptium...")

    req = urllib.request.Request(api_url, headers={"User-Agent": "Glaxist-Launcher/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, zip_path.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                out.write(chunk)

        if install_dir.exists():
            shutil.rmtree(install_dir, ignore_errors=True)
        install_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(install_dir)
    finally:
        zip_path.unlink(missing_ok=True)

    found = _find_javaw(install_dir)
    if not found:
        raise RuntimeError(f"Java {major} extracted, but javaw.exe was not found.")
    return found


def fetch_json(url: str, timeout: int = 15):
    req = urllib.request.Request(url, headers={"User-Agent": "Glaxist-Launcher/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def path_to_data_url(path_str: str, max_bytes: int = 25 * 1024 * 1024) -> str:
    if not path_str:
        return ""
    if path_str.startswith(("data:", "blob:", "http://", "https://")):
        return path_str
    p = Path(path_str)
    if not p.exists() or not p.is_file():
        return ""
    if p.stat().st_size > max_bytes:
        return ""
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode("ascii")


class LauncherApi:
    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        INSTANCES_DIR.mkdir(parents=True, exist_ok=True)
        ICONS_DIR.mkdir(parents=True, exist_ok=True)
        RUNTIMES_DIR.mkdir(parents=True, exist_ok=True)
        WEBVIEW_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()   # <-- MOVED HERE (above _load_config)
        self.config = self._load_config()
        self.status = "Offline ready"
        self.active_log_instance = ""
        self._versions_cache = None

    def _load_config(self) -> dict:
        if not CONFIG_FILE.exists():
            self._save_config(dict(DEFAULT_CONFIG))
            return dict(DEFAULT_CONFIG)
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            return merged
        except Exception:
            return dict(DEFAULT_CONFIG)

    def _save_config(self, cfg: dict | None = None):
        target = cfg if cfg is not None else self.config
        with self._lock:
            CONFIG_FILE.write_text(json.dumps(target, indent=2), encoding="utf-8")

    def _append_log(self, instance_id: str, line: str):
        inst_dir = INSTANCES_DIR / instance_id
        inst_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%H:%M:%S")
        msg = f"[{stamp}] {line}\n"
        with self._lock:
            with (inst_dir / "launcher.log").open("a", encoding="utf-8") as f:
                f.write(msg)
            with (DATA_DIR / "launcher_debug.log").open("a", encoding="utf-8") as f:
                f.write(f"[{instance_id}] {msg}")

    def _mc_dir(self, instance_id: str) -> Path:
        mc = INSTANCES_DIR / instance_id / "minecraft"
        for sub in ("mods", "resourcepacks", "shaderpacks", "datapacks", "saves"):
            (mc / sub).mkdir(parents=True, exist_ok=True)
        return mc

    def _save_data_or_path(self, src: str, dest_base: Path, filename_hint: str = "") -> str:
        if not src:
            return ""
        if src.startswith("data:"):
            header, b64 = src.split(",", 1)
            ext = ".bin"
            for k, v in (
                ("png", ".png"),
                ("jpeg", ".jpg"),
                ("jpg", ".jpg"),
                ("webp", ".webp"),
                ("gif", ".gif"),
                ("mp4", ".mp4"),
                ("webm", ".webm"),
                ("ogg", ".ogg"),
                ("mpeg", ".mp3"),
                ("mp3", ".mp3"),
                ("wav", ".wav"),
                ("woff2", ".woff2"),
                ("ttf", ".ttf"),
                ("otf", ".otf"),
                ("zip", ".zip"),
                ("java-archive", ".jar"),
            ):
                if k in header.lower():
                    ext = v
                    break
            if filename_hint and "." in filename_hint:
                out = dest_base.parent / Path(filename_hint).name
            else:
                out = dest_base.with_suffix(ext)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(base64.b64decode(b64))
            return str(out)
        p = Path(src)
        if p.exists() and p.is_file():
            out = dest_base.parent / p.name if filename_hint else dest_base.with_suffix(p.suffix or ".png")
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)
            return str(out)
        return src

    def state(self) -> dict:
        instances = []
        for inst in self.config.get("instances", []):
            mc = self._mc_dir(inst["id"])
            item = dict(inst)
            item["dir"] = str(mc)
            logo_raw = item.get("logo", "")
            item["logo"] = path_to_data_url(logo_raw) or logo_raw
            instances.append(item)

        theme = dict(self.config.get("theme") or {})
        if theme.get("bgUrl") and not str(theme["bgUrl"]).startswith(("http://", "https://", "data:")):
            theme["bgUrl"] = path_to_data_url(theme["bgUrl"]) or theme["bgUrl"]

        avatar_raw = self.config.get("avatar", "")
        avatar_url = path_to_data_url(avatar_raw) or avatar_raw
        return {
            "discord_url": DISCORD_URL,
            "user": self.config.get("user", "Glaxist"),
            "avatar": avatar_url,
            "status": self.status,
            "active_log_instance": self.active_log_instance,
            "settings": {"ram_mb": self.config.get("ram_mb", 4096)},
            "theme": theme,
            "instances": instances,
            "cracked_servers": self.config.get("cracked_servers", []),
        }

    def offline_uuid(self, username: str) -> str:
        return offline_uuid_from_name((username or "Glaxist").strip() or "Glaxist")

    def open_discord(self):
        webbrowser.open(DISCORD_URL)

    def pick_file(self, mode: str = "image"):
        filters_by_mode = {
            "image": ["Image & Video (*.png;*.jpg;*.jpeg;*.webp;*.gif;*.mp4;*.webm)", "All files (*.*)"],
            "font": ["Fonts (*.ttf;*.otf;*.woff2)", "All files (*.*)"],
            "audio": ["Audio (*.mp3;*.wav;*.ogg)", "All files (*.*)"],
            "mc_asset": ["Minecraft Assets (*.jar;*.zip;*.mrpack;*.png)", "All files (*.*)"],
        }
        ft = filters_by_mode.get(mode, ["All files (*.*)"])
        if not webview.windows:
            return None
        try:
            paths = webview.windows[0].create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=ft,
            )
        except Exception as exc:
            self._append_log("picker", f"create_file_dialog failed ({mode}): {exc}")
            return None
        if not paths:
            return None
        picked = paths[0] if isinstance(paths, (list, tuple)) else paths
        p = Path(picked)
        if not p.exists():
            return None
        payload = {"path": str(p), "name": p.name}
        data_url = path_to_data_url(str(p))
        if data_url:
            payload["data_url"] = data_url
        return payload

    def set_avatar(self, src: str) -> str:
        saved = self._save_data_or_path(src, ICONS_DIR / "avatar")
        self.config["avatar"] = saved
        self._save_config()
        return path_to_data_url(saved) or saved

    def clear_avatar(self):
        self.config["avatar"] = ""
        self._save_config()

    def save_settings(self, cfg: dict):
        if isinstance(cfg, dict) and "ram_mb" in cfg:
            self.config["ram_mb"] = max(1024, int(cfg["ram_mb"]))
            self._save_config()

    def save_theme(self, preset: dict):
        if not isinstance(preset, dict):
            return
        merged = dict(self.config.get("theme") or {})
        merged.update(preset)
        bg_src = merged.get("bgDataUrl") or merged.get("bgUrl")
        if bg_src and str(bg_src).startswith("data:"):
            saved_bg = self._save_data_or_path(bg_src, DATA_DIR / "theme_bg")
            merged["bgUrl"] = saved_bg
        merged.pop("bgDataUrl", None)
        self.config["theme"] = merged
        self._save_config()

    def versions(self, query: str = "", kind: str = "release") -> list[str]:
        try:
            if self._versions_cache is None:
                self._versions_cache = minecraft_launcher_lib.utils.get_version_list()
            q = (query or "").strip().lower()
            out = []
            for v in self._versions_cache:
                if kind and v.get("type") != kind:
                    continue
                vid = v.get("id", "")
                if not q or q in vid.lower():
                    out.append(vid)
            return out[:80]
        except Exception:
            return ["1.21.11", "1.21.4", "1.20.1"]

    def create(self, name: str, version: str, loader: str = "vanilla") -> dict:
        clean_name = (name or f"Instance-{version}").strip()
        slug = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in clean_name).strip("_") or f"inst_{int(time.time())}"
        inst_id = slug
        existing_ids = {i["id"] for i in self.config.get("instances", [])}
        if inst_id in existing_ids:
            inst_id = f"{slug}_{int(time.time()) % 10000}"

        inst = {
            "id": inst_id,
            "name": clean_name,
            "version": version or "1.21.11",
            "loader": loader or "vanilla",
            "ram": int(self.config.get("ram_mb", 4096)),
            "logo": "",
        }
        self._mc_dir(inst_id)
        self.config.setdefault("instances", []).append(inst)
        self._save_config()
        return inst

    def set_instance_logo(self, instance_id: str, src: str) -> str:
        saved = self._save_data_or_path(src, ICONS_DIR / f"inst_{instance_id}")
        for inst in self.config.get("instances", []):
            if inst["id"] == instance_id:
                inst["logo"] = saved
        self._save_config()
        return path_to_data_url(saved) or saved

    def open_folder(self, instance_id: str):
        mc = self._mc_dir(instance_id)
        if sys.platform == "win32":
            os.startfile(str(mc))

    def update_instance_settings(self, instance_id: str, ram_mb: int, loader: str):
        for inst in self.config.get("instances", []):
            if inst["id"] == instance_id:
                inst["ram"] = max(1024, int(ram_mb))
                inst["loader"] = loader
        self._save_config()

    def instance_contents(self, instance_id: str) -> dict:
        mc = self._mc_dir(instance_id)
        result = {}
        for bucket in ("mods", "resourcepacks", "shaderpacks", "datapacks", "saves"):
            folder = mc / bucket
            rows = []
            for p in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
                enabled = not p.name.endswith(".disabled")
                label = p.name[:-9] if p.name.endswith(".disabled") else p.name
                rows.append({"name": p.name, "label": label, "enabled": enabled})
            result[bucket] = rows
        return result

    def toggle_item(self, instance_id: str, bucket: str, filename: str):
        folder = self._mc_dir(instance_id) / bucket
        src = folder / filename
        if not src.exists():
            return
        if filename.endswith(".disabled"):
            src.rename(folder / filename[:-9])
        else:
            src.rename(folder / f"{filename}.disabled")

    def delete_item(self, instance_id: str, bucket: str, filename: str):
        target = self._mc_dir(instance_id) / bucket / filename
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink()

    def upload_file(self, instance_id: str, bucket: str, src_path: str, filename: str = ""):
        if not instance_id or not src_path:
            return
        bucket = bucket if bucket in ("mods", "resourcepacks", "shaderpacks", "datapacks", "saves") else "mods"
        mc = self._mc_dir(instance_id) / bucket
        if src_path.startswith("data:"):
            safe_name = Path(filename or f"upload_{int(time.time())}.jar").name
            saved = self._save_data_or_path(src_path, mc / safe_name, filename_hint=safe_name)
            self._append_log(instance_id, f"Uploaded {Path(saved).name} -> {bucket}")
            return
        src = Path(src_path)
        if not src.exists():
            return
        dest = mc / src.name
        shutil.copy2(src, dest)
        self._append_log(instance_id, f"Copied {src.name} -> {bucket}")

    def log(self, instance_id: str) -> str:
        if not instance_id:
            return "Select an instance to view logs."
        mc = self._mc_dir(instance_id)
        latest = mc / "logs" / "latest.log"
        launcher_log = INSTANCES_DIR / instance_id / "launcher.log"
        parts = []
        if launcher_log.exists():
            parts.append("=== Launcher Log ===\n" + launcher_log.read_text(encoding="utf-8", errors="replace")[-16000:])
        if latest.exists():
            parts.append("=== Minecraft latest.log ===\n" + latest.read_text(encoding="utf-8", errors="replace")[-16000:])
        return "\n\n".join(parts) if parts else "No log yet."

    def explore_search(self, source: str, category: str, query: str, sort: str, version: str, loader: str) -> list[dict]:
        facets = [[f"project_type:{category or 'mod'}"]]
        if version:
            facets.append([f"versions:{version}"])
        if loader:
            facets.append([f"categories:{loader}"])
        params = {
            "query": query or "",
            "facets": json.dumps(facets),
            "index": sort or "relevance",
            "limit": "20",
        }
        url = "https://api.modrinth.com/v2/search?" + urllib.parse.urlencode(params)
        data = fetch_json(url, timeout=15)
        items = []
        for hit in data.get("hits", []):
            items.append({
                "id": hit.get("project_id") or hit.get("slug"),
                "title": hit.get("title", "Project"),
                "author": hit.get("author", "Modrinth"),
                "summary": hit.get("description", ""),
                "icon": hit.get("icon_url", ""),
                "downloads": hit.get("downloads", 0),
                "loaders": hit.get("categories", [])[:4],
            })
        return items

    def explore_install(self, project_id: str, instance_id: str):
        inst = next((i for i in self.config.get("instances", []) if i["id"] == instance_id), None)
        if not inst:
            raise RuntimeError("Select an instance first.")
        versions = fetch_json(f"https://api.modrinth.com/v2/project/{urllib.parse.quote(project_id)}/version", timeout=15)
        if not versions:
            raise RuntimeError("No downloadable versions found.")
        chosen = versions[0]
        for v in versions:
            if inst["version"] in v.get("game_versions", []):
                if inst["loader"] == "vanilla" or inst["loader"] in v.get("loaders", []):
                    chosen = v
                    break
        files = chosen.get("files", [])
        if not files:
            raise RuntimeError("Version has no files.")
        finfo = files[0]
        ptype = chosen.get("project_type") or "mod"
        bucket = (
            "shaderpacks" if ptype == "shader"
            else "resourcepacks" if ptype == "resourcepack"
            else "datapacks" if ptype == "datapack"
            else "mods"
        )
        dest = self._mc_dir(instance_id) / bucket / finfo["filename"]
        req = urllib.request.Request(finfo["url"], headers={"User-Agent": "Glaxist-Launcher/2.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            dest.write_bytes(resp.read())
        self._append_log(instance_id, f"Installed Modrinth {finfo['filename']} -> {bucket}")

    def servers(self, force_refresh: bool = False) -> dict:
        try:
            data = fetch_json(SERVERS_JSON_URL + (f"?t={int(time.time())}" if force_refresh else ""), timeout=12)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return {"sponsored": [], "community": [], "has_more": False}

    def add_server(self, instance_id: str, name: str, ip: str):
        entry = {"name": name or ip, "ip": ip, "mode": "Cracked / Offline"}
        servers = self.config.setdefault("cracked_servers", [])
        if not any(s.get("ip") == ip for s in servers):
            servers.append(entry)
            self._save_config()
        if instance_id:
            self._append_log(instance_id, f"Saved cracked server {name} ({ip})")

    def inject_skin(self, instance_id: str, src: str, model: str = "classic"):
        if not instance_id:
            return
        mc = self._mc_dir(instance_id)
        saved = self._save_data_or_path(src, mc / "glaxist_skin.png", filename_hint="glaxist_skin.png")
        meta = {"path": saved, "model": model or "classic", "updated_at": int(time.time())}
        (mc / "glaxist_skin.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        self._append_log(instance_id, f"Saved offline skin ({model}) -> {saved}")

    def check_update(self) -> str:
        return "Glaxist v2.0 is up to date."

    def play(self, instance_id: str, username: str = "Glaxist"):
        inst = next((i for i in self.config.get("instances", []) if i["id"] == instance_id), None)
        if not inst:
            self.status = "Instance not found."
            return
        self.config["user"] = (username or "Glaxist").strip() or "Glaxist"
        self._save_config()
        self.active_log_instance = instance_id

        def worker():
            mc_dir = self._mc_dir(instance_id)
            version_str = inst.get("version", "1.21.11")
            loader = (inst.get("loader") or "vanilla").lower()
            ram_mb = int(inst.get("ram") or self.config.get("ram_mb") or 4096)

            self.status = f"Installing {version_str} ({loader})..."
            self._append_log(instance_id, f"Starting install for {version_str} [{loader}] (Offline/Cracked)")

            callback = {
                "setStatus": lambda text: (setattr(self, "status", text), self._append_log(instance_id, text)),
                "setProgress": lambda value: None,
                "setMax": lambda value: None,
            }

            try:
                minecraft_launcher_lib.install.install_minecraft_version(version_str, str(mc_dir), callback=callback)
                launch_version = version_str

                if loader == "fabric":
                    self._append_log(instance_id, f"Resolving Fabric loader for {version_str}...")
                    fabric_versions = minecraft_launcher_lib.fabric.get_all_loader_versions()
                    if not fabric_versions:
                        raise RuntimeError("No Fabric loader versions returned by Fabric Meta.")
                    loader_ver = fabric_versions[0]["version"]
                    minecraft_launcher_lib.fabric.install_fabric(version_str, str(mc_dir), loader_version=loader_ver, callback=callback)
                    launch_version = f"fabric-loader-{loader_ver}-{version_str}"

                elif loader == "quilt":
                    quilt_versions = minecraft_launcher_lib.quilt.get_all_loader_versions()
                    loader_ver = quilt_versions[0]["version"]
                    minecraft_launcher_lib.quilt.install_quilt(version_str, str(mc_dir), loader_version=loader_ver, callback=callback)
                    launch_version = f"quilt-loader-{loader_ver}-{version_str}"

                major = target_java_major(version_str)
                self.status = f"Checking Java {major}..."
                java_exe = get_or_install_java(
                    version_str,
                    log_fn=lambda msg: (setattr(self, "status", msg), self._append_log(instance_id, msg)),
                )
                self._append_log(instance_id, f"Using Java: {java_exe}")

                player_name = self.config["user"]
                options = {
                    "username": player_name,
                    "uuid": offline_uuid_from_name(player_name),
                    "token": f"glaxist_offline_{int(time.time())}",
                    "executablePath": java_exe,
                    "jvmArguments": [f"-Xmx{ram_mb}M", f"-Xms{min(ram_mb, 2048)}M"],
                }

                cmd = minecraft_launcher_lib.command.get_minecraft_command(launch_version, str(mc_dir), options)
                self.status = f"Launching {launch_version}..."
                self._append_log(instance_id, f"Launching offline session as {player_name}")

                proc = subprocess.Popen(
                    cmd,
                    cwd=str(mc_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                )
                self.status = "Game running"
                if proc.stdout:
                    for line in proc.stdout:
                        self._append_log(instance_id, line.rstrip())
                code = proc.wait()
                self.status = f"Exited ({code})"
                self._append_log(instance_id, f"Game exited with code {code}")
            except Exception as exc:
                self.status = f"Launch failed: {exc}"
                self._append_log(instance_id, f"FATAL ERROR: {exc}")

        threading.Thread(target=worker, daemon=True).start()


def main():
    api = LauncherApi()
    webview.create_window(
        "Glaxist",
        UI_FILE.as_uri(),
        js_api=api,
        width=1180,
        height=740,
        min_size=(920, 600),
    )
    try:
        webview.start(debug=False, storage_path=str(WEBVIEW_DIR), private_mode=False)
    except TypeError:
        webview.start(debug=False)


if __name__ == "__main__":
    main()
