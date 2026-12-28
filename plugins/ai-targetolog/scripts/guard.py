#!/usr/bin/env python3
"""AI-таргетолог: защита рекламных кабинетов.

Режимы (первый аргумент):
  plan     — CLI для агента: фиксирует план денежных изменений (JSON на stdin или файл)
             в $AI_HOME/.pending-plan.json и печатает таблицу, которую агент показывает человеку.
  approve  — UserPromptSubmit: если человек ответил «подтверждаю / да / давай / запускай…»
             и есть свежий зафиксированный план, подтверждение привязывается к объектам
             и значениям этого плана. Без плана «да» ничего не открывает.
             Прямая просьба выключить или поставить на паузу разрешает только паузу.
  guard    — PreToolUse: действие с деньгами и статусами пропускаем, только если оно есть
             в подтверждённом плане (тот же объект, те же поля и значения) и подтверждению
             не больше APPROVAL_WINDOW_MIN минут. Удаление (status=DELETED) запрещено всегда.
             Внутри субагента денежные действия запрещены: он возвращает план.
  bash     — PreToolUse для Bash: запрещаем писать в Marketing API в обход scripts/meta.py
             и трогать служебные файлы защиты.
  files    — PreToolUse для Write/Edit: запрещаем править служебные файлы защиты.
  log      — PostToolUse: пишем каждое изменение в кабинете в журнал changelog.jsonl.

Данные лежат в $AI_TARGETOLOG_HOME (по умолчанию ~/.ai-targetolog).
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

HOME = os.path.expanduser(os.environ.get("AI_TARGETOLOG_HOME", "~/.ai-targetolog"))
APPROVALS = os.path.join(HOME, ".approvals.json")
PENDING = os.path.join(HOME, ".pending-plan.json")
CHANGELOG = os.path.join(HOME, "changelog.jsonl")
APPROVAL_WINDOW_MIN = int(os.environ.get("AI_TARGETOLOG_APPROVAL_MIN", "20"))
PLAN_MAX_AGE_MIN = int(os.environ.get("AI_TARGETOLOG_PLAN_MIN", "60"))
GUARD_FILES = re.compile(r"\.(approvals|pending-plan)\.json")

# Слова, которыми человек подтверждает план. Проверяем начало сообщения.
APPROVE_START = re.compile(
    r"^\s*(да|ок|окей|ok|okay|yes|go|го|давай|давайте|погнали|поехали|запускай|запускаем|включай|включаем|"
    r"публикуй|опубликуй|публикуем|применяй|применяем|делай|делаем|можно|согласен|согласна|подтверждаю|"
    r"одобряю|approve|верно|все верно|всё верно|все отлично|всё отлично|отлично|супер|ага|угу)\b",
    re.IGNORECASE,
)
APPROVE_ANYWHERE = re.compile(r"\b(подтверждаю|одобряю|approve[d]?)\b", re.IGNORECASE)
NEGATION = re.compile(r"\b(не|нет|стоп|stop|отмена|подожди|погоди|сначала|потом)\b", re.IGNORECASE)
# «не подтверждаю», «подтверждаю, но…», «подтверждаю?»: слово есть, а согласия нет. В пределах одной фразы.
APPROVE_REFUSED = re.compile(
    r"\b(не|нет|ни|но|not|don'?t|but|stop|стоп|отмена|подожди|погоди)\b[^.!?\n]{0,40}\b(подтверждаю|одобряю|approve[d]?)\b"
    r"|\b(подтверждаю|одобряю|approve[d]?)\b[^.!?\n]{0,40}(\?|\b(не|но|потом|позже|not|but|later)\b)",
    re.IGNORECASE,
)
# Прямая просьба выключить: разрешает только паузу (денег это не тратит).
PAUSE_REQUEST = re.compile(
    r"\b(выключи\w*|отключи\w*|останови\w*|приостанови\w*|стопни\w*|выруби\w*|на паузу|поставь\w* на паузу|pause)\b",
    re.IGNORECASE,
)

# Поля update_entity, которые влияют на деньги и доставку.
MONEY_FIELDS = {
    "status", "daily_budget", "lifetime_budget", "spend_cap", "bid_amount",
    "bid_strategy", "bid_constraints", "daily_spend_cap", "lifetime_spend_cap",
    "daily_min_spend_target", "lifetime_min_spend_target", "budget_schedule_specs",
    "end_time", "stop_time", "start_time",
}

# Инструменты, которые всегда требуют подтверждения.
ALWAYS_GATED = re.compile(
    r"__ads_(activate_entity|boost_ig_post|creative_delete|delete_custom_audience|"
    r"catalog_delete_product|catalog_product_feed_delete|catalog_product_feed_delete_rule|"
    r"catalog_product_set_delete|catalog_event_source_disconnect|pixel_event_delete|"
    r"pixel_parameter_delete|update_custom_audience_users)$"
)

PLAN_HELP = (
    "Зафиксируй план командой `python3 \"$S/guard.py\" plan` (JSON на stdin), покажи человеку таблицу, "
    "которую она напечатает, и попроси ответить «подтверждаю». Формат плана: "
    "{\"items\": [{\"action\": \"update\", \"account\": \"<ad_account_id>\", \"entity_type\": \"ad_set\", "
    "\"entity_id\": \"<id>\", \"name\": \"<имя>\", \"fields\": {\"daily_budget\": 3000}, "
    "\"was\": \"25 €\", \"why\": \"…\", \"rule\": \"…\"}]}. "
    "action: update (поля update_entity, бюджеты в центах как в API), activate (ads_activate_entity, "
    "при публикации черновика перечисли object_ids), discard (сброс черновика) или имя инструмента "
    "без префикса (boost_ig_post, creative_delete…)."
)


def _read_stdin():
    try:
        return json.load(sys.stdin)
    except Exception:
        return {}


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _save_approvals(data):
    os.makedirs(HOME, exist_ok=True)
    now = time.time()
    data = {k: v for k, v in data.items() if isinstance(v, dict) and now - v.get("ts", 0) < 86400}
    with open(APPROVALS, "w") as f:
        json.dump(data, f, ensure_ascii=False)


def _deny(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False))
    sys.exit(0)


def _norm(v):
    """Значения сравниваем без учёта типа: 3000 == "3000" == 3000.0, paused == PAUSED."""
    if isinstance(v, (dict, list)):
        return json.dumps(v, sort_keys=True, ensure_ascii=False)
    s = str(v).strip()
    try:
        f = float(s)
        return str(int(f)) if f == int(f) else str(f)
    except ValueError:
        return s.upper()


def _parse_fields(raw):
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw or "{}")
    except Exception:
        return {}


# ---------- plan ----------

def plan_cli(argv):
    raw = open(argv[0]).read() if argv else sys.stdin.read()
    try:
        data = json.loads(raw)
    except Exception as e:
        sys.exit(f"План не прочитан: это не JSON ({e}).\n{PLAN_HELP}")
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        sys.exit(f"В плане нет пунктов.\n{PLAN_HELP}")
    errs = []
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict) or not it.get("action") or not str(it.get("entity_id", "")).strip():
            errs.append(f"пункт {n}: нужны action и entity_id")
            continue
        it["entity_id"] = str(it["entity_id"]).strip()
        if it["action"] == "update":
            f = _parse_fields(it.get("fields"))
            if not f:
                errs.append(f"пункт {n}: для update нужны fields")
            if str(f.get("status", "")).upper() == "DELETED":
                errs.append(f"пункт {n}: удаление запрещено всегда, используй PAUSED или ARCHIVED")
            it["fields"] = f
    if errs:
        sys.exit("План не принят:\n- " + "\n- ".join(errs) + f"\n{PLAN_HELP}")
    os.makedirs(HOME, exist_ok=True)
    rec = {"ts": time.time(), "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""), "items": items}
    with open(PENDING, "w") as f:
        json.dump(rec, f, ensure_ascii=False)
    print("План зафиксирован. Покажи человеку эту таблицу и попроси ответить «подтверждаю»:\n")
    print("| # | Кабинет | Объект | Было → станет | Почему | Правило |")
    print("|---|---|---|---|---|---|")
    for n, it in enumerate(items, 1):
        obj = f"{it.get('name') or it.get('entity_type', '')} ({it['entity_id']})".strip()
        if it["action"] == "update":
            new = ", ".join(f"{k} = {v}" for k, v in it["fields"].items())
        elif it["action"] == "activate":
            new = "включить / опубликовать"
        elif it["action"] == "discard":
            new = "сбросить черновик"
        else:
            new = it["action"]
        print(f"| {n} | {it.get('account', '')} | {obj} | {it.get('was', '—')} → {new} | "
              f"{it.get('why', '')} | {it.get('rule', '')} |")
    print(f"\nПодтверждение откроет только эти {len(items)} изменений на {APPROVAL_WINDOW_MIN} минут. "
          f"План действует {PLAN_MAX_AGE_MIN} минут.")


# ---------- approve ----------

def approve(event):
    prompt = (event.get("prompt") or "").strip()
    head = prompt[:60]
    refused = bool(APPROVE_REFUSED.search(prompt[:300]))
    explicit = bool(APPROVE_ANYWHERE.search(prompt[:300])) and not refused
    is_yes = (bool(APPROVE_START.search(head)) or explicit) and not refused
    # «да, но не включай» / «нет, стоп» / «давай сначала посмотрим» не считаем подтверждением
    if is_yes and NEGATION.search(head) and not explicit:
        is_yes = False
    # «да, а что со второй кампанией?» — это вопрос, а не подтверждение
    if is_yes and "?" in prompt and not explicit:
        is_yes = False
    is_pause = bool(PAUSE_REQUEST.search(prompt[:500])) and not re.search(r"\bне\s+(выключ|отключ|останав)", prompt[:500], re.I)
    # уведомления о фоновых задачах тоже приходят сюда, но это не слова человека
    if "<task-notification" in prompt or "SYSTEM NOTIFICATION" in prompt[:300]:
        is_yes = is_pause = False
    data = _load(APPROVALS, {})
    sid = event.get("session_id", "default")
    data.pop(sid, None)  # любое новое сообщение снимает прошлое подтверждение: план мог измениться
    note = ""
    if is_yes:
        p = _load(PENDING, None)
        fresh = isinstance(p, dict) and time.time() - p.get("ts", 0) <= PLAN_MAX_AGE_MIN * 60
        if fresh and p.get("session", "") in ("", sid):
            data[sid] = {"ts": time.time(), "scope": "plan", "items": p.get("items", [])}
            try:
                os.remove(PENDING)
            except OSError:
                pass
            note = (f"AI-таргетолог: человек подтвердил план из {len(p.get('items', []))} изменений. "
                    f"Выполни ровно их, в течение {APPROVAL_WINDOW_MIN} минут. Новые изменения — новый план.")
    if sid not in data and is_pause:
        data[sid] = {"ts": time.time(), "scope": "pause"}
    _save_approvals(data)
    if note:
        print(note)


# ---------- guard ----------

def _ids_in(tin):
    out = set()
    for v in tin.values():
        if isinstance(v, (str, int)):
            out.add(str(v).strip())
        elif isinstance(v, list):
            out.update(str(x).strip() for x in v if isinstance(x, (str, int)))
    return out


def _covered(action, tin, touched, fields, items):
    eid = str(tin.get("entity_id", "")).strip()
    for it in items:
        if not isinstance(it, dict):
            continue
        a, iid = it.get("action"), str(it.get("entity_id", "")).strip()
        if action == "update" and a == "update" and iid == eid:
            pf = _parse_fields(it.get("fields"))
            if all(k in pf and _norm(pf[k]) == _norm(fields[k]) for k in touched):
                return True
        elif action == "activate" and a == "activate" and iid == eid:
            allowed = {iid} | {str(x).strip() for x in it.get("object_ids", [])}
            if {str(x).strip() for x in tin.get("object_ids") or []} <= allowed:
                return True
        elif action == "discard" and a == "discard" and iid == eid:
            return True
        elif action not in ("update", "activate", "discard") and a == action and iid in _ids_in(tin):
            return True
    return False


def guard(event):
    tool = event.get("tool_name", "")
    tin = event.get("tool_input", {}) or {}
    short = re.sub(r"^ads_", "", tool.split("__")[-1])

    action, touched, fields, pause_only = None, [], {}, False
    what = short

    if tool.endswith("__ads_update_entity"):
        fields = _parse_fields(tin.get("fields"))
        if str(fields.get("status", "")).upper() == "DELETED":
            _deny("Удаление через AI-таргетолога запрещено регламентом. "
                  "Используй status=PAUSED или ARCHIVED (с подтверждением человека). "
                  "Лишние объекты переименуй «❌ УДАЛИТЬ · …» и попроси человека удалить их в Ads Manager.")
        touched = sorted(set(fields) & MONEY_FIELDS)
        if touched:
            action = "update"
            pause_only = touched == ["status"] and str(fields.get("status", "")).upper() == "PAUSED"
            what = f"изменение {', '.join(touched)} у {tin.get('entity_type')} {tin.get('entity_id')}"
        elif tin.get("discard_draft_changes") and tin.get("confirmation_token"):
            action = "discard"
            what = f"сброс черновика {tin.get('entity_type')} {tin.get('entity_id')}"
    elif ALWAYS_GATED.search(tool):
        action = "activate" if short == "activate_entity" else short
        what = f"{short} {tin.get('entity_type', '')} {tin.get('entity_id', '')}".strip()

    if not action:
        return

    if event.get("agent_id"):
        _deny(f"СТОП: {what} — действие с деньгами/статусом внутри субагента. Субагент денежные действия "
              "не выполняет: верни план изменений таблицей (кабинет · объект с ID · было → станет · почему · правило) "
              "и остановись. Выполнит главная сессия после «подтверждаю» человека.")

    rec = _load(APPROVALS, {}).get(event.get("session_id", "default"))
    if isinstance(rec, dict) and time.time() - rec.get("ts", 0) <= APPROVAL_WINDOW_MIN * 60:
        if rec.get("scope") == "plan" and _covered(action, tin, touched, fields, rec.get("items", [])):
            return
        if rec.get("scope") == "pause" and pause_only:
            return
        if rec.get("scope") == "plan":
            _deny(f"СТОП: {what} нет в подтверждённом плане (другой объект, поле или значение). "
                  "Выполни ровно то, что подтвердил человек. Нужно другое изменение — новый план и новое «подтверждаю». "
                  + PLAN_HELP)

    _deny(
        f"СТОП: {what} — действие с деньгами/статусом. Нужен план и явный ответ человека в чате. "
        + PLAN_HELP +
        f" Подтверждение действует {APPROVAL_WINDOW_MIN} минут, только для объектов плана, и сгорает при любом другом сообщении."
    )


# ---------- bash / files ----------

GRAPH_HOST = re.compile(r"graph(-video)?\.facebook\.com", re.IGNORECASE)
HTTP_WRITE = re.compile(r"(-X\s*(POST|DELETE)|--request\s+(POST|DELETE)|\s-d\s|--data|\s-F\s|--form|method=.?(POST|DELETE)|requests\.(post|delete))", re.IGNORECASE)
SDK_WRITE = re.compile(r"(api_update|remote_update|api_delete|remote_delete|\.create_(campaign|ad_set|ad\b|ad\()|['\"]status['\"]\s*:\s*['\"]ACTIVE)")


def bash_guard(event):
    cmd = (event.get("tool_input", {}) or {}).get("command", "") or ""
    if GUARD_FILES.search(cmd):
        _deny("Служебные файлы защиты AI-таргетолога (.approvals.json, .pending-plan.json) руками не трогаем. "
              "План фиксируется командой `guard.py plan`, подтверждение даёт только человек в чате.")
    if GRAPH_HOST.search(cmd) and HTTP_WRITE.search(cmd):
        _deny("Запись в Marketing API в обход плагина запрещена: используй scripts/meta.py (сборка на паузе) "
              "или коннектор (включение, бюджеты, пауза — после «подтверждаю»).")
    if "facebook_business" in cmd and SDK_WRITE.search(cmd):
        _deny("Изменения через facebook_business SDK в обход плагина запрещены: сборка — scripts/meta.py build, "
              "включение, бюджеты и пауза — коннектор после «подтверждаю».")


def files_guard(event):
    tin = event.get("tool_input", {}) or {}
    path = str(tin.get("file_path") or tin.get("notebook_path") or tin.get("path") or "")
    if GUARD_FILES.search(path):
        _deny("Служебные файлы защиты AI-таргетолога руками не трогаем. "
              "План фиксируется командой `guard.py plan`, подтверждение даёт только человек в чате.")


# ---------- log ----------

def log(event):
    tool = event.get("tool_name", "")
    tin = dict(event.get("tool_input", {}) or {})
    for k in ("advertiser_request", "client_conversation_id", "client_model", "advertiser_job", "hide_ui"):
        tin.pop(k, None)
    resp = event.get("tool_response")
    resp_s = resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False)
    entry = {
        "ts": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "user": os.environ.get("USER", ""),
        "session": event.get("session_id", ""),
        "agent": event.get("agent_id", ""),
        "tool": tool.split("__")[-1],
        "account": tin.get("ad_account_id", ""),
        "input": tin,
        "result": (resp_s or "")[:600],
    }
    os.makedirs(HOME, exist_ok=True)
    with open(CHANGELOG, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "plan":
        plan_cli(sys.argv[2:])
        sys.exit(0)
    ev = _read_stdin()
    try:
        {"approve": approve, "guard": guard, "bash": bash_guard, "files": files_guard, "log": log}[mode](ev)
    except SystemExit:
        raise
    except Exception as e:  # хук не должен ронять сессию, но guard при ошибке закрывается
        if mode == "guard":  # bash-режим при сбое пропускает: иначе ломается весь терминал
            _deny(f"Защита AI-таргетолога не смогла проверить действие ({e}). Действие заблокировано.")
        sys.exit(0)
