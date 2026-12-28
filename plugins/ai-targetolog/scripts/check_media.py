#!/usr/bin/env python3
"""AI-таргетолог: предпроверка макетов перед заливкой в Meta.

Использование:
  python3 check_media.py <папка или файлы...> [--json]
  python3 check_media.py <папка или файлы...> --fix <папка-результат>

Что делает:
  - находит картинки (jpg, jpeg, png, gif, webp) и видео (mp4, mov, m4v);
  - определяет размер и пропорцию (картинки без сторонних библиотек, видео через ffprobe, если он есть);
  - раскладывает по форматам: 4:5 лента, 9:16 сторис/Reels, 1:1, 16:9, прочее;
  - собирает пары «лента + сторис» по общему имени макета (суффиксы 4x5, 9x16, feed, story, reels, 1080x1350 и т.п. отбрасываются);
  - пишет проблемы: маленькое разрешение, тяжёлый файл, нет пары, неподдерживаемый формат.

Без --fix ничего не меняет. С --fix пишет новые файлы в отдельную папку (исходники не трогает):
  - почти 4:5 / 9:16 / 1:1 (±3%) → обрезка по центру до точных 1080×1350 / 1080×1920 / 1080×1080;
  - есть 4:5, нет 9:16 → 9:16 собирается из 4:5: макет по центру, сверху и снизу фон в цвет краёв.
Нужен ffmpeg или sips (есть на любом Mac).
"""
import json
import os
import re
import shutil
import struct
import subprocess
import sys

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v"}
IMAGE_MAX_MB = 30
VIDEO_MAX_MB = 4096

# Суффиксы, которые обозначают формат, а не сам макет.
FORMAT_TOKENS = re.compile(
    r"([ _\-\.]*(4x5|4-5|4_5|9x16|9-16|9_16|1x1|16x9|feed|lenta|лента|story|stories|сторис|reels|рилс|"
    r"vertical|vert|square|kvadrat|\d{3,4}x\d{3,4}))+$",
    re.IGNORECASE,
)


def _png_size(f):
    f.seek(16)
    w, h = struct.unpack(">II", f.read(8))
    return w, h


def _gif_size(f):
    f.seek(6)
    w, h = struct.unpack("<HH", f.read(4))
    return w, h


def _jpeg_size(f):
    f.seek(2)
    while True:
        marker = f.read(2)
        if len(marker) < 2 or marker[0] != 0xFF:
            return None
        code = marker[1]
        if code in (0xD8, 0x01) or 0xD0 <= code <= 0xD7:
            continue
        seg_len = struct.unpack(">H", f.read(2))[0]
        if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            f.read(1)
            h, w = struct.unpack(">HH", f.read(4))
            return w, h
        f.seek(seg_len - 2, 1)


def _webp_size(f):
    f.seek(12)
    chunk = f.read(4)
    if chunk == b"VP8 ":
        f.seek(26)
        w, h = struct.unpack("<HH", f.read(4))
        return w & 0x3FFF, h & 0x3FFF
    if chunk == b"VP8L":
        f.seek(21)
        b = f.read(4)
        w = 1 + (((b[1] & 0x3F) << 8) | b[0])
        h = 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
        return w, h
    if chunk == b"VP8X":
        f.seek(24)
        b = f.read(6)
        return 1 + int.from_bytes(b[0:3], "little"), 1 + int.from_bytes(b[3:6], "little")
    return None


def image_size(path):
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            if head.startswith(b"\x89PNG"):
                return _png_size(f)
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return _gif_size(f)
            if head.startswith(b"\xff\xd8"):
                return _jpeg_size(f)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                return _webp_size(f)
    except Exception:
        return None
    return None


def video_info(path):
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        ).stdout
        d = json.loads(out)
        s = d["streams"][0]
        w, h = s["width"], s["height"]
        rot = str(s.get("tags", {}).get("rotate", "")) + "".join(
            str(x.get("rotation", "")) for x in s.get("side_data_list", []) or [])
        if "90" in rot:
            w, h = h, w
        return w, h, float(d.get("format", {}).get("duration") or 0)
    except Exception:
        return None


def ratio_name(w, h):
    r = w / h
    for name, target in (("4:5", 0.8), ("9:16", 0.5625), ("1:1", 1.0), ("16:9", 1.7778), ("4:3", 1.3333), ("3:4", 0.75)):
        if abs(r - target) < 0.02:
            return name
    return f"{w}:{h}"


