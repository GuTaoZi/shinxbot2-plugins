"""Builds the celesteguessr plugin's data from ScreenshotTool scans and Celeste's own map files.

History of user requests (2026-11-17, GuTao): a CelesteGuessr-like game (celesteguessr.com: one screenshot from
anywhere in the game, guess where it is, up to 5000 points) as a bot plugin. QQ has no clicking on a map, so players
pick the chapter first, get that chapter's map, then answer a room number read off it (user: "first guess the chapter,
then provide a map, then number"). CelesteGuessr's own map is tile silhouettes, not screenshots, so players must
recognise a room's shape, not match pictures; here it is drawn like Celeste's F6 debug map, which players know
(solid white, air dark), with the numbers in small corner badges ("nobody really remember the room number, most of
us just remember the shape of landscape"). Screenshots come from d-002's ScreenshotTool (MIT) chapter
scans, with the player hidden and no skin or HUD mods; the scan is started without keyboard focus by a CelesteTAS
line: `Invoke, SilentScanner.StartScanChapter, Player`.

Rooms are numbered along the chapter: a breadth-first tree over rooms that touch (within 24 px), the route = the tree
path from the start room to the end room, and a depth-first walk numbers each room's side branches right after it.

Output, per side, in OUT/<key>/ (key: 0, 1A..7C, E, 8A..8C, 9):
  side.json      key, names, rooms [{num, name, x, y, w, h, part, local}] (num along the whole side; part/local =
                 section and number within it, as players answer "7A-3 5"), shots [{file, room (num), x, y}]
                 (camera centre, world px),
                 maps [{file, scale (px per world px), ox, oy (world px at the picture's 0,0), rooms [num]}]
                 (overview = maps[0], for plugin builds before sections)
  overview.png   the map (silhouettes + room numbers), or map_1.png ... one per checkpoint section of a big side
  shots/*.jpg    question pictures, 960x540

Run on the machine with the game and the scans (Windows here), then copy OUT to the bot's
resource/celesteguessr/ directory:
  python cg_build_data.py --celeste "C:/Program Files (x86)/Steam/steamapps/common/Celeste" --out cg_data [--only 1A]
"""
import argparse
import glob
import json
import math
import os
import re
import struct
from collections import deque
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# map file stem -> (number shown to players, side letters by file suffix)
CHAPTERS = {
    "0-Intro": ("0", 0), "1-ForsakenCity": ("1", 1), "2-OldSite": ("2", 2), "3-CelestialResort": ("3", 3),
    "4-GoldenRidge": ("4", 4), "5-MirrorTemple": ("5", 5), "6-Reflection": ("6", 6), "7-Summit": ("7", 7),
    "8-Epilogue": ("E", 8), "9-Core": ("8", 9), "LostLevels": ("9", 10),
}
SINGLE_SIDE = {"0", "E", "9"}   # chapters with only an A side: key without the letter
# Rooms nobody plays (CelesteGuessr's rooms are hand-checked too): 7A's credits scenes, Farewell's cutscene rooms.
SKIP_PREFIX = ("credits",)
SKIP_ROOMS = {"end-cinematic", "end-granny", "intro-00-past"}
# Where the chapter starts when it isn't the map's first room (checked against AreaData.Load in Celeste.dll,
# 2026-11-17, user: "I think 9-8 you mark is actually 9-9, and 9-9 is for golden berry-specific single room"): Farewell's
# first checkpoint (一个人 Singular) is a-00, so the intro rooms before it are the Start section; 6A's bonfire room "start"
# lies apart from the rest and is its Start section ("check 6A's starting plot part").
START_ROOM = {"LostLevels": "intro-01-future"}
FIRST_SECTION = {"6-Reflection": ["start"]}


