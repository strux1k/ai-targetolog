#!/usr/bin/env python3
"""AI-таргетолог: сборка кампаний Meta через Marketing API. Всё создаётся на паузе.

Зачем: коннектор Meta Ads в Claude Code не умеет загружать локальные файлы (LOCAL_FILE
открывает окно, которого в Claude Code нет), загрузка по ссылке включена не во всех
кабинетах, а объекты, собранные через черновик коннектора, ломаются при публикации
(PAC-креатив превращается в template_data, ошибки #1815589, #1772103). Поэтому собираем
«живые» объекты на паузе здесь, а включаем через коннектор после «подтверждаю».

Команды:
  whoami                         проверить токен
  accounts                       кабинеты, доступные токену
  pages <act>                    страницы и Instagram для кабинета
  forms <page_id>                лид-формы страницы (ID, статус, вопросы)
  images <act> [--name X] [--limit N]   медиатека кабинета (сначала ищи там)
  upload <act> <файлы...>        картинки → hash, видео → video_id
  video-status <video_id>
  build <spec.json> [--dry-run]  собрать кампанию по спецификации (references/08-build-recipe.md)
  issues <act> <campaign_id>     статусы и ошибки показа после сборки
  adset <adset_id>               настройки рабочей группы (таргетинг, DSA, региональные данные) для копирования в spec

Ограничения (зашиты, не обходить): кампания создаётся только PAUSED; нет команд
включения, изменения бюджета, остановки и удаления. Это делается через коннектор
(ads_activate_entity / ads_update_entity) после «подтверждаю» человека.

Токен: META_ACCESS_TOKEN в окружении или в ~/.ai-targetolog/.env.
"""
import hashlib
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from check_media import image_size  # noqa: E402

HOME = os.path.expanduser(os.environ.get("AI_TARGETOLOG_HOME", "~/.ai-targetolog"))
CHANGELOG = os.path.join(HOME, "changelog.jsonl")

# Валюты, где Meta считает деньги без копеек (offset 1). Для остальных сумма × 100.
ZERO_DECIMAL = {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}

EU = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV",
      "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"}

# Регламент: AI-улучшения креатива выключены. Неизвестные кабинету фичи выкидываются при ошибке.
DOF_FEATURES = ["image_touchups", "text_optimizations", "image_brightness_and_contrast", "enhance_cta",
                "image_templates", "image_animation", "add_text_overlay", "image_uncrop",
                "description_automation", "site_extensions"]
DOF_VIDEO_EXTRA = ["video_auto_crop"]

# Регламент: лента + сторис + Reels, без Audience Network, Messenger, Threads.
# IG explore в таргетинге группы на Graph v26 запрещён (ошибка 2490589), оставляем explore_home.
PLACEMENTS = {
    "publisher_platforms": ["facebook", "instagram"],
    "facebook_positions": ["feed", "profile_feed", "story", "facebook_reels"],
    "instagram_positions": ["stream", "profile_feed", "explore_home", "story", "reels"],
}
FEED_RULE = {"publisher_platforms": ["facebook", "instagram"], "facebook_positions": ["feed", "profile_feed"],
             "instagram_positions": ["stream", "profile_feed", "explore", "explore_home"]}
STORY_RULE = {"publisher_platforms": ["facebook", "instagram"], "facebook_positions": ["story", "facebook_reels"],
              "instagram_positions": ["story", "reels"]}

LEAD_LINK = "http://fb.me/"

KNOWN_ERRORS = {
    "3858817": "нужны данные рекламодателя для регулируемых стран (Таиланд и др.): regional_regulated_categories + regional_regulation_identities",
    "3858763": "нужны regional_regulated_categories / regional_regulation_identities (Таиланд, Испания-финуслуги и т.п.)",
    "3858765": "нужны regional_regulated_categories / regional_regulation_identities",
    "3858634": "не указан рекламодатель (DSA или региональные данные)",
    "2490589": "плейсмент Instagram explore нельзя в таргетинге группы, оставь explore_home",
    "1885183": "приложение токена в режиме разработки: креативы со ссылкой на сайт не создаются. Переведи приложение в Live или создай этот креатив через коннектор (ads_create_creative с placement_customizations)",
    "1815589": "заголовок/описание в CTA не поддерживаются: так бывает, если креатив собран через черновик коннектора. Собери креатив здесь",
    "1892181": "не приняты условия лид-форм или нет доступа pages_manage_ads к странице",
    "1815089": "не приняты условия лид-форм на странице",
}


