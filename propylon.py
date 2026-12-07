#!/usr/bin/env python3
"""Propylon (formerly savehub). Keeps game saves for Apple TV games on this machine, and finds itself on the network by Bonjour.

Saves live in plain folders, one per game (~/GameSaves/<game>/...). The Apple TV app fetches them when it starts
and uploads whatever changes while it runs. Nothing is ever thrown away: a save that is replaced or deleted is
moved to <game>/.versions/ with the time it was replaced.

It also hands out each game's data files, read only, from ~/GameData/<game>/, so they needn't be built into the
app: tvOS may clear an app's caches at any time, and the app downloads them again when it has.

    python3 propylon.py [--root ~/GameSaves] [--data ~/GameData] [--port 8737]

Only the standard library, so it runs as is on a Mac or a Raspberry Pi. Bonjour uses macOS's dns-sd, or
avahi-publish on Linux.

  GET    /v1/<game>/          list: {"files": [{"path", "size", "sha256"}]}
  GET    /v1/<game>/<path>    a file
  PUT    /v1/<game>/<path>    store a file (the old one goes to .versions)
  DELETE /v1/<game>/<path>    move a file to .versions

  GET    /data/v1/<game>/       list of the game's data files, as above
  GET    /data/v1/<game>/<path> a data file

  GET    /mods/v1/openmw        Morrowind's mods, in load order, and the plugins to turn on (see openmw_mods)

  GET    /                      a setup page: what each game needs, what's here, when an Apple TV last came by
"""

import argparse
import hashlib
import html
import json
import platform
import threading
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

SERVICE_TYPE = "_gamesaves._tcp"
VERSIONS = ".versions"


def sha256(path):
	h = hashlib.sha256()
	with open(path, "rb") as f:
		for chunk in iter(lambda: f.read(1 << 20), b""):
			h.update(chunk)
	return h.hexdigest()


_hashes = {}

# Games the setup page knows about: where their files go and what must be there. Other folders in the data or
# saves folders are shown as they are.
GAMES = {
	"openmw": {
		"title": "Morrowind (OpenMW)",
		"how": "Copy your whole Morrowind folder here: the one with Data Files and Morrowind.ini in it (from Steam, "
		       "GOG or the CD install). The Apple TV copies just those two.",
		"needs": ["Morrowind.esm", "Morrowind.ini"],
		"extras": ["Tribunal.esm", "Bloodmoon.esm"],
		"mods": True,
	},
	"arx": {
		"title": "Arx Fatalis (Arx Libertatis)",
	},
}

# game -> (time, address) of the last Apple TV request, for the setup page
_last_seen = {}
# background hashing of the data folders, so an Apple TV's first listing doesn't wait for it
_warm = {"done": 0, "total": 0, "busy": False}


# --- Morrowind mods ---------------------------------------------------------------------------------------------------
# A mod is a folder laid out like Data Files (meshes, textures, .esp plugins, .bsa archives...). Mods go in their own
# folders in GameData/openmw/Mods; they load in name order, later ones winning where they change the same file, and
# their plugins are turned on in that order. Mods/load order.txt, if there, picks the plugins and their order instead.
# The Apple TV gets the result from GET /mods/v1/openmw, so the setup page and the game agree on it.

MODS_FOLDER = "Mods"
LOAD_ORDER = "load order.txt"
BASE_MASTERS = ["Morrowind.esm", "Tribunal.esm", "Bloodmoon.esm"]
PLUGIN_TYPES = (".esm", ".esp", ".omwaddon", ".omwscripts")
# what OpenMW reads in a data folder; a mod folder without any of it at the top is probably packed one level deeper
DATA_DIRS = {"meshes", "textures", "icons", "bookart", "sound", "music", "splash", "fonts", "video", "scripts",
             "l10n", "shaders", "mygui", "distantland", "grass"}