def read_map(path):
    """Celeste's .bin map (Monocle BinaryPacker) as {name, attrs, children}."""
    b, i = Path(path).read_bytes(), [0]

    def u8():
        i[0] += 1
        return b[i[0] - 1]

    def fmt(f, n):
        i[0] += n
        return struct.unpack_from(f, b, i[0] - n)[0]

    def s():
        n = shift = 0
        while True:
            c = u8()
            n |= (c & 0x7F) << shift
            shift += 7
            if c < 0x80:
                break
        i[0] += n
        return b[i[0] - n:i[0]].decode("utf-8")

    assert s() == "CELESTE MAP"
    s()
    table = [s() for _ in range(fmt("<h", 2))]

    def value(t):
        if t == 0:
            return bool(u8())
        if t == 1:
            return u8()
        if t == 2:
            return fmt("<h", 2)
        if t == 3:
            return fmt("<i", 4)
        if t == 4:
            return fmt("<f", 4)
        if t == 5:
            return table[fmt("<h", 2)]
        if t == 6:
            return s()
        if t == 7:
            n = fmt("<h", 2)
            raw = b[i[0]:i[0] + n]
            i[0] += n
            return "".join(chr(raw[k + 1]) * raw[k] for k in range(0, n, 2))
        raise ValueError(t)

    def element():
        name = table[fmt("<h", 2)]
        attrs = {}
        for _ in range(u8()):
            k = table[fmt("<h", 2)]
            attrs[k] = value(u8())
        return {"name": name, "attrs": attrs, "children": [element() for _ in range(fmt("<h", 2))]}

    return element()


def area_names(celeste):
    """AREA_n names from the game's own English and Simplified Chinese dialog files."""
    out = {}
    for lang in ("English", "Simplified Chinese"):
        names = {}
        for line in (Path(celeste) / "Content/Dialog" / f"{lang}.txt").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("AREA_") and "=" in line:
                k, v = line.split("=", 1)
                if k.strip()[5:].isdigit():
                    names[int(k.strip()[5:])] = v.strip()
        out[lang] = names
    return out


def touch(a, b, gap=24):
    ax2, ay2, bx2, by2 = a["x"] + a["w"], a["y"] + a["h"], b["x"] + b["w"], b["y"] + b["h"]
    h_adj = (0 <= b["x"] - ax2 <= gap or 0 <= a["x"] - bx2 <= gap) and min(ay2, by2) - max(a["y"], b["y"]) > 0
    v_adj = (0 <= b["y"] - ay2 <= gap or 0 <= a["y"] - by2 <= gap) and min(ax2, bx2) - max(a["x"], b["x"]) > 0
    return h_adj or v_adj


def number_rooms(rooms, start, end=None):
    key = lambda n: (rooms[n]["x"], -rooms[n]["y"])
    nbrs = {n: [m for m in rooms if m != n and touch(rooms[n], rooms[m])] for n in rooms}
    parent, dist, q = {start: None}, {start: 0}, deque([start])
    while q:
        r = q.popleft()
        for m in sorted(nbrs[r], key=key):
            if m not in dist:
                dist[m], parent[m] = dist[r] + 1, r
                q.append(m)
    end = end if end in dist else max(dist, key=dist.get)
    route, r = set(), end
    while r is not None:
        route.add(r)
        r = parent[r]
    children = {n: [] for n in rooms}
    for m, p in parent.items():
        if p is not None:
            children[p].append(m)
    order = []
    stack = [start]
    while stack:   # depth-first, side branches before the route
        n = stack.pop()
        order.append(n)
        stack.extend(sorted(children[n], key=lambda c: (c in route, *key(c)), reverse=True))
    order += sorted((n for n in rooms if n not in dist), key=key)
    for i, n in enumerate(order, 1):
        rooms[n]["num"] = i
    return order, set(dist)


def grid(text, w, h):
    rows = (text or "").split("\n")
    return [[(rows[y][x] if y < len(rows) and x < len(rows[y]) else "0") != "0" for x in range(w)] for y in range(h)]


def cjk_font(size):
    """The section label has Chinese ("个房间"); Arial has none and drew boxes (found 2026-12-02)."""
    for f in ("C:/Windows/Fonts/msyhbd.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"):
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return font(size)