# ───────────────────────── токен и HTTP ─────────────────────────

def _load_env():
    # Сначала личный файл, потом папка данных: она может быть общей на команду.
    for path in (os.path.expanduser("~/.ai-targetolog/.env"), os.path.join(HOME, ".env")):
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                v = v.strip().strip('"').strip("'")
                if v:
                    os.environ.setdefault(k.strip(), v)


_load_env()
TOKEN = os.environ.get("META_ACCESS_TOKEN", "")
VERSION = os.environ.get("META_API_VERSION", "v26.0")
GRAPH = f"https://graph.facebook.com/{VERSION}"
GRAPH_VIDEO = f"https://graph-video.facebook.com/{VERSION}"


class MetaError(Exception):
    def __init__(self, err):
        self.err = err if isinstance(err, dict) else {"message": str(err)}
        super().__init__(self.describe())

    def describe(self):
        e = self.err
        parts = [e.get("message", "")]
        if e.get("error_user_title"):
            parts.append(e["error_user_title"])
        if e.get("error_user_msg"):
            parts.append(e["error_user_msg"])
        code = f"code {e.get('code')}" + (f"/{e.get('error_subcode')}" if e.get("error_subcode") else "")
        hint = KNOWN_ERRORS.get(str(e.get("error_subcode") or "")) or KNOWN_ERRORS.get(str(e.get("code") or ""))
        s = " · ".join(p for p in parts if p) + f" ({code})"
        if hint:
            s += f"\n  → {hint}"
        if e.get("fbtrace_id"):
            s += f"\n  fbtrace_id {e['fbtrace_id']}"
        return s


def _need_token():
    if not TOKEN:
        sys.exit("Нет токена Meta. Положи META_ACCESS_TOKEN=... в " + "~/.ai-targetolog/.env"
                 + " (как получить: README плагина, раздел «Токен Marketing API»).")


def _encode(params):
    out = {}
    for k, v in params.items():
        if v is None:
            continue
        out[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list, bool)) else str(v)
    return out


def _request(method, url, params=None, files=None, retries=2):
    _need_token()
    base, params = url, dict(params or {})
    params["access_token"] = TOKEN
    data, headers = None, {}
    if method == "GET":
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(_encode(params))
    elif files:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in _encode(params).items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        for k, path in files.items():
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            fname = os.path.basename(path).encode("ascii", "ignore").decode() or "file"
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n"
                     f"Content-Type: {ctype}\r\n\r\n").encode()
            with open(path, "rb") as f:
                body += f.read()
            body += b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        data, headers = body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    else:
        data = urllib.parse.urlencode(_encode(params)).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error", {})
        except Exception:
            err = {"message": f"HTTP {e.code}"}
        if retries and (err.get("is_transient") or err.get("code") in (1, 2, 4, 17, 341)):
            time.sleep(3)
            params.pop("access_token", None)
            return _request(method, base, params, files, retries - 1)
        raise MetaError(err)


def get(path, **params):
    return _request("GET", f"{GRAPH}/{path}", params)


def post(path, params, files=None, video=False):
    return _request("POST", f"{GRAPH_VIDEO if video else GRAPH}/{path}", params, files)


def get_all(path, limit=500, **params):
    out, res = [], get(path, limit=min(limit, 100), **params)
    while True:
        out += res.get("data", [])
        nxt = res.get("paging", {}).get("next")
        if not nxt or len(out) >= limit:
            return out[:limit]
        with urllib.request.urlopen(nxt, timeout=120) as r:
            res = json.loads(r.read().decode())


def act(a):
    a = str(a).strip()
    return a if a.startswith("act_") else f"act_{a}"