def natural_key(name):
	"""Sorts "2 x" before "10 x", ignoring case, as Finder does"""
	import re
	return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def plugin_masters(path):
	"""The master files a TES3 plugin (.esp/.esm/.omwaddon) needs, from its header; [] for .omwscripts"""
	if path.suffix.lower() == ".omwscripts":
		return []
	with open(path, "rb") as f:
		head = f.read(16)
		if len(head) < 16 or head[:4] != b"TES3":
			raise ValueError("not a Morrowind plugin")
		size = int.from_bytes(head[4:8], "little")
		body = f.read(size)
	masters, i = [], 0
	while i + 8 <= len(body):
		name, length = body[i:i + 4], int.from_bytes(body[i + 4:i + 8], "little")
		if name == b"MAST":
			masters.append(body[i + 8:i + 8 + length].split(b"\0")[0].decode("cp1252"))
		i += 8 + length
	return masters


def is_data_folder(folder):
	return any((p.is_dir() and p.name.lower() in DATA_DIRS) or (p.is_file() and p.suffix.lower() in PLUGIN_TYPES + (".bsa",))
	           for p in folder.iterdir())


def mod_data_root(folder):
	"""The folder in a mod that is laid out like Data Files: the mod folder, its "Data Files", or the one folder a zip
	often wraps everything in"""
	for _ in range(3):
		if is_data_folder(folder):
			return folder
		subs = [p for p in folder.iterdir() if p.is_dir() and not p.name.startswith(".")]
		named = [p for p in subs if p.name.lower() in ("data files", "data")]
		if named:
			folder = named[0]
		elif len(subs) == 1:
			folder = subs[0]
		else:
			return None
	return folder if is_data_folder(folder) else None