def font(size):
    for f in ("C:/Windows/Fonts/arialbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


MAX_PX = 3000   # a map picture's longer side; bigger chapters are split into checkpoint sections
PER_ROOM = 8    # screenshots kept per room (7A and Farewell scan 1400-2000; the zip must reach Volcano)


def tile_scale(rooms, names):
    L = min(rooms[n]["x"] for n in names); T = min(rooms[n]["y"] for n in names)
    R = max(rooms[n]["x"] + rooms[n]["w"] for n in names); B = max(rooms[n]["y"] + rooms[n]["h"] for n in names)
    return max(1, min(4, int(MAX_PX / max((R - L) // 8, (B - T) // 8, 1))))


# Each side's checkpoint rooms in order, as Celeste's AreaData.Load lists them (read from Celeste.dll with
# skinkit.dotnet, 2026-12-02); sides missing here use the map's checkpoint entities.
AREA_CHECKPOINTS = {
    "1-ForsakenCity|A": ["6", "9b"], "1-ForsakenCity|B": ["04", "08"], "2-OldSite|A": ["3", "end_3"],
    "2-OldSite|B": ["03", "08b"], "3-CelestialResort|A": ["08-a", "09-d", "00-d"], "3-CelestialResort|B": ["06", "11", "16"],
    "4-GoldenRidge|A": ["b-00", "c-00", "d-00"], "4-GoldenRidge|B": ["b-00", "c-00", "d-00"],
    "5-MirrorTemple|A": ["b-00", "c-00", "d-00", "e-00"], "5-MirrorTemple|B": ["b-00", "c-00", "d-00"],
    "6-Reflection|A": ["00", "04", "b-00", "boss-00", "after-00"], "6-Reflection|B": ["b-00", "c-00", "d-00"],
    "7-Summit|A": ["b-00", "c-00", "d-00", "e-00b", "f-00", "g-00"], "9-Core|A": ["a-00", "c-00", "d-00"],
    "LostLevels|A": ["a-00", "c-00", "e-00z", "f-door", "h-00b", "i-00", "j-00", "j-16"],
}


def name_key(n):
    """A vanilla room name as (family, number, suffix): "c-03b" -> ("c-", 3, "b"), "end_3c" -> ("end_", 3, "c"),
    "9b" -> ("", 9, "b"). None for names that don't follow play order (3A's "08-a", side rooms ending in "z")."""
    m = re.fullmatch(r"([a-z]+[-_]|)(\d+)([a-y]?)", n)
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def section_by_name(n, cps):
    """The section a vanilla name says, or None. Within a family (2A's "end_", 6A's "boss-"): the latest checkpoint at
    or before the room, else the section before that family's first checkpoint. Single-letter families without a
    checkpoint follow the latest earlier letter (8A's b- rooms after a-00); number rooms before letter checkpoints are
    the Start section (8A's "00".."02")."""
    k = name_key(n)
    if k is None:
        return None
    ks = [name_key(c) for c in cps]
    fam = [(i + 1, x) for i, x in enumerate(ks) if x is not None and x[0] == k[0]]
    if fam:
        before = [i for i, x in fam if (x[1], x[2]) <= (k[1], k[2])]
        return max(before) if before else fam[0][0] - 1
    letters = [(i + 1, x[0][0]) for i, x in enumerate(ks) if x is not None and re.fullmatch(r"[a-z]-", x[0])]
    if re.fullmatch(r"[a-z]-", k[0]) and letters:
        before = [i for i, l in letters if l <= k[0][0]]
        return max(before) if before else 0   # letters before the first checkpoint's (4A's a-): the Start section
    if k[0] == "" and ks and all(x is not None and x[0] != "" for x in ks):
        return 0
    return None


def passable(a, c):
    """Rooms sharing an edge with open (non-solid) tiles on both sides somewhere: a real way through."""
    ga, gc = grid(a["solids"], a["w"] // 8, a["h"] // 8), grid(c["solids"], c["w"] // 8, c["h"] // 8)
    ax, ay, cx, cy = a["x"] // 8, a["y"] // 8, c["x"] // 8, c["y"] // 8
    aw, ah, cw, ch = a["w"] // 8, a["h"] // 8, c["w"] // 8, c["h"] // 8

    def open_at(g, gx, gy, w, h, tx, ty):
        x, y = tx - gx, ty - gy
        return 0 <= x < w and 0 <= y < h and not g[y][x]
    if ax + aw == cx or cx + cw == ax:
        ea, ec = (ax + aw - 1, cx) if ax + aw == cx else (ax, cx + cw - 1)
        return any(open_at(ga, ax, ay, aw, ah, ea, t) and open_at(gc, cx, cy, cw, ch, ec, t)
                   for t in range(max(ay, cy), min(ay + ah, cy + ch)))
    if ay + ah == cy or cy + ch == ay:
        ea, ec = (ay + ah - 1, cy) if ay + ah == cy else (ay, cy + ch - 1)
        return any(open_at(ga, ax, ay, aw, ah, t, ea) and open_at(gc, cx, cy, cw, ch, t, ec)
                   for t in range(max(ax, cx), min(ax + aw, cx + cw)))
    return False


# Sides without strawberries to anchor the spreading, whose route split already matched the game (2026-11-17).
ROUTE_SECTIONS = {"6-Reflection", "LostLevels"}


def route_sections(rooms, order, cps, reachable):
    """Split the walk along the side at each checkpoint room; rooms it never reaches are grouped by touch after."""
    parts, cur = [], []
    for n in order:
        if n not in reachable:
            continue
        if n in cps and cur:
            parts.append(cur)
            cur = []
        cur.append(n)
    if cur:
        parts.append(cur)
    return parts + touch_groups(rooms, [n for n in order if n not in reachable])


def touch_groups(rooms, rest):
    rest, parts = list(rest), []
    while rest:
        group, todo = [], [rest.pop(0)]
        while todo:
            n = todo.pop()
            group.append(n)
            for m in [m for m in rest if touch(rooms[n], rooms[m])]:
                rest.remove(m)
                todo.append(m)
        parts.append(sorted(group, key=lambda n: rooms[n]["num"]))
    return parts


def sections(rooms, order, start, cps, berries):
    """The side's map in pictures: one per section of the game's own checkpoints (every side with checkpoints, user
    2026-11-17: "do not allow non-chapter whole room guess"). 2026-12-02 (user, after the 3A round in the MaoBot group:
    "chapter分割还是有问题" - players asked "咕桃谁教你这么分cp的", "那里不是3a-2吗" about 3A's 03-a): rooms are no longer
    split along a walk by touch, which mixed areas that overlap on the map. A room's section is, in order of trust:
    its strawberry's checkpointID (the game's own answer), the start / checkpoint rooms, its vanilla name, else the
    section of the room it opens into (shared edge with open tiles), else of a room it touches. Checked by leaving
    each strawberry out in turn: 2 of 199 strawberry rooms predicted wrong (3A 03-b, 04-b, which have strawberries).
    Rooms none of this reaches (Farewell's golden room, 5A's void) are grouped by touch after the rest."""
    sec = {}
    for n, ids in berries.items():
        if n in rooms and len(ids) == 1:
            sec[n] = next(iter(ids))
    for i, c in enumerate([start] + cps):
        if c in rooms:
            sec.setdefault(c, i)
    for n in rooms:
        if n not in sec:
            s = section_by_name(n, cps)
            if s is not None:
                sec[n] = s
    for link in (passable, touch):
        nb = {n: [m for m in rooms if m != n and link(rooms[n], rooms[m])] for n in rooms}
        q = deque(sec)
        while q:
            r = q.popleft()
            for m in nb[r]:
                if m not in sec:
                    sec[m] = sec[r]
                    q.append(m)
    parts = [[n for n in order if sec.get(n) == k] for k in sorted(set(sec.values()))]
    return [p for p in parts if p] + touch_groups(rooms, [n for n in order if n not in sec])


def draw_overview(rooms, order, path, label=""):
    """The chapter as Celeste's F6 debug map draws it (2026-11-17, user: players "just remember the shape of
    landscape", shown the debug map): solid tiles white, air dark, each room's number in a small badge in its top-left
    corner so it doesn't cover the shape. Players pick the chapter first, get this map, then answer the number."""
    L = min(rooms[n]["x"] for n in order); T = min(rooms[n]["y"] for n in order)
    R = max(rooms[n]["x"] + rooms[n]["w"] for n in order); B = max(rooms[n]["y"] + rooms[n]["h"] for n in order)
    tw, th = (R - L) // 8, (B - T) // 8
    s = tile_scale(rooms, order)          # px per tile
    pad = 24
    img = Image.new("RGB", (tw * s + 2 * pad, th * s + 2 * pad), (14, 14, 18))
    px = img.load()
    for n in order:
        r = rooms[n]
        w, h = r["w"] // 8, r["h"] // 8
        fg = grid(r["solids"], w, h)
        x0, y0 = pad + (r["x"] - L) // 8 * s, pad + (r["y"] - T) // 8 * s
        for y in range(h):
            for x in range(w):
                c = (236, 236, 236) if fg[y][x] else (36, 40, 48)
                for dy in range(s):
                    for dx in range(s):
                        px[x0 + x * s + dx, y0 + y * s + dy] = c
    d = ImageDraw.Draw(img, "RGBA")
    for n in order:
        r = rooms[n]
        x0, y0 = pad + (r["x"] - L) / 8 * s, pad + (r["y"] - T) / 8 * s
        d.rectangle((x0, y0, x0 + r["w"] / 8 * s - 1, y0 + r["h"] / 8 * s - 1), outline=(80, 130, 170), width=2)
    fs = max(11, min(20, int(s * 5)))
    f = font(fs)
    for n in order:
        r = rooms[n]
        x0, y0 = pad + (r["x"] - L) / 8 * s, pad + (r["y"] - T) / 8 * s
        t = str(r.get("local", r["num"]))
        bw, bh = d.textlength(t, font=f) + fs * 0.6, fs * 1.25
        d.rounded_rectangle((x0 + 3, y0 + 3, x0 + 3 + bw, y0 + 3 + bh), radius=bh / 3, fill=(251, 114, 153, 235))
        d.text((x0 + 3 + bw / 2, y0 + 3 + bh / 2), t, font=f, fill=(255, 255, 255), anchor="mm")
    if label:   # which section of the chapter this picture is
        lf = cjk_font(22)
        d.rounded_rectangle((6, 4, 16 + d.textlength(label, font=lf), 34), radius=8, fill=(0, 0, 0, 170))
        d.text((11, 19), label, font=lf, fill=(255, 214, 0), anchor="lm")
    img.save(path)
    return {"file": Path(path).name, "scale": s / 8, "ox": L - pad * 8 / s, "oy": T - pad * 8 / s,
            "rooms": [rooms[n]["num"] for n in order]}


def nonsense(img):
    """Mostly black or flat pictures (a fade, an empty sky) make no question."""
    g = img.convert("L").resize((160, 90))
    hist = g.histogram()
    dark = sum(hist[:24]) / (160 * 90)
    return dark > 0.9


def build_side(celeste, exports, stem, side, out, names):
    num, area = CHAPTERS[stem]
    key = num if num in SINGLE_SIDE else num + side
    suffix = {"A": "", "B": "H", "C": "X"}[side]
    bin_path = Path(celeste) / "Content/Maps" / f"{stem.replace('-', suffix + '-', 1) if suffix else stem}.bin"
    if stem == "LostLevels":
        bin_path = Path(celeste) / "Content/Maps/LostLevels.bin"
    scan = Path(exports) / "Celeste" / stem / side
    m = read_map(bin_path)
    levels = next(c for c in m["children"] if c["name"] == "levels")["children"]
    scanned = {p.name for p in scan.iterdir() if p.is_dir()} if scan.exists() else set()
    rooms, checkpoints, berries = {}, [], {}
    for lv in levels:
        a = lv["attrs"]
        name = a["name"][4:] if a["name"].startswith("lvl_") else a["name"]
        if scanned and name not in scanned or name.startswith(SKIP_PREFIX) or name in SKIP_ROOMS:
            continue
        ch = {c["name"]: c for c in lv["children"]}
        for e in ch.get("entities", {"children": []})["children"]:
            if e["name"] == "checkpoint" and name not in checkpoints:
                checkpoints.append(name)
            if e["name"] == "strawberry" and stem != "LostLevels":   # Farewell's one is the moon berry
                berries.setdefault(name, set()).add(e["attrs"].get("checkpointID", 0))
        rooms[name] = {"name": name, "x": a["x"], "y": a["y"], "w": a["width"], "h": a["height"],
                       "solids": ch.get("solids", {"attrs": {}})["attrs"].get("innerText", ""),
                       "bg": ch.get("bg", {"attrs": {}})["attrs"].get("innerText", "")}
    start = next(iter(rooms))   # the map's first room is where the chapter starts
    for lv in levels:
        n = lv["attrs"]["name"]
        n = n[4:] if n.startswith("lvl_") else n
        if n in rooms:
            start = n
            break
    start = START_ROOM.get(stem, start) if START_ROOM.get(stem) in rooms else start
    pre = [n for n in FIRST_SECTION.get(stem, []) if n in rooms]
    main = {n: r for n, r in rooms.items() if n not in pre}
    order, reachable = number_rooms(main, start, "end" if "end" in main else None)
    order = pre + order   # global numbers: the separate Start section first
    for i, n in enumerate(order, 1):
        rooms[n]["num"] = i
    od = Path(out) / key
    (od / "shots").mkdir(parents=True, exist_ok=True)
    # (2026-11-17, user: "maybe use things like 7A-3 5? and send forward folded messages after chosen a chapter, with
    # each subchapter a image") rooms are numbered within their section: a guess is "7A-3 5"; one-section sides
    # keep "1A 19" (section 1).
    cps = AREA_CHECKPOINTS.get(f"{stem}|{side}") or [c for c in checkpoints if c != start]
    if stem in ROUTE_SECTIONS:
        parts = ([pre] if pre else []) + route_sections(rooms, [n for n in order if n not in pre], cps, reachable)
    else:
        parts = sections(rooms, order, pre[0] if pre else start, cps, berries)
    maps = []
    for i, part in enumerate(parts, 1):
        for j, n in enumerate(part, 1):
            rooms[n]["part"], rooms[n]["local"] = i, j
        label = f"{key}-{i} · {len(part)} 个房间" if len(parts) > 1 else ""
        maps.append(draw_overview(rooms, part, od / (f"map_{i}.png" if len(parts) > 1 else "overview.png"), label))
    overview = maps[0]
    shots, skipped = [], 0
    for n in order:
        files = sorted(glob.glob(str(scan / n / "*.png")))
        if len(files) > PER_ROOM:   # evenly spread over the room (CelesteGuessr: 6725 shots for 818 rooms)
            files = [files[round(i * (len(files) - 1) / (PER_ROOM - 1))] for i in range(PER_ROOM)]
        for f in files:
            parts = Path(f).stem.split(",")
            dx, dy = int(parts[1][3:]), int(parts[2][3:])
            img = Image.open(f).convert("RGB")
            if nonsense(img):
                skipped += 1
                continue
            name = f"{rooms[n]['num']:03d}_{n}_{dx}_{dy}.jpg"
            img.resize((960, 540), Image.LANCZOS).save(od / "shots" / name, quality=82)
            shots.append({"file": "shots/" + name, "room": rooms[n]["num"], "x": rooms[n]["x"] + dx, "y": rooms[n]["y"] + dy})
    side_name = "" if num in SINGLE_SIDE else f" {side}面"
    data = {
        "key": key, "sid": f"Celeste/{stem}", "side": side,
        "name_en": names["English"].get(area, stem) + ("" if num in SINGLE_SIDE else f" {side}-Side"),
        "name_zh": names["Simplified Chinese"].get(area, stem) + side_name,
        "overview": overview,
        "maps": maps,   # one picture per section; overview = the first (older plugin builds read only that)
        "rooms": [{k: rooms[n][k] for k in ("num", "name", "x", "y", "w", "h", "part", "local")} for n in order],
        "shots": shots,
    }
    (od / "side.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{key}: {len(rooms)} rooms, {len(shots)} shots ({skipped} skipped), {len(maps)} map(s) "
          + " ".join(f"{Image.open(od / m['file']).size}" for m in maps))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--celeste", required=True)
    ap.add_argument("--exports", help="ScreenshotTool's export folder (default <celeste>/ScreenshotTool_Exports)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", nargs="*", help="keys to build, e.g. 1A 2B 9")
    a = ap.parse_args()
    exports = a.exports or str(Path(a.celeste) / "ScreenshotTool_Exports")
    names = area_names(a.celeste)
    for stem, (num, _) in CHAPTERS.items():
        for side in "ABC":
            key = num if num in SINGLE_SIDE else num + side
            if num in SINGLE_SIDE and side != "A":
                continue
            if a.only and key not in a.only:
                continue
            if not (Path(exports) / "Celeste" / stem / side).exists():
                continue
            build_side(a.celeste, exports, stem, side, a.out, names)


if __name__ == "__main__":
    main()