def log(tool, account, inp, result):
    entry = {
        "ts": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "user": os.environ.get("USER", ""), "session": os.environ.get("CLAUDE_SESSION_ID", ""),
        "tool": f"meta.py:{tool}", "account": str(account).replace("act_", ""),
        "input": inp, "result": json.dumps(result, ensure_ascii=False)[:600],
    }
    os.makedirs(HOME, exist_ok=True)
    with open(CHANGELOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=1))


# ───────────────────────── чтение ─────────────────────────

def cmd_whoami(_):
    me = get("me", fields="id,name")
    try:
        perms = [p["permission"] for p in get("me/permissions").get("data", []) if p.get("status") == "granted"]
    except MetaError:
        perms = []
    need = {"ads_management", "ads_read", "business_management", "pages_show_list", "pages_read_engagement",
            "pages_manage_ads", "leads_retrieval"}
    out({"id": me.get("id"), "name": me.get("name"), "api": VERSION, "permissions": perms,
         "missing": sorted(need - set(perms)) if perms else "не удалось прочитать (системный пользователь — это нормально)"})


def cmd_accounts(_):
    rows = get_all("me/adaccounts", fields="account_id,name,currency,timezone_name,account_status,disable_reason")
    out([{k: r.get(k) for k in ("account_id", "name", "currency", "timezone_name", "account_status")} for r in rows])


def cmd_pages(args):
    a = act(args[0])
    pages = get_all(f"{a}/promote_pages", fields="id,name,instagram_business_account{id,username}")
    out([{"page_id": p["id"], "name": p.get("name"),
          "instagram_user_id": (p.get("instagram_business_account") or {}).get("id"),
          "instagram": (p.get("instagram_business_account") or {}).get("username")} for p in pages])


def cmd_forms(args):
    page = args[0]
    ptoken = get(page, fields="access_token").get("access_token")
    if not ptoken:
        sys.exit("Нет доступа к токену страницы: токену нужен pages_manage_ads / доступ к странице.")
    url = (f"{GRAPH}/{page}/leadgen_forms?" + urllib.parse.urlencode({
        "access_token": ptoken, "limit": 100,
        "fields": "id,name,status,created_time,locale,questions{type,label}"}))
    with urllib.request.urlopen(url, timeout=120) as r:
        rows = json.loads(r.read().decode()).get("data", [])
    out([{"id": f["id"], "name": f.get("name"), "status": f.get("status"), "created": f.get("created_time", "")[:10],
          "questions": [q.get("label") or q.get("type") for q in f.get("questions", [])]} for f in rows])


def cmd_images(args):
    a, name, limit = act(args[0]), None, 50
    if "--name" in args:
        name = args[args.index("--name") + 1].lower()
    if "--limit" in args:
        limit = int(args[args.index("--limit") + 1])
    rows = get_all(f"{a}/adimages", limit=1000, fields="hash,name,width,height,created_time,status")
    rows = [r for r in rows if not name or name in (r.get("name") or "").lower()]
    rows.sort(key=lambda r: r.get("created_time", ""), reverse=True)
    out([{"hash": r["hash"], "name": r.get("name"), "size": f"{r.get('width')}x{r.get('height')}",
          "created": r.get("created_time", "")[:16]} for r in rows[:limit]])


def video_status(vid):
    r = get(vid, fields="status,length,picture,thumbnails{uri,is_preferred,width,height}")
    st = (r.get("status") or {}).get("video_status")
    thumbs = (r.get("thumbnails") or {}).get("data", [])
    pref = next((t for t in thumbs if t.get("is_preferred")), thumbs[0] if thumbs else None)
    return {"video_id": vid, "status": st, "length": r.get("length"),
            "thumbnail": (pref or {}).get("uri") or r.get("picture")}


def cmd_video_status(args):
    out(video_status(args[0]))


def cmd_adset(args):
    r = get(args[0], fields="name,campaign_id,optimization_goal,destination_type,promoted_object,targeting,"
                            "attribution_spec,dsa_beneficiary,dsa_payor,regional_regulated_categories,"
                            "regional_regulation_identities,daily_budget,bid_strategy")
    out(r)


def manager_url(a, cid):
    return f"https://adsmanager.facebook.com/adsmanager/manage/campaigns?act={a.replace('act_', '')}&selected_campaign_ids={cid}"