def base_name(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = FORMAT_TOKENS.sub("", stem).strip(" _-.")
    return stem.lower() or os.path.splitext(os.path.basename(path))[0].lower()


def collect(args):
    files = []
    for a in args:
        a = os.path.expanduser(a)
        if os.path.isdir(a):
            for root, _, names in os.walk(a):
                for n in sorted(names):
                    if not n.startswith("."):
                        files.append(os.path.join(root, n))
        elif os.path.isfile(a):
            files.append(a)
    return files


def check(files):
    items, skipped = [], []
    for p in files:
        ext = os.path.splitext(p)[1].lower()
        mb = os.path.getsize(p) / 1024 / 1024
        if ext in IMAGE_EXT:
            kind = "image"
            size = image_size(p)
            dur = None
        elif ext in VIDEO_EXT:
            kind = "video"
            vi = video_info(p)
            size = vi[:2] if vi else None
            dur = vi[2] if vi else None
        else:
            skipped.append(p)
            continue
        it = {"file": p, "kind": kind, "mb": round(mb, 2), "base": base_name(p), "problems": []}
        if size:
            w, h = size
            it.update(width=w, height=h, ratio=ratio_name(w, h))
            if it["ratio"] == "4:5" and w < 1080:
                it["problems"].append(f"мало пикселей для ленты ({w}x{h}, нужно 1080x1350)")
            if it["ratio"] == "9:16" and w < 1080:
                it["problems"].append(f"мало пикселей для сторис/Reels ({w}x{h}, нужно 1080x1920)")
            if it["ratio"] not in ("4:5", "9:16", "1:1"):
                it["problems"].append(f"пропорция {it['ratio']}: по регламенту лента 4:5, сторис/Reels 9:16")
        else:
            it["ratio"] = "?"
            it["problems"].append("не удалось прочитать размер" + (" (нет ffprobe)" if kind == "video" else ""))
        if dur is not None:
            it["duration_s"] = round(dur, 1)
            if dur > 90:
                it["problems"].append(f"видео {dur:.0f} с: для рекламы 15–30 с, продвигаемое до 90 с")
        if ext == ".webp":
            it["problems"].append("webp: Meta может не принять, сохрани в jpg/png")
        limit = IMAGE_MAX_MB if kind == "image" else VIDEO_MAX_MB
        if mb > limit:
            it["problems"].append(f"файл {mb:.0f} МБ больше лимита Meta {limit} МБ")
        items.append(it)

    groups = {}
    for it in items:
        groups.setdefault(it["base"], []).append(it)
    plan = []
    for base, its in groups.items():
        feed = [i for i in its if i.get("ratio") in ("4:5", "1:1")]
        story = [i for i in its if i.get("ratio") == "9:16"]
        if feed and story:
            mode = "PAC: 4:5 fallback + 9:16 на story/reels"
        elif feed:
            mode = f"один файл {feed[0]['ratio']} (нет 9:16: сторис/Reels Meta обрежет или добавит поля)"
        elif story:
            mode = "только 9:16: в ленте будет обрезан, лучше сделать 4:5"
        else:
            mode = "нет подходящего формата"
        plan.append({
            "maket": base,
            "feed": [i["file"] for i in feed],
            "story": [i["file"] for i in story],
            "kinds": sorted({i["kind"] for i in its}),
            "mode": mode,
        })
    return items, plan, skipped


# ───────────── --fix: точные размеры и 9:16 из 4:5 ─────────────

TARGETS = {"4:5": (1080, 1350), "9:16": (1080, 1920), "1:1": (1080, 1080)}


def _near(w, h):
    r = w / h
    for name, (tw, th) in TARGETS.items():
        if abs(r - tw / th) / (tw / th) < 0.03:
            return name
    return None


def _run(cmd):
    subprocess.run(cmd, check=True, capture_output=True)


def _dominant(pixels):
    """Самый частый цвет (с округлением), чтобы текст у края не портил фон."""
    buckets = {}
    for p in pixels:
        k = tuple(c // 8 for c in p)
        buckets.setdefault(k, []).append(p)
    best = max(buckets.values(), key=len)
    return tuple(sum(c) // len(best) for c in zip(*best))


def edge_color(path, w, h, top, tmp):
    """Цвет фона у верхнего или нижнего края макета."""
    if shutil.which("ffmpeg"):
        y = 0 if top else h - 24
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", f"crop={w}:24:0:{y},scale=108:2",
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        return _dominant([tuple(raw[i:i + 3]) for i in range(0, len(raw) - 2, 3)])
    # sips игнорирует --cropOffset, поэтому уменьшаем весь макет до BMP и читаем крайние строки
    bmp = os.path.join(tmp, "small.bmp")
    _run(["sips", "-s", "format", "bmp", "-z", "100", "80", path, "--out", bmp])
    d = open(bmp, "rb").read()
    off = int.from_bytes(d[10:14], "little")
    bw = int.from_bytes(d[18:22], "little", signed=True)
    bh = int.from_bytes(d[22:26], "little", signed=True)
    bpp = int.from_bytes(d[28:30], "little") // 8
    row = (bw * bpp + 3) // 4 * 4
    bottom_up = bh > 0
    bh = abs(bh)
    rows = range(0, 2) if top else range(bh - 2, bh)
    px = []
    for r in rows:
        file_r = (bh - 1 - r) if bottom_up else r
        start = off + file_r * row
        for x in range(bw):
            b, g, rr = d[start + x * bpp:start + x * bpp + 3]
            px.append((rr, g, b))
    return _dominant(px)


def to_exact(src, w, h, target, dst):
    """Обрезать по центру до точной пропорции и привести к целевому размеру."""
    tw, th = TARGETS[target]
    if w / h > tw / th:
        cw, ch = round(h * tw / th), h
    else:
        cw, ch = w, round(w * th / tw)
    if shutil.which("ffmpeg"):
        _run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", f"crop={cw}:{ch},scale={tw}:{th}", dst])
    else:
        _run(["sips", "-s", "format", "png", "-c", str(ch), str(cw), src, "--out", dst])
        _run(["sips", "-z", str(th), str(tw), dst, "--out", dst])


def story_from_feed(feed_png, dst, tmp):
    """9:16 из 4:5: макет по центру, сверху и снизу фон в цвет краёв макета."""
    top = edge_color(feed_png, 1080, 1350, True, tmp)
    bot = edge_color(feed_png, 1080, 1350, False, tmp)
    diff = sum(abs(a - b) for a, b in zip(top, bot))
    col = tuple((a + b) // 2 for a, b in zip(top, bot)) if diff < 60 else top
    hexcol = "%02X%02X%02X" % col
    if shutil.which("ffmpeg"):
        _run(["ffmpeg", "-v", "error", "-y", "-i", feed_png, "-vf",
              f"pad=1080:1920:0:285:color=0x{hexcol}", dst])
    else:
        _run(["sips", "-p", "1920", "1080", "--padColor", hexcol, feed_png, "--out", dst])
    return diff >= 60


def fix(items, plan, outdir):
    if not (shutil.which("ffmpeg") or shutil.which("sips")):
        sys.exit("Для --fix нужен ffmpeg (или sips на macOS). Установи ffmpeg или попроси дизайнера выгрузить точные размеры.")
    import tempfile
    os.makedirs(outdir, exist_ok=True)
    tmp = tempfile.mkdtemp()
    made, notes = [], []
    by_file = {i["file"]: i for i in items}
    for p in plan:
        base = p["maket"].replace(" ", "-")
        feed_out = None
        for role, files in (("feed", p["feed"]), ("story", p["story"])):
            for f in files[:1]:
                it = by_file[f]
                if it["kind"] != "image" or "width" not in it:
                    notes.append(f"{os.path.basename(f)}: видео и нечитаемые файлы не правлю, проверь вручную")
                    continue
                target = _near(it["width"], it["height"])
                if not target:
                    notes.append(f"{os.path.basename(f)}: {it['width']}x{it['height']} далеко от 4:5/9:16/1:1, нужен дизайнер")
                    continue
                tw, th = TARGETS[target]
                dst = os.path.join(outdir, f"{base}-{tw}x{th}.png")
                to_exact(f, it["width"], it["height"], target, dst)
                made.append(dst)
                if role == "feed" and target == "4:5":
                    feed_out = dst
        if not p["story"] and feed_out:
            dst = os.path.join(outdir, f"{base}-1080x1920.png")
            uneven = story_from_feed(feed_out, dst, tmp)
            made.append(dst)
            notes.append(f"{base}: 9:16 собран из 4:5 (полосы фона сверху и снизу)"
                         + (", края разного цвета — проверь глазами" if uneven else "")
                         + ". Нижние ~20% закрывает интерфейс сторис: покажи человеку перед заливкой")
    shutil.rmtree(tmp, ignore_errors=True)
    return made, notes


def main():
    argv = sys.argv[1:]
    outdir = None
    if "--fix" in argv:
        i = argv.index("--fix")
        outdir = argv[i + 1] if i + 1 < len(argv) else None
        if not outdir:
            sys.exit("--fix <папка для готовых файлов>")
        del argv[i:i + 2]
    args = [a for a in argv if a != "--json"]
    if not args:
        print(__doc__)
        sys.exit(1)
    items, plan, skipped = check(collect(args))
    if outdir:
        made, notes = fix(items, plan, outdir)
        print(f"Готово в {outdir}:")
        for m in made:
            print(" -", os.path.basename(m))
        for n in notes:
            print(" ⚠️", n)
        print("\nПовторная проверка:")
        items, plan, skipped = check(made)
    if "--json" in sys.argv:
        print(json.dumps({"files": items, "makets": plan, "skipped": skipped}, ensure_ascii=False, indent=2))
        return
    print(f"Файлов: {len(items)}, макетов: {len(plan)}\n")
    for it in items:
        dims = f"{it.get('width', '?')}x{it.get('height', '?')}"
        extra = f" {it['duration_s']}с" if "duration_s" in it else ""
        flag = " ⚠️ " + "; ".join(it["problems"]) if it["problems"] else ""
        print(f"- {os.path.basename(it['file'])}: {it['kind']} {dims} {it['ratio']} {it['mb']} МБ{extra}{flag}")
    print("\nМакеты:")
    for p in plan:
        print(f"- {p['maket']}: {p['mode']}")
    if skipped:
        print("\nПропущены (не медиа): " + ", ".join(os.path.basename(s) for s in skipped))


if __name__ == "__main__":
    main()