def openmw_mods(game_folder):
	"""The mods in the game folder, in load order, and the plugins to turn on:
	{"mods": [{"name", "path", "size", "plugins", "archives", "problems"}], "content": [...], "problems": [...]}
	path is relative to the game folder, as in the data listing."""
	result = {"mods": [], "content": [], "problems": []}
	if not game_folder.is_dir():
		return result
	esm = find_file(game_folder, "Morrowind.esm")
	candidates = [game_folder] + ([esm.parent.parent] if esm else [])
	mods_dir = next((p for c in candidates if c.is_dir() for p in c.iterdir()
	                 if p.is_dir() and p.name.lower() == MODS_FOLDER.lower()), None)
	if not mods_dir:
		return result
	result["folder"] = mods_dir.relative_to(game_folder).as_posix()
	base = {n.lower() for n in BASE_MASTERS if esm and find_file(esm.parent, n)}
	found = {}  # plugin name (lower case) -> (name, masters, mod index); the later mod wins, as for other files
	for folder in sorted((p for p in mods_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
	                     key=lambda p: natural_key(p.name)):
		mod = {"name": folder.name, "path": None, "size": 0, "plugins": [], "archives": [], "problems": []}
		root = mod_data_root(folder)
		if not root:
			mod["problems"].append("Nothing the game reads at the top of this folder (meshes, textures, .esp...). "
			                       "If it holds several versions to choose from, keep just the one you want.")
		else:
			mod["path"] = root.relative_to(game_folder).as_posix()
			mod["size"] = folder_size(root)
			for p in sorted(root.iterdir(), key=lambda p: (p.suffix.lower() != ".esm", natural_key(p.name))):
				if not p.is_file() or p.name.startswith("."):
					continue
				if p.suffix.lower() == ".bsa":
					mod["archives"].append(p.name)
				elif p.suffix.lower() in PLUGIN_TYPES:
					try:
						found[p.name.lower()] = (p.name, plugin_masters(p), len(result["mods"]))
						mod["plugins"].append(p.name)
					except (OSError, ValueError) as err:
						mod["problems"].append(f"{p.name} can't be read ({err}); left out")
		result["mods"].append(mod)

	# which plugins, in what order: load order.txt, or every plugin in folder order
	order_file = next((p for p in mods_dir.iterdir() if p.is_file() and p.name.lower() == LOAD_ORDER), None)
	if order_file:
		wanted = []
		for line in order_file.read_text(encoding="utf-8", errors="replace").splitlines():
			name = line.strip()
			if not name or name.startswith("#") or name.lower() in base:
				continue
			if name.lower() in found:
				wanted.append(found[name.lower()][0])
			else:
				result["problems"].append(f"{LOAD_ORDER} lists {name}, which isn't in any mod folder")
		result["order_file"] = order_file.name
	else:
		wanted = [found[n.lower()][0] for m in result["mods"] for n in m["plugins"]]
	seen = set()
	wanted = [n for n in wanted if not (n.lower() in seen or seen.add(n.lower()))]

	# a plugin needs its masters loaded before it, or the game won't start: leave out those with a master missing,
	# and move masters up where needed (otherwise keeping the order given)
	chosen = {n.lower() for n in wanted}
	changed = True
	while changed:
		changed = False
		for name in list(wanted):
			missing = [m for m in found[name.lower()][1] if m.lower() not in base and m.lower() not in chosen]
			if missing:
				wanted.remove(name)
				chosen.discard(name.lower())
				result["problems"].append(f"{name} needs {', '.join(missing)}, which isn't here or isn't turned on; "
				                          f"left out")
				changed = True
	ordered, placed = [], set()

	def place(name, depth=0):
		if name.lower() in placed or depth > 50:
			return
		placed.add(name.lower())
		for m in found[name.lower()][1]:
			if m.lower() in chosen:
				place(found[m.lower()][0], depth + 1)
		ordered.append(name)
	for name in wanted:
		place(name)
	if ordered != wanted:
		result["problems"].append("Some plugins were moved up to load after the files they need")
	result["content"] = ordered
	return result


def warm_hashes(data_root):
	if _warm["busy"]:
		return
	_warm["busy"] = True
	try:
		files = [p for p in data_root.rglob("*") if p.is_file() and not any(
			part.startswith(".") for part in p.relative_to(data_root).parts)] if data_root.is_dir() else []
		_warm["total"], _warm["done"] = sum(p.stat().st_size for p in files), 0
		for p in files:
			cached_sha256(p)
			_warm["done"] += p.stat().st_size
	finally:
		_warm["busy"] = False


def find_file(folder, name):
	"""The first file called name (any case) under folder, nearest first"""
	if not folder.is_dir():
		return None
	for p in sorted(folder.rglob("*"), key=lambda p: len(p.parts)):
		if p.name.lower() == name.lower() and p.is_file():
			return p
	return None


def folder_size(folder):
	return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else 0


def ago(t):
	s = int(time.time() - t)
	return "just now" if s < 60 else f"{s // 60} min ago" if s < 3600 else f"{s // 3600} h ago" if s < 86400 \
		else time.strftime("%d %b %H:%M", time.localtime(t))


def mods_section(folder):
	e = html.escape
	mods = openmw_mods(folder)
	if "folder" not in mods:
		return (f'<h3>Mods</h3><p class="dim">To add mods, make a folder called {MODS_FOLDER} here and put each mod in '
		        f'its own folder inside it.</p>')
	items = []
	for m in mods["mods"]:
		where = "" if not m["path"] or m["path"].endswith("/" + m["name"]) else \
			f' <span class="dim">(uses {e(m["path"].split("/", 2)[-1])})</span>'
		bits = [f'{len(m["plugins"])} plugin{"s" if len(m["plugins"]) != 1 else ""}' if m["plugins"] else "",
		        f'{len(m["archives"])} archive{"s" if len(m["archives"]) != 1 else ""}' if m["archives"] else "",
		        f'{m["size"] / 2**20:,.0f} MB' if m["path"] else ""]
		probs = "".join(f'<div class="bad">✗ {e(p)}</div>' for p in m["problems"])
		items.append(f'<li><span class="{"bad" if not m["path"] else "ok"}">{e(m["name"])}</span>{where} '
		             f'<span class="dim">{" · ".join(b for b in bits if b)}</span>{probs}</li>')
	content = "".join(f"<li>{i + 1}. {e(n)}</li>" for i, n in enumerate(mods["content"]))
	problems = "".join(f'<li class="bad">✗ {e(p)}</li>' for p in mods["problems"])
	how = (f"Each mod in its own folder in {e(mods['folder'])}, laid out like Data Files. Folders load in name order, "
	       f"later ones winning where two change the same file: number them (01, 02...) to set the order.")
	plugins = (f"Plugins turned on, from {e(mods['order_file'])}:" if mods.get("order_file") else
	           f"Plugins turned on, in folder order (to choose them or their order, list them one per line in "
	           f"{e(mods['folder'])}/{LOAD_ORDER}):")
	return f"""<h3>Mods</h3><p>{how}</p>
  <ul class="mods">{''.join(items) or '<li class="dim">No mods yet</li>'}</ul>
  <p>{plugins}</p><ol class="plain">{content or '<li class="dim">none</li>'}</ol><ul>{problems}</ul>
  <p class="dim">Big texture packs can run the Apple TV out of memory.</p>"""


def setup_page(root, data_root, port):
	e = html.escape
	host = socket.gethostname().split(".")[0]
	rows = []
	names = list(GAMES) + sorted(p.name for p in data_root.iterdir() if p.is_dir() and p.name not in GAMES and
	                              not p.name.startswith(".")) if data_root.is_dir() else list(GAMES)
	for name in names:
		game = GAMES.get(name, {})
		folder = data_root / name
		checks = []
		for need in game.get("needs", []):
			found = find_file(folder, need)
			checks.append(f'<li class="{"ok" if found else "bad"}">{"✓" if found else "✗"} {e(need)}'
			              f'{"" if found else " — missing"}</li>')
		for extra in game.get("extras", []):
			found = find_file(folder, extra)
			checks.append(f'<li class="{"ok" if found else "dim"}">{"✓" if found else "–"} {e(extra)}'
			              f'{"" if found else " (optional, not found)"}</li>')
		esm = find_file(folder, game["needs"][0]) if game.get("needs") else None
		size = folder_size(esm.parent) if esm else folder_size(folder)
		saves = root / name
		nsaves = sum(1 for p in saves.rglob("*") if p.is_file() and VERSIONS not in p.parts) if saves.is_dir() else 0
		seen = _last_seen.get(name)
		rows.append(f"""
<section>
  <h2>{e(game.get("title", name))}</h2>
  <p class="path">{e(str(folder))}{'' if folder.exists() else ' <b>(not there yet)</b>'}</p>
  {f'<p>{e(game["how"])}</p>' if game.get("how") else ''}
  <ul>{''.join(checks)}</ul>
  {mods_section(folder) if game.get("mods") else ""}
  <p>Game files: {size / 2**20:,.0f} MB · Saves kept here: {nsaves}
     · Apple TV: {e(ago(seen[0]) + " (" + seen[1] + ")") if seen else "not seen yet"}</p>
</section>""")
	warm = ""
	if _warm["busy"] and _warm["total"]:
		warm = f'<p class="dim">Preparing the files for the Apple TV: {100 * _warm["done"] // _warm["total"]}%</p>'
	return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="refresh" content="5"><title>Propylon</title><style>
body {{ font: 16px -apple-system, system-ui, sans-serif; background: #15130f; color: #e9e2d2; margin: 0; padding: 24px;
       max-width: 760px; }}
h1 {{ color: #dec99e; font-weight: 600; }} h2 {{ color: #dec99e; margin: 0 0 6px; }}
section {{ background: #221e17; border: 1px solid #3a3326; border-radius: 10px; padding: 16px 20px; margin: 16px 0; }}
.path {{ font-family: ui-monospace, monospace; font-size: 14px; color: #bfb39a; word-break: break-all; }}
ul, ol.plain {{ list-style: none; padding: 0; }} h3 {{ color: #dec99e; margin: 18px 0 4px; }}
ul.mods li {{ margin: 4px 0; }} .ok {{ color: #9fd49a; }} .bad {{ color: #ff8f7a; }} .dim {{ color: #8a816f; }}
</style></head><body>
<h1>Propylon on {e(host)}</h1>
<p>Your Apple TV finds this computer by itself when both are on the same network. Put each game's files in its
folder below; this page updates every few seconds.</p>
{warm}{''.join(rows)}
<p class="dim">Saves are kept in {e(str(root))}; replaced saves are never thrown away (see .versions there).</p>
</body></html>""".encode()


def cached_sha256(path):
	"""sha256() remembered by size and modification time: game data runs to hundreds of MB"""
	st = path.stat()
	key = (str(path), st.st_size, st.st_mtime_ns)
	if key not in _hashes:
		_hashes[key] = sha256(path)
	return _hashes[key]


def listing(folder, hash_fn=sha256):
	files = []
	if folder.is_dir():
		for p in sorted(folder.rglob("*")):
			rel = p.relative_to(folder)
			if p.is_file() and not any(part.startswith(".") for part in rel.parts):
				files.append({"path": rel.as_posix(), "size": p.stat().st_size, "sha256": hash_fn(p)})
	return json.dumps({"files": files}).encode()


class Handler(BaseHTTPRequestHandler):
	root: Path
	data_root: Path

	def resolve(self, data=False):
		"""(game folder, file path or None) for the request, or None if it isn't a valid save (or data) path"""
		parts = [unquote(p) for p in urlsplit(self.path).path.split("/") if p]
		if data:
			if parts[:1] != ["data"]:
				return None
			parts = parts[1:]
		if len(parts) < 2 or parts[0] != "v1":
			return None
		if any(p in ("", ".", "..") or p.startswith(".") or "\\" in p for p in parts[1:]):
			return None
		game = (self.data_root if data else self.root) / parts[1]
		return game, (game.joinpath(*parts[2:]) if len(parts) > 2 else None)

	def send_file(self, path):
		size = path.stat().st_size
		self.send_response(200)
		self.send_header("Content-Type", "application/octet-stream")
		self.send_header("Content-Length", str(size))
		self.end_headers()
		with open(path, "rb") as f:
			shutil.copyfileobj(f, self.wfile, 1 << 20)

	def send(self, code, body=b"", kind="application/json"):
		self.send_response(code)
		self.send_header("Content-Type", kind)
		self.send_header("Content-Length", str(len(body)))
		self.end_headers()
		self.wfile.write(body)

	def keep_old(self, game, path):
		"""Moves a file about to be replaced or deleted into .versions, stamped with the time"""
		if not path.is_file():
			return
		rel = path.relative_to(game)
		stamp = time.strftime("%Y%m%d-%H%M%S")
		dest = game / VERSIONS / rel.parent / f"{rel.name}.{stamp}"
		n = 1
		while dest.exists():
			dest = dest.with_name(f"{rel.name}.{stamp}-{n}")
			n += 1
		dest.parent.mkdir(parents=True, exist_ok=True)
		shutil.move(str(path), str(dest))

	def do_GET(self):
		if urlsplit(self.path).path in ("/", "/index.html"):
			threading.Thread(target=warm_hashes, args=(self.data_root,), daemon=True).start()
			return self.send(200, setup_page(self.root, self.data_root, self.server.server_port),
			                 "text/html; charset=utf-8")
		if urlsplit(self.path).path.rstrip("/") == "/mods/v1/openmw":
			return self.send(200, json.dumps(openmw_mods(self.data_root / "openmw")).encode())
		data = urlsplit(self.path).path.startswith("/data/")
		target = self.resolve(data)
		if not target:
			return self.send(400, b'{"error":"bad path"}')
		game, path = target
		_last_seen[game.name] = (time.time(), self.client_address[0])
		if path is None:
			return self.send(200, listing(game, cached_sha256 if data else sha256))
		if not path.is_file():
			return self.send(404, b'{"error":"not found"}')
		if data:
			return self.send_file(path)
		self.send(200, path.read_bytes(), "application/octet-stream")

	def do_PUT(self):
		target = self.resolve()
		if not target or target[1] is None:
			return self.send(400, b'{"error":"bad path"}')
		game, path = target
		length = int(self.headers.get("Content-Length", "0"))
		data = self.rfile.read(length)
		if len(data) != length:
			return self.send(400, b'{"error":"short body"}')
		path.parent.mkdir(parents=True, exist_ok=True)
		if path.is_file() and path.read_bytes() == data:
			return self.send(200, b'{"ok":true}')
		tmp = path.with_name(f".{path.name}.uploading")
		tmp.write_bytes(data)
		self.keep_old(game, path)
		os.replace(tmp, path)
		print(f"saved {path.relative_to(self.root)} ({length} bytes)", flush=True)
		self.send(200, b'{"ok":true}')

	def do_DELETE(self):
		target = self.resolve()
		if not target or target[1] is None:
			return self.send(400, b'{"error":"bad path"}')
		game, path = target
		if path.is_file():
			self.keep_old(game, path)
			print(f"deleted {path.relative_to(self.root)} (kept in {VERSIONS})", flush=True)
		self.send(200, b'{"ok":true}')

	def log_message(self, fmt, *args):
		pass


class Server(ThreadingHTTPServer):
	def server_bind(self):
		# HTTPServer looks up this machine's full DNS name here, which can take seconds; nothing here uses it
		socketserver.TCPServer.server_bind(self)
		self.server_name, self.server_port = "localhost", self.server_address[1]


def advertise(port):
	"""Announces the server by Bonjour for as long as it runs"""
	name = f"Propylon on {socket.gethostname().split('.')[0]}"
	for cmd in (["dns-sd", "-R", name, SERVICE_TYPE, "local", str(port)],
	            ["avahi-publish-service", name, SERVICE_TYPE, str(port)]):
		if shutil.which(cmd[0]):
			return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	print("No dns-sd or avahi-publish-service: the Apple TV won't find this server by itself", file=sys.stderr)
	return None


def main():
	parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	parser.add_argument("--root", default="~/GameSaves", help="where saves are kept (default ~/GameSaves)")
	parser.add_argument("--data", default="~/GameData", help="where game data is kept (default ~/GameData)")
	parser.add_argument("--port", type=int, default=8737)
	parser.add_argument("--no-bonjour", action="store_true", help="don't announce this server (for testing)")
	args = parser.parse_args()
	Handler.root = Path(args.root).expanduser()
	Handler.root.mkdir(parents=True, exist_ok=True)
	Handler.data_root = Path(args.data).expanduser()
	for name in GAMES:
		folder = Handler.data_root / name
		if folder.is_symlink() and not folder.exists():
			# a link to game files that were moved (e.g. to an archive drive): serve nothing for that game, don't stop
			print(f"{folder} points to {folder.readlink()}, which isn't there: no game files for {name}", file=sys.stderr)
			continue
		folder.mkdir(parents=True, exist_ok=True)
	server = Server(("", args.port), Handler)
	bonjour = None if args.no_bonjour else advertise(args.port)
	threading.Thread(target=warm_hashes, args=(Handler.data_root,), daemon=True).start()
	# stopped by launchd or kill: shut down as for Ctrl-C, so the Bonjour announcement goes too
	signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
	print(f"Keeping game saves in {Handler.root}, data from {Handler.data_root}, port {args.port}", flush=True)
	try:
		server.serve_forever()
	except KeyboardInterrupt:
		pass
	finally:
		if bonjour:
			bonjour.terminate()


if __name__ == "__main__":
	main()