def issues(a, cid):
    camp = get(cid, fields="name,status,effective_status,daily_budget,issues_info")
    adsets = get_all(f"{cid}/adsets", fields="id,name,status,effective_status,daily_budget,issues_info,start_time")
    ads = get_all(f"{cid}/ads", fields="id,name,status,effective_status,issues_info,ad_review_feedback,adset_id")
    problems = []
    for o in [camp] + adsets + ads:
        for i in o.get("issues_info") or []:
            problems.append({"id": o.get("id", cid), "name": o.get("name"), "level": i.get("level"),
                             "error": i.get("error_summary") or i.get("error_message"), "code": i.get("error_code")})
        if o.get("ad_review_feedback"):
            problems.append({"id": o["id"], "name": o.get("name"), "review": o["ad_review_feedback"]})
    return {"campaign": {"id": cid, "name": camp.get("name"), "status": camp.get("status"),
                      "effective_status": camp.get("effective_status"), "ads_manager": manager_url(a, cid)},
         "adsets": [{k: s.get(k) for k in ("id", "name", "status", "effective_status", "daily_budget", "start_time")} for s in adsets],
         "ads": [{k: x.get(k) for k in ("id", "name", "status", "effective_status", "adset_id")} for x in ads],
         "problems": problems}


def cmd_issues(args):
    out(issues(act(args[0]), args[1]))


# ───────────────────────── загрузка ─────────────────────────

VIDEO_EXT = {".mp4", ".mov", ".m4v"}


def upload_image(a, path):
    r = post(f"{a}/adimages", {}, files={"filename": path})
    img = next(iter(r.get("images", {}).values()))
    log("upload_image", a, {"file": os.path.basename(path)}, {"hash": img.get("hash")})
    return {"file": path, "hash": img["hash"], "size": f"{img.get('width')}x{img.get('height')}"}


def upload_video(a, path, wait=True):
    r = post(f"{a}/advideos", {"name": os.path.basename(path)}, files={"source": path}, video=True)
    vid = r["id"]
    log("upload_video", a, {"file": os.path.basename(path)}, {"video_id": vid})
    st = video_status(vid)
    t0 = time.time()
    while wait and st["status"] != "ready" and time.time() - t0 < 600:
        if st["status"] == "error":
            raise MetaError({"message": f"Meta не смогла обработать видео {path}"})
        time.sleep(10)
        st = video_status(vid)
    st["file"] = path
    return st


def cmd_upload(args):
    a, res = act(args[0]), []
    for p in args[1:]:
        p = os.path.expanduser(p)
        res.append(upload_video(a, p) if os.path.splitext(p)[1].lower() in VIDEO_EXT else upload_image(a, p))
    out(res)


# ───────────────────────── сборка ─────────────────────────

def money(amount, currency):
    return int(round(float(amount) * (1 if currency in ZERO_DECIMAL else 100)))


def start_time(value, tz_name):
    if not value:
        return None
    if value != "tomorrow":
        return value
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    d = datetime.now(tz) + timedelta(days=1)
    return d.replace(hour=0, minute=1, second=0, microsecond=0).isoformat()


def _merge(base, extra):
    r = json.loads(json.dumps(base or {}))
    for k, v in (extra or {}).items():
        r[k] = v
    return r


def check_dims(path, role):
    sz = image_size(path)
    if not sz:
        return f"{os.path.basename(path)}: не удалось прочитать размер"
    w, h = sz
    want = {"feed": [(4, 5), (1, 1)], "story": [(9, 16)]}[role]
    if not any(abs(w / h - x / y) < 0.005 for x, y in want) or w < 1080:
        need = "1080×1350 (или 1080×1080)" if role == "feed" else "1080×1920"
        return (f"{os.path.basename(path)}: {w}×{h}, а нужно ровно {need}. Не ровные пропорции = "
                "«объявление не показывается в месте размещения». Прогони check_media.py --fix")
    return None


class Builder:
    def __init__(self, spec_path, dry):
        self.spec_path = spec_path
        self.spec = json.load(open(spec_path, encoding="utf-8"))
        self.dry = dry
        self.state_path = os.path.splitext(spec_path)[0] + ".state.json"
        self.state = json.load(open(self.state_path)) if os.path.exists(self.state_path) else {}
        for k in ("media", "creatives", "adsets", "ads"):
            self.state.setdefault(k, {})
        self.a = act(self.spec["account"])
        self.base_dir = os.path.dirname(os.path.abspath(spec_path))

    # ── служебное
    def save(self):
        if not self.dry:
            json.dump(self.state, open(self.state_path, "w"), ensure_ascii=False, indent=1)

    def create(self, edge, params, what, video=False):
        if self.dry:
            print(f"\n[dry-run] POST {self.a}/{edge} · {what}")
            print(json.dumps(params, ensure_ascii=False, indent=1))
            return {"id": f"DRY_{edge}_{len(json.dumps(params)) % 10000}"}
        r = post(f"{self.a}/{edge}", params, video=video)
        log(f"create_{edge}", self.a, {"what": what, **{k: v for k, v in params.items() if k not in ("object_story_spec", "asset_feed_spec")}}, r)
        return r

    # ── проверки до любых записей
    def validate(self):
        s, errs, soft = self.spec, [], []
        self.warnings = []
        for k in ("account", "page_id", "campaign", "adsets", "makets"):
            if k not in s:
                errs.append(f"нет поля {k}")
        if errs:
            return errs
        c = s["campaign"]
        if str(c.get("status", "PAUSED")).upper() != "PAUSED":
            errs.append("кампания создаётся только PAUSED; включение — через коннектор после «подтверждаю»")
        cbo = c.get("daily_budget") is not None
        keys = {m["key"] for m in s["makets"]}
        cd = s.get("creative_defaults", {})
        for m in s["makets"]:
            if not m.get("feed"):
                errs.append(f"макет {m['key']}: нет feed (4:5)")
            for role in ("feed", "story"):
                v = m.get(role)
                if v and not str(v).startswith(("hash:", "video:")):
                    p = self.path(v)
                    if not os.path.exists(p):
                        errs.append(f"макет {m['key']}: файла нет {p}")
                    elif os.path.splitext(p)[1].lower() not in VIDEO_EXT:
                        e = check_dims(p, role)
                        if e:
                            errs.append(e)
            link = m.get("link_url", cd.get("link_url"))
            form = m.get("lead_form_id", cd.get("lead_form_id"))
            if not link and not form:
                errs.append(f"макет {m['key']}: нет link_url или lead_form_id")
            for t in (m.get("message", cd.get("message", "")), m.get("headline", cd.get("headline", ""))):
                if t and t.upper() == t and len([ch for ch in t if ch.isalpha()]) > 12:
                    errs.append(f"макет {m['key']}: текст целиком капсом уходит на ручную проверку: «{t[:40]}…»")
        names = set()
        for i, aset in enumerate(s["adsets"]):
            if aset.get("name") in names:
                errs.append(f"повтор имени группы {aset.get('name')}")
            names.add(aset.get("name"))
            if cbo and aset.get("daily_budget"):
                errs.append(f"группа {aset['name']}: при бюджете на кампании (CBO) бюджет группы не ставится")
            if not cbo and not aset.get("daily_budget"):
                errs.append(f"группа {aset['name']}: нет daily_budget (ABO)")
            for k in aset.get("ads", []):
                if k not in keys:
                    errs.append(f"группа {aset['name']}: нет макета {k}")
            if len(aset.get("ads", [])) < 3:
                soft.append(f"группа {aset['name']}: меньше 3 объявлений (регламент: 3–4 на группу)")
            t = _merge(s.get("adset_defaults", {}).get("targeting"), aset.get("targeting"))
            geo = set((t.get("geo_locations") or {}).get("countries", []))
            d = _merge(s.get("adset_defaults"), aset)
            if geo & EU and not (d.get("dsa_beneficiary") and d.get("dsa_payor")):
                errs.append(f"группа {aset['name']}: гео в ЕС ({', '.join(sorted(geo & EU))}), нужны dsa_beneficiary и dsa_payor (юрлицо клиента)")
            if {"RU", "BY"} & geo:
                errs.append(f"группа {aset['name']}: РФ и Беларусь не таргетируем")
            if "explore" in (t.get("instagram_positions") or []):
                errs.append(f"группа {aset['name']}: instagram explore в таргетинге запрещён (2490589), оставь explore_home")
        if len(s["adsets"]) < 2:
            soft.append("меньше 2 групп в кампании (регламент: минимум 2)")
        # Структуру (≥2 групп, ≥2 объявлений в группе) можно осознанно нарушить по решению человека:
        # поле "regulation_override": "<причина>". Исключение печатается и пишется в журнал.
        # Остальные проверки (DSA, РФ/BY, PAUSED, капс, explore) исключений не имеют.
        if str(s.get("regulation_override") or "").strip():
            self.warnings = soft
        else:
            errs.extend(soft)
        return errs

    def path(self, v):
        v = os.path.expanduser(str(v))
        return v if os.path.isabs(v) else os.path.join(self.base_dir, v)

    # ── медиа
    def media(self, v):
        """→ ('image', hash) | ('video', id, thumb)."""
        v = str(v)
        if v.startswith("hash:"):
            return ("image", v[5:])
        if v.startswith("video:"):
            vid = v[6:]
            st = video_status(vid) if not self.dry else {"status": "ready", "thumbnail": "DRY_THUMB"}
            if st["status"] != "ready":
                raise MetaError({"message": f"видео {vid} ещё не готово: {st['status']}"})
            return ("video", vid, st["thumbnail"])
        p = self.path(v)
        key = hashlib.sha1(open(p, "rb").read()).hexdigest()
        if key in self.state["media"]:
            return tuple(self.state["media"][key])
        if os.path.splitext(p)[1].lower() in VIDEO_EXT:
            if self.dry:
                return ("video", f"DRY_VIDEO_{os.path.basename(p)}", "DRY_THUMB")
            st = upload_video(self.a, p)
            m = ("video", st["video_id"], st["thumbnail"])
        else:
            if self.dry:
                return ("image", f"DRY_HASH_{os.path.basename(p)}")
            m = ("image", upload_image(self.a, p)["hash"])
        self.state["media"][key] = list(m)
        self.save()
        return m

    # ── креатив
    def creative(self, m):
        key = m["key"]
        if key in self.state["creatives"]:
            return self.state["creatives"][key]
        s, cd = self.spec, self.spec.get("creative_defaults", {})
        g = lambda f, d=None: m.get(f, cd.get(f, d))  # noqa: E731
        form = g("lead_form_id")
        link = LEAD_LINK if form else g("link_url")
        cta = g("cta", "LEARN_MORE")
        msg, title, desc = g("message", ""), g("headline", ""), g("description", "")
        feed = self.media(m["feed"])
        story = self.media(m["story"]) if m.get("story") else None
        is_video = feed[0] == "video"
        feats = DOF_FEATURES + (DOF_VIDEO_EXTRA if is_video else [])
        params = {"name": g("creative_name") or f"{m.get('name', key)}"}
        oss = {"page_id": s["page_id"]}
        if s.get("instagram_user_id"):
            oss["instagram_user_id"] = s["instagram_user_id"]
        if g("url_tags") and not form:
            params["url_tags"] = g("url_tags")

        if story:
            if story[0] != feed[0]:
                raise MetaError({"message": f"макет {key}: лента и сторис должны быть одного типа (обе картинки или оба видео)"})
            lab = lambda n: [{"name": f"{n}_feed"}, {"name": f"{n}_story"}]  # noqa: E731
            afs = {"optimization_type": "PLACEMENT", "ad_formats": ["SINGLE_VIDEO" if is_video else "SINGLE_IMAGE"],
                   "call_to_action_types": [cta],
                   "bodies": [{"text": msg, "adlabels": lab("body")}],
                   "titles": [{"text": title, "adlabels": lab("title")}],
                   "descriptions": [{"text": desc}],
                   "link_urls": [{"website_url": link, "display_url": "", "adlabels": lab("link")}]}
            if form:
                afs["call_to_actions"] = [{"type": cta, "value": {"lead_gen_form_id": form}}]
            if is_video:
                afs["videos"] = [{"video_id": feed[1], "thumbnail_url": feed[2], "adlabels": [{"name": "media_feed"}]},
                                 {"video_id": story[1], "thumbnail_url": story[2], "adlabels": [{"name": "media_story"}]}]
            else:
                afs["images"] = [{"hash": feed[1], "adlabels": [{"name": "media_feed"}]},
                                 {"hash": story[1], "adlabels": [{"name": "media_story"}]}]
            mlab = "video_label" if is_video else "image_label"
            afs["asset_customization_rules"] = [
                {"priority": 1, mlab: {"name": "media_feed"}, "body_label": {"name": "body_feed"},
                 "title_label": {"name": "title_feed"}, "link_url_label": {"name": "link_feed"},
                 "customization_spec": FEED_RULE},
                {"priority": 2, mlab: {"name": "media_story"}, "body_label": {"name": "body_story"},
                 "title_label": {"name": "title_story"}, "link_url_label": {"name": "link_story"},
                 "customization_spec": STORY_RULE}]
            params["asset_feed_spec"] = afs
        else:
            value = {"lead_gen_form_id": form, "link": LEAD_LINK} if form else {"link": link}
            if is_video:
                vd = {"video_id": feed[1], "image_url": feed[2], "message": msg, "title": title,
                      "call_to_action": {"type": cta, "value": value}}
                if desc:
                    vd["link_description"] = desc
                oss["video_data"] = vd
            else:
                ld = {"link": link, "message": msg, "name": title, "image_hash": feed[1],
                      "call_to_action": {"type": cta, "value": value}}
                if desc:
                    ld["description"] = desc
                oss["link_data"] = ld
        params["object_story_spec"] = oss

        # AI-улучшения выключены; если кабинет не знает какую-то фичу — выкидываем её и пробуем снова
        for _ in range(len(feats)):
            params["degrees_of_freedom_spec"] = {"creative_features_spec": {f: {"enroll_status": "OPT_OUT"} for f in feats}}
            try:
                r = self.create("adcreatives", params, f"креатив {key}")
                break
            except MetaError as e:
                bad = [f for f in feats if f in json.dumps(e.err)]
                if not bad:
                    raise
                feats = [f for f in feats if f not in bad]
        cid = r["id"]
        self.state["creatives"][key] = cid
        self.save()
        return cid

    # ── всё дерево
    def run(self):
        errs = self.validate()
        if errs:
            print("Спецификация не прошла проверку, в кабинете ничего не создано:")
            for e in errs:
                print(" -", e)
            sys.exit(1)
        if self.warnings:
            reason = str(self.spec.get("regulation_override")).strip()
            print(f"Исключение из регламента по решению человека (regulation_override: «{reason}»):")
            for w in self.warnings:
                print(" -", w)
            if not self.dry:
                log("regulation_override", self.a, {"campaign": self.spec["campaign"].get("name"), "reason": reason},
                    {"waived": self.warnings})
        s = self.spec
        if self.dry:
            accinfo = {"currency": s.get("currency", "EUR"), "timezone_name": s.get("timezone", "Europe/Madrid")}
        else:
            accinfo = get(self.a, fields="currency,timezone_name,account_status,name")
            if accinfo.get("account_status") != 1:
                sys.exit(f"Кабинет {accinfo.get('name')} не активен (account_status={accinfo.get('account_status')}). Сборку не начинаю.")
        cur, tz = accinfo["currency"], accinfo["timezone_name"]
        res = {"account": self.a, "currency": cur}

        # 1. креативы (до кампании: ошибки медиа и текста ловим раньше, чем появятся пустые кампании)
        for m in s["makets"]:
            self.creative(m)
        res["creatives"] = dict(self.state["creatives"])

        # 2. кампания
        c = s["campaign"]
        if "campaign" not in self.state:
            cp = {"name": c["name"], "objective": c.get("objective", "OUTCOME_LEADS"), "buying_type": "AUCTION",
                  "special_ad_categories": c.get("special_ad_categories", []), "status": "PAUSED"}
            if c.get("special_ad_category_country"):
                cp["special_ad_category_country"] = c["special_ad_category_country"]
            if c.get("daily_budget") is not None:
                cp["daily_budget"] = money(c["daily_budget"], cur)
                cp["bid_strategy"] = "LOWEST_COST_WITHOUT_CAP"
            else:
                cp["is_adset_budget_sharing_enabled"] = False
            self.state["campaign"] = self.create("campaigns", cp, "кампания")["id"]
            self.save()
        camp = self.state["campaign"]
        res["campaign"] = camp

        # 3. группы и объявления
        d0 = s.get("adset_defaults", {})
        st = s.get("status", {})
        res["adsets"], res["ads"] = {}, {}
        for aset in s["adsets"]:
            d = _merge(d0, aset)
            name = aset["name"]
            if name not in self.state["adsets"]:
                t = _merge(d0.get("targeting"), aset.get("targeting"))
                if d.get("placements", "regulation") != "auto" and "publisher_platforms" not in t:
                    t.update(PLACEMENTS)
                ap = {"campaign_id": camp, "name": name, "billing_event": "IMPRESSIONS",
                      "optimization_goal": d.get("optimization_goal", "LEAD_GENERATION"),
                      "targeting": t, "status": st.get("adsets", "ACTIVE")}
                for k in ("destination_type", "promoted_object", "attribution_spec", "dsa_beneficiary", "dsa_payor",
                          "regional_regulated_categories", "regional_regulation_identities"):
                    if d.get(k):
                        ap[k] = d[k]
                if ap["optimization_goal"] == "LEAD_GENERATION":
                    ap.setdefault("destination_type", "ON_AD")
                    ap.setdefault("promoted_object", {"page_id": s["page_id"]})
                if aset.get("daily_budget"):
                    ap["daily_budget"] = money(aset["daily_budget"], cur)
                    ap["bid_strategy"] = "LOWEST_COST_WITHOUT_CAP"
                stt = start_time(d.get("start"), tz)
                if stt:
                    ap["start_time"] = stt
                self.state["adsets"][name] = self.create("adsets", ap, f"группа {name}")["id"]
                self.save()
            sid = self.state["adsets"][name]
            res["adsets"][name] = sid
            for k in aset.get("ads", []):
                m = next(x for x in s["makets"] if x["key"] == k)
                akey = f"{name}::{k}"
                if akey not in self.state["ads"]:
                    adp = {"name": m.get("name", k), "adset_id": sid, "status": st.get("ads", "ACTIVE"),
                           "creative": {"creative_id": self.state["creatives"][k]}}
                    self.state["ads"][akey] = self.create("ads", adp, f"объявление {akey}")["id"]
                    self.save()
                res["ads"][akey] = self.state["ads"][akey]
        res["ads_manager"] = manager_url(self.a, camp)
        if not self.dry:
            time.sleep(5)
            try:
                res["problems"] = issues(self.a, camp)["problems"]
            except MetaError as e:
                res["problems"] = f"не удалось прочитать: {e.describe()}"
        res["next"] = (f"Кампания {camp} на паузе, группы и объявления внутри готовы. Через пару минут ещё раз: meta.py issues {self.a} {camp}. "
                       "Включение: коннектор ads_activate_entity (entity_type=campaign) только после «подтверждаю».")
        out(res)


def cmd_build(args):
    dry = "--dry-run" in args
    spec = [a for a in args if not a.startswith("--")][0]
    try:
        Builder(spec, dry).run()
    except MetaError as e:
        print("Meta вернула ошибку, сборка остановлена. Созданное сохранено в .state.json, повторный запуск продолжит с места остановки:")
        print(" ", e.describe())
        sys.exit(1)


COMMANDS = {"whoami": cmd_whoami, "accounts": cmd_accounts, "pages": cmd_pages, "forms": cmd_forms,
            "images": cmd_images, "upload": cmd_upload, "video-status": cmd_video_status,
            "build": cmd_build, "issues": cmd_issues, "adset": cmd_adset}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(1)
    try:
        COMMANDS[sys.argv[1]](sys.argv[2:])
    except MetaError as e:
        print("Ошибка Meta:", e.describe())
        sys.exit(1)
