#!/usr/bin/env node
// Локальный дашборд AI-таргетолога. Без зависимостей: только Node.
// Claude: CLI на логине claude.ai (подписка), API-ключ Anthropic не используется.
// Голос: ElevenLabs. Цифры: Meta Marketing API, только чтение.
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, execFileSync } from 'node:child_process';
import { Readable } from 'node:stream';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.dirname(HERE);
const HOME = os.homedir();
const PORT = Number(process.env.PORT || 4780);
const PROJECTS_DIR = path.join(ROOT, 'Проекты');
const DATA = path.join(HERE, 'data');
const CHATS = path.join(DATA, 'chats');
const SESSIONS_FILE = path.join(DATA, 'sessions.json');
const METRICS_FILE = path.join(DATA, 'metrics.json');
const VOICE_PROMPT = path.join(ROOT, 'Инструкции', 'Голосовой режим.md');
const META_PY = path.join(ROOT, 'plugins/ai-targetolog/scripts/meta.py');
const AI_HOME = process.env.AI_TARGETOLOG_HOME || path.join(HOME, '.ai-targetolog');
// Ключи: сначала личный файл, потом папка данных (она может быть общей на команду)
const ENV_FILE = [path.join(HOME, '.ai-targetolog', '.env'), path.join(AI_HOME, '.env')].find((f) => fs.existsSync(f)) || path.join(HOME, '.ai-targetolog', '.env');
const STRESS_FILE = path.join(HERE, 'ударения.json');
const GRAPH = 'https://graph.facebook.com/v26.0';
const METRICS_TTL = 60 * 60 * 1000;
const FATIGUE_FREQUENCY = 3;
const SAY_LIMIT = 700;
const IDLE_MS = 20 * 60 * 1000;
const MAX_LIVE = 3;
// Короткие имена: Claude Code сам берёт свежую версию модели.
const DEFAULT_MODEL = 'sonnet';
const MODELS = { sonnet: 'Sonnet: быстрее', opus: 'Opus: умнее' };

fs.mkdirSync(CHATS, { recursive: true });

// ---------- паспорта ----------
function parsePassport(file) {
  const raw = fs.readFileSync(file, 'utf8');
  const m = raw.match(/^---\n([\s\S]*?)\n---\n?/);
  const meta = {};
  if (m) {
    for (const line of m[1].split('\n')) {
      const i = line.indexOf(':');
      if (i > 0) meta[line.slice(0, i).trim()] = line.slice(i + 1).trim();
    }
  }
  const json = (v, dflt) => { try { return JSON.parse(v); } catch { return dflt; } };
  return {
    name: meta.client || path.basename(path.dirname(file)),
    slug: meta.slug,
    updated: meta.updated,
    status: meta.status || 'active',
    url: /^https?:\/\//.test(meta.url || '') ? meta.url : '',
    result: meta.result || 'lead',
    exclude: json(meta.exclude_campaigns, '') || '',
    accounts: json(meta.accounts, []),
    body: m ? raw.slice(m[0].length) : raw,
    path: file,
    dir: path.basename(path.dirname(file)),
  };
}

function loadProjects() {
  const rank = { active: 0, own: 1, paused: 2 };
  return fs.readdirSync(PROJECTS_DIR)
    .map((d) => path.join(PROJECTS_DIR, d, 'Паспорт.md'))
    .filter((f) => fs.existsSync(f))
    .map(parsePassport)
    .filter((p) => p.slug)
    .sort((a, b) => (rank[a.status] ?? 9) - (rank[b.status] ?? 9) || a.name.localeCompare(b.name));
}

// ---------- Meta: только чтение ----------
function metaToken() {
  if (process.env.META_ACCESS_TOKEN) return process.env.META_ACCESS_TOKEN.trim();
  try {
    const line = fs.readFileSync(ENV_FILE, 'utf8').split('\n').find((l) => l.startsWith('META_ACCESS_TOKEN='));
    return line ? line.split('=').slice(1).join('=').trim() : '';
  } catch { return ''; }
}

async function graphGet(url) {
  const res = await fetch(url, { signal: AbortSignal.timeout(60000) });
  const data = await res.json().catch(() => ({}));
  if (data.error) throw new Error(data.error.message || 'Ошибка Meta');
  return data;
}

function graphUrl(p, params, token) {
  return `${GRAPH}/${p}?${new URLSearchParams({ ...params, access_token: token })}`;
}

function resultCount(actions, kind) {
  const by = Object.fromEntries((actions || []).map((a) => [a.action_type, Number(a.value) || 0]));
  if (kind === 'purchase') return by.omni_purchase ?? by.purchase ?? by['offsite_conversion.fb_pixel_purchase'] ?? 0;
  return by.lead ?? 0;
}

async function campaignInsights(act, preset, token) {
  const rows = [];
  let url = graphUrl(`${act}/insights`, {
    level: 'campaign', date_preset: preset, limit: 200,
    fields: 'campaign_id,campaign_name,objective,spend,impressions,ctr,actions',
    use_unified_attribution_setting: 'true',
  }, token);
  for (let page = 0; url && page < 6; page++) {
    const d = await graphGet(url);
    rows.push(...(d.data || []));
    url = d.paging?.next;
  }
  return rows;
}

async function accountMetrics(acc, project, token) {
  const act = `act_${acc.id}`;
  const out = { id: acc.id, role: acc.role, kpi: acc.kpi ?? null, no_connector: !!acc.no_connector, currency: acc.currency };
  try {
    const info = await graphGet(graphUrl(act, { fields: 'name,currency,timezone_name,account_status,balance,business{id,name}' }, token));
    Object.assign(out, { name: info.name && info.name !== acc.id ? info.name : `Кабинет ${info.currency}`, currency: info.currency, timezone: info.timezone_name, status: info.account_status, balance: Number(info.balance || 0) / 100, business: info.business || null });
    const [d7, d30, active] = await Promise.all([
      campaignInsights(act, 'last_7d', token),
      campaignInsights(act, 'last_30d', token),
      graphGet(graphUrl(`${act}/campaigns`, { fields: 'id,name,effective_status,daily_budget,lifetime_budget', effective_status: JSON.stringify(['ACTIVE']), limit: 200 }, token)),
    ]);
    const skip = project.exclude ? new RegExp(project.exclude, 'i') : null;
    // Регламент (03-creatives.md): при частоте 3 готовим замену. Считаем за 30 дней: за неделю частота почти не успевает набраться.
    // Берём только объявления, которые ещё тратят. Это кандидаты, вывод о выгорании делает агент.
    const adRows = async (preset) => {
      const rows = []; let url = graphUrl(`${act}/insights`, { level: 'ad', date_preset: preset, limit: 300, fields: 'ad_id,ad_name,campaign_name,frequency,spend' }, token);
      for (let page = 0; url && page < 4; page++) { const d = await graphGet(url); rows.push(...(d.data || [])); url = d.paging?.next; }
      return rows;
    };
    const [ads30, ads7] = await Promise.all([adRows('last_30d'), adRows('last_7d')]);
    const spent7 = new Map(ads7.map((r) => [r.ad_id, Number(r.spend)]));
    const fatigued = ads30.filter((r) => (!skip || !skip.test(r.campaign_name || '')) && Number(r.frequency) >= FATIGUE_FREQUENCY && spent7.get(r.ad_id) > 0)
      .sort((a, b) => Number(b.frequency) - Number(a.frequency));
    out.fatigued = fatigued.length;
    out.fatigued_ads = fatigued.slice(0, 15).map((r) => ({ name: r.ad_name, frequency: Number(r.frequency), spend: spent7.get(r.ad_id) }));
    const keep = (r) => !skip || !skip.test(r.campaign_name || r.name || '');
    const totals = (rows) => {
      const t = { spend: 0, results: 0 };
      for (const r of rows.filter(keep)) { t.spend += Number(r.spend || 0); t.results += resultCount(r.actions, project.result); }
      t.cost = t.results ? t.spend / t.results : null;
      return t;
    };
    out.d7 = totals(d7);
    out.d30 = totals(d30);
    out.excluded = skip ? d30.filter((r) => !keep(r)).reduce((s, r) => s + Number(r.spend || 0), 0) : 0;
    const map = new Map();
    const row = (id, name) => { if (!map.has(id)) map.set(id, { id, name, active: false, budget: null }); return map.get(id); };
    for (const r of d30.filter(keep)) { const c = row(r.campaign_id, r.campaign_name); c.objective = r.objective; c.spend30 = Number(r.spend || 0); c.results30 = resultCount(r.actions, project.result); c.ctr30 = Number(r.ctr || 0); }
    for (const r of d7.filter(keep)) { const c = row(r.campaign_id, r.campaign_name); c.objective = r.objective; c.spend7 = Number(r.spend || 0); c.results7 = resultCount(r.actions, project.result); }
    for (const r of (active.data || []).filter(keep)) { const c = row(r.id, r.name); c.active = true; if (r.daily_budget) c.budget = Number(r.daily_budget) / 100; }
    out.campaigns = [...map.values()].sort((a, b) => (b.active - a.active) || ((b.spend7 || 0) - (a.spend7 || 0)) || ((b.spend30 || 0) - (a.spend30 || 0))).slice(0, 40);
    out.active_count = (active.data || []).filter(keep).length;
  } catch (e) {
    out.error = e.message;
  }
  return out;
}

function projectAlerts(p, accounts) {
  const alerts = [];
  const spend7 = accounts.reduce((s, a) => s + (a.d7?.spend || 0), 0);
  const spend30 = accounts.reduce((s, a) => s + (a.d30?.spend || 0), 0);
  const money = (v, cur) => `${Number(v).toFixed(2).replace('.', ',')} ${cur || ''}`.trim();
  for (const a of accounts) {
    if (a.error) alerts.push({ level: 'bad', text: `Нет доступа к кабинету ${a.id}` });
    else if (a.status === 3) alerts.push({ level: 'bad', text: `Счёт не оплачен: ${a.name}, к оплате ${money(a.balance, a.currency)}` });
    else if (a.status !== 1) alerts.push({ level: 'bad', text: `Статус кабинета ${a.name}: ${a.status}` });
    if (a.kpi && a.d7?.cost && a.d7.cost > a.kpi) alerts.push({ level: 'warn', text: `${a.name || a.id}: цена за 7 дней ${money(a.d7.cost, a.currency)} выше потолка ${money(a.kpi, a.currency)}` });
    if (a.no_connector && !a.error && a.status === 1 && a.d30?.spend > 0) alerts.push({ level: 'info', text: `${a.name}: коннектора нет, деньги только в Ads Manager` });
  }
  if (p.status === 'paused' && spend7 > 0) alerts.push({ level: 'warn', text: 'Проект на паузе, но кабинет тратит' });
  if (p.status === 'active' && spend30 === 0 && !accounts.some((a) => a.error)) alerts.push({ level: 'warn', text: 'Активный проект, расхода за 30 дней нет' });
  return alerts;
}

let metrics = { ts: 0, projects: {} };
try { metrics = JSON.parse(fs.readFileSync(METRICS_FILE, 'utf8')); } catch {}
let metricsRun = null;
// После неудачи сами повторяем не чаще раза в 10 минут: иначе страница и сервер гоняют друг друга по кругу. Кнопка «Обновить» работает сразу.
let metricsTry = 0;
const metricsStale = () => Date.now() - metrics.ts > METRICS_TTL && Date.now() - metricsTry > 10 * 60 * 1000;

function refreshMetrics() {
  if (metricsRun) return metricsRun;
  metricsTry = Date.now();
  metricsRun = (async () => {
    const token = metaToken();
    if (!token) { broadcast({ type: 'metrics_error', error: 'Нет токена Meta в ~/.ai-targetolog/.env' }); return; }
    broadcast({ type: 'metrics_loading' });
    const next = { ts: Date.now(), projects: {} };
    // По одному кабинету: у приложения низкий лимит запросов Meta.
    for (const p of loadProjects()) {
      const accounts = [];
      for (const a of p.accounts) accounts.push(await accountMetrics(a, p, token));
      next.projects[p.slug] = { accounts, alerts: projectAlerts(p, accounts) };
    }
    metrics = next;
    fs.writeFileSync(METRICS_FILE, JSON.stringify(metrics));
    broadcast({ type: 'metrics', ts: metrics.ts });
  })().catch((e) => broadcast({ type: 'metrics_error', error: e.message })).finally(() => { metricsRun = null; });
  return metricsRun;
}

// ---------- SSE ----------
const clients = new Set();
function broadcast(obj) {
  const line = `data: ${JSON.stringify(obj)}\n\n`;
  for (const c of clients) c.write(line);
}

// ---------- Claude на подписке ----------
function findClaude() {
  const base = path.join(HOME, 'Library/Application Support/Claude/claude-code');
  const cmp = (a, b) => a.localeCompare(b, undefined, { numeric: true });
  try {
    for (const ver of fs.readdirSync(base).sort(cmp).reverse()) {
      for (const h of fs.readdirSync(path.join(base, ver))) {
        const bin = path.join(base, ver, h, 'claude.app/Contents/MacOS/claude');
        if (fs.existsSync(bin)) return bin;
      }
    }
  } catch {}
  return 'claude';
}

function subscriptionEnv() {
  const env = { ...process.env, PATH: `${process.env.PATH || ''}:/usr/local/bin:/opt/homebrew/bin:${HOME}/.local/bin:${HOME}/.npm-global/bin` };
  for (const k of Object.keys(env)) {
    if (k === 'ANTHROPIC_API_KEY' || k === 'ANTHROPIC_AUTH_TOKEN' || k === 'ANTHROPIC_BASE_URL' || k === 'CLAUDECODE' || k.startsWith('CLAUDE_CODE_') || k.startsWith('CLAUDE_AGENT')) delete env[k];
  }
  return env;
}

// Имя коннектора в claude.ai бывает разным. Своё название: META_CONNECTOR="Моё имя" перед запуском.
const META = ['Meta ads', 'Meta Ads', process.env.META_CONNECTOR].filter(Boolean).map((n) => `mcp__claude_ai_${n.trim().replace(/[^a-zA-Z0-9_-]/g, '_')}`);
const ALLOWED = [
  'Read', 'Glob', 'Grep', 'Skill', 'Task', 'Agent', 'TodoWrite', 'ToolSearch', 'Edit', 'Write',
  'Bash(python3 *)', 'Bash(grep *)', 'Bash(ls *)', 'Bash(cat *)', 'Bash(head *)', 'Bash(tail *)', 'Bash(wc *)', 'Bash(find *)', 'Bash(mkdir *)',
  ...META.map((m) => `${m}__*`),
];
const DISALLOWED = ['ads_creative_delete', 'ads_delete_custom_audience', 'ads_catalog_delete_product', 'ads_catalog_product_feed_delete', 'ads_catalog_product_feed_delete_rule', 'ads_catalog_product_set_delete', 'ads_pixel_event_delete', 'ads_pixel_parameter_delete'].flatMap((t) => META.map((m) => `${m}__${t}`));

function systemPrompt(slug) {
  const voice = fs.existsSync(VOICE_PROMPT) ? fs.readFileSync(VOICE_PROMPT, 'utf8') : '';
  const p = loadProjects().find((x) => x.slug === slug);
  const ctx = p
    ? `Текущий проект: ${p.name}. Паспорт: ${p.path}. Кабинеты: ${p.accounts.map((a) => `${a.id} (${a.role}${a.currency ? `, ${a.currency}` : ''})`).join('; ')}.`
    : `Разговор про все проекты. Паспорта лежат в ${PROJECTS_DIR}/<проект>/Паспорт.md.`;
  return `${voice}\n\n## Контекст\n${ctx}\nСкрипт сборки и чтения: python3 "${META_PY}" <команда>. Сегодня ${new Date().toISOString().slice(0, 10)}.`;
}

function readSessions() { try { return JSON.parse(fs.readFileSync(SESSIONS_FILE, 'utf8')); } catch { return {}; } }
function writeSession(slug, sid) {
  const s = readSessions();
  if (sid) s[slug] = sid; else delete s[slug];
  fs.writeFileSync(SESSIONS_FILE, JSON.stringify(s, null, 1));
}
function chatFile(slug) { return path.join(CHATS, `${slug.replace(/[^a-z0-9-]/gi, '_')}.jsonl`); }
function logChat(slug, entry) { fs.appendFileSync(chatFile(slug), `${JSON.stringify({ ...entry, ts: Date.now() })}\n`); }

const TOOL_LABELS = [
  [/ads_get_ad_entities|ads_insights/, 'Смотрю цифры в кабинете'],
  [/ads_get_ad_accounts/, 'Ищу кабинет'],
  [/ads_get_creatives|ads_get_ad_images|ads_get_ad_videos|ads_get_ad_preview/, 'Смотрю креативы'],
  [/ads_get_dataset|ads_pixel/, 'Проверяю пиксель'],
  [/ads_update_entity|ads_activate_entity/, 'Меняю объект в кабинете'],
  [/ads_create/, 'Собираю в кабинете на паузе'],
  [/ads_/, 'Работаю с кабинетом'],
  [/^Skill$/, 'Открываю регламент'],
  [/^(Read|Glob|Grep)$/, 'Читаю материалы'],
  [/^(Edit|Write)$/, 'Обновляю файл'],
  [/^Bash$/, 'Запрашиваю данные'],
  [/^(Task|Agent)$/, 'Подключаю помощника'],
];
const toolLabel = (n) => (TOOL_LABELS.find(([re]) => re.test(n)) || [null, ''])[1];

// Разбирает поток текста: убирает служебные метки, режет <say> на фразы для озвучки.
class SpeechParser {
  constructor(emit) { this.emit = emit; this.reset(); }
  reset() { this.buf = ''; this.inSay = false; this.sentence = ''; this.spoken = 0; this.saidAny = false; this.text = ''; this.confirm = false; this.confirmText = ''; this.proposal = ''; }
  feed(chunk) {
    this.buf += chunk;
    const TOKEN = /<say>|<\/say>|\[\[(ПОДТВЕРЖДЕНИЕ|ПРЕДЛОЖЕНИЕ)(?::\s*([^\]]*))?\]\]/;
    for (;;) {
      const m = this.buf.match(TOKEN);
      if (!m) break;
      this.out(this.buf.slice(0, m.index));
      this.buf = this.buf.slice(m.index + m[0].length);
      if (m[0] === '<say>') this.inSay = true;
      else if (m[0] === '</say>') { this.flushSentence(); this.inSay = false; }
      else if (m[1] === 'ПОДТВЕРЖДЕНИЕ') { this.confirm = true; this.confirmText = (m[2] || '').trim(); }
      else this.proposal = (m[2] || '').trim();
    }
    // Начало метки могло прийти без конца: придерживаем его до следующего куска.
    const open = this.buf.lastIndexOf('[[');
    let keep = open >= 0 && this.buf.length - open < 400 && !this.buf.slice(open).includes(']]') ? this.buf.length - open : 0;
    if (!keep) for (const t of ['<say>', '</say>', '[[']) for (let n = Math.min(t.length - 1, this.buf.length); n > keep; n--) if (t.startsWith(this.buf.slice(-n))) { keep = n; break; }
    this.out(this.buf.slice(0, this.buf.length - keep));
    this.buf = keep ? this.buf.slice(-keep) : '';
  }
  out(s) {
    if (!s) return;
    this.text += s;
    this.emit({ kind: 'delta', text: s });
    if (!this.inSay) return;
    this.sentence += s;
    let m;
    while ((m = this.sentence.match(/^([\s\S]*?[.!?…])\s+/))) { this.say(m[1]); this.sentence = this.sentence.slice(m[0].length); }
  }
  flushSentence() { if (this.sentence.trim()) this.say(this.sentence); this.sentence = ''; }
  say(raw) {
    const t = raw.replace(/[*_`#|]/g, '').replace(/\s+/g, ' ').trim();
    if (!t || this.spoken >= SAY_LIMIT) return;
    this.spoken += t.length;
    this.saidAny = true;
    this.emit({ kind: 'speak', text: t });
  }
  end() {
    if (this.buf) { this.out(this.buf); this.buf = ''; }
    this.flushSentence();
    this.inSay = false;
    if (!this.saidAny && this.text.trim()) {
      // Агент забыл <say>: озвучиваем первые фразы, если это не таблица.
      const plain = this.text.replace(/\|.*\|/g, ' ').replace(/[*_`#>]/g, '').replace(/\s+/g, ' ').trim();
      const first = plain.split(/(?<=[.!?…])\s+/).slice(0, 2).join(' ').slice(0, 300);
      if (first) this.say(first);
    }
  }
}

class AgentSession {
  constructor(slug) {
    this.slug = slug; this.proc = null; this.model = null; this.busy = false; this.queue = [];
    this.last = Date.now(); this.lineBuf = ''; this.stderr = ''; this.sawInit = false; this.retried = false; this.current = null;
    this.parser = new SpeechParser((e) => {
      if (e.kind === 'delta') broadcast({ type: 'delta', slug, text: e.text });
      else broadcast({ type: 'speak', slug, text: e.text });
    });
  }
  spawnProc(model) {
    const sid = readSessions()[this.slug];
    const args = ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose', '--include-partial-messages',
      '--model', model, '--permission-mode', 'acceptEdits',
      '--allowedTools', ALLOWED.join(','), '--disallowedTools', DISALLOWED.join(','),
      '--append-system-prompt', systemPrompt(this.slug)];
    if (sid) args.push('--resume', sid);
    this.proc = spawn(findClaude(), args, { cwd: ROOT, env: subscriptionEnv(), stdio: ['pipe', 'pipe', 'pipe'] });
    this.model = model; this.lineBuf = ''; this.stderr = ''; this.sawInit = false;
    const proc = this.proc;
    // Хвост вывода остановленного процесса не должен попасть в следующий ответ.
    proc.stdout.on('data', (d) => { if (this.proc === proc) this.onData(d); });
    proc.stderr.on('data', (d) => { this.stderr = (this.stderr + d).slice(-2000); });
    proc.on('error', (e) => this.fail(`Не удалось запустить Claude: ${e.message}`));
    proc.on('exit', (code) => this.onExit(proc, code));
  }
  send(text, model) {
    this.last = Date.now();
    if (this.busy) { this.queue.push({ text, model }); return; }
    if (this.proc && this.model !== model) this.kill();
    if (!this.proc) this.spawnProc(model);
    this.busy = true; this.current = { text, model };
    this.parser.reset();
    broadcast({ type: 'turn_start', slug: this.slug });
    this.proc.stdin.write(`${JSON.stringify({ type: 'user', message: { role: 'user', content: [{ type: 'text', text }] } })}\n`);
  }
  onData(d) {
    this.lineBuf += d;
    let i;
    while ((i = this.lineBuf.indexOf('\n')) >= 0) {
      const line = this.lineBuf.slice(0, i);
      this.lineBuf = this.lineBuf.slice(i + 1);
      if (!line.trim()) continue;
      try { this.onEvent(JSON.parse(line)); } catch {}
    }
  }
  onEvent(o) {
    this.last = Date.now();
    if (o.type === 'system' && o.subtype === 'init') {
      this.sawInit = true;
      if (o.apiKeySource && o.apiKeySource !== 'none') return this.abort(`Запущено не на подписке (apiKeySource: ${o.apiKeySource}). Сессия остановлена.`);
      if (!(o.plugins || []).some((p) => p.name === 'ai-targetolog')) return this.abort('Плагин ai-targetolog не загрузился, защита денег не работает. Сессия остановлена.');
      if (o.session_id) writeSession(this.slug, o.session_id);
      broadcast({ type: 'session', slug: this.slug, model: o.model, version: o.claude_code_version, apiKeySource: o.apiKeySource });
    } else if (o.type === 'stream_event' && !o.parent_tool_use_id) {
      const ev = o.event || {};
      if (ev.type === 'content_block_delta' && ev.delta?.type === 'text_delta') this.parser.feed(ev.delta.text);
      else if (ev.type === 'content_block_stop') this.parser.feed('\n\n');
    } else if (o.type === 'assistant') {
      for (const b of o.message?.content || []) {
        if (b.type !== 'tool_use') continue;
        const label = toolLabel(b.name);
        if (label) broadcast({ type: 'tool', slug: this.slug, label, name: b.name, sub: !!o.parent_tool_use_id });
      }
    } else if (o.type === 'user') {
      const content = o.message?.content;
      for (const b of Array.isArray(content) ? content : []) {
        if (b.type !== 'tool_result' || !b.is_error) continue;
        const txt = typeof b.content === 'string' ? b.content : JSON.stringify(b.content || '');
        if (txt.includes('СТОП:')) this.parser.confirm = true;
      }
    } else if (o.type === 'rate_limit_event') {
      broadcast({ type: 'rate_limit', info: o.rate_limit_info || o });
    } else if (o.type === 'result') {
      this.parser.end();
      const text = this.parser.text.trim();
      if (text) logChat(this.slug, { role: 'assistant', text, confirm: this.parser.confirm, confirmText: this.parser.confirmText, proposal: this.parser.proposal });
      if (o.is_error && !text) broadcast({ type: 'error', slug: this.slug, error: String(o.result || o.subtype || 'Ошибка Claude').slice(0, 400) });
      if (o.session_id) writeSession(this.slug, o.session_id);
      broadcast({ type: 'turn_end', slug: this.slug, confirm: this.parser.confirm, confirmText: this.parser.confirmText, proposal: this.parser.proposal, is_error: !!o.is_error });
      this.busy = false; this.current = null; this.retried = false;
      const next = this.queue.shift();
      if (next) this.send(next.text, next.model);
    }
  }
  onExit(proc, code) {
    if (this.proc !== proc) return;
    this.proc = null;
    if (!this.busy) return;
    this.busy = false;
    const cur = this.current; this.current = null;
    // Сессия не нашлась: начинаем новую один раз, история на экране сохраняется.
    if (!this.sawInit && !this.retried && readSessions()[this.slug] && cur) {
      this.retried = true;
      writeSession(this.slug, null);
      return this.send(cur.text, cur.model);
    }
    this.fail(`Claude завершился (код ${code}). ${this.stderr.trim().slice(-300)}`);
  }
  fail(msg) { this.busy = false; this.queue = []; broadcast({ type: 'error', slug: this.slug, error: msg }); broadcast({ type: 'turn_end', slug: this.slug, is_error: true }); }
  abort(msg) { this.kill(); this.fail(msg); }
  kill() { const p = this.proc; this.proc = null; if (p) { try { p.stdin.end(); } catch {} p.kill('SIGTERM'); } }
  stop() { this.queue = []; this.kill(); if (this.busy) { this.busy = false; this.current = null; const t = this.parser.text.trim(); if (t) logChat(this.slug, { role: 'assistant', text: `${t}\n\n_(остановлено)_` }); broadcast({ type: 'turn_end', slug: this.slug, stopped: true }); } }
}

const sessions = new Map();
function getSession(slug) {
  if (!sessions.has(slug)) sessions.set(slug, new AgentSession(slug));
  const live = [...sessions.values()].filter((s) => s.proc && !s.busy && s.slug !== slug).sort((a, b) => a.last - b.last);
  const count = [...sessions.values()].filter((s) => s.proc).length;
  if (count >= MAX_LIVE && live[0]) live[0].kill();
  return sessions.get(slug);
}
setInterval(() => { for (const s of sessions.values()) if (s.proc && !s.busy && Date.now() - s.last > IDLE_MS) s.kill(); }, 60000).unref();

const VOICE_APPROVAL = /подтвер|одобр|approve|confirm/i;

function handleMessage({ slug, text, via, model }) {
  const clean = String(text || '').trim();
  const m = MODELS[model] ? model : DEFAULT_MODEL;
  if (!slug || (via !== 'confirm' && !clean)) return { error: 'Пустое сообщение' };
  if (slug !== 'all' && !loadProjects().some((p) => p.slug === slug)) return { error: 'Нет такого проекта' };
  // Голос никогда не подтверждает деньги: только кнопка или клавиатура.
  if (via === 'voice' && VOICE_APPROVAL.test(clean)) {
    broadcast({ type: 'voice_approval_held', slug, text: clean });
    broadcast({ type: 'speak', slug, text: 'Голосом подтвердить нельзя. Нажми кнопку на экране.' });
    return { held: true };
  }
  const shown = via === 'confirm' ? 'подтверждаю' : clean;
  const prompt = via === 'voice' ? `[голос] ${clean}` : shown;
  logChat(slug, { role: 'user', text: shown, via });
  getSession(slug).send(prompt, m);
  return { ok: true };
}

// ---------- ElevenLabs ----------
function elevenKey() {
  if (process.env.ELEVENLABS_API_KEY) return process.env.ELEVENLABS_API_KEY;
  try {
    const line = fs.readFileSync(ENV_FILE, 'utf8').split('\n').find((l) => l.startsWith('ELEVENLABS_API_KEY='));
    return line ? line.split('=').slice(1).join('=').trim().replace(/^["']|["']$/g, '') : '';
  } catch { return ''; }
}

// Свои ударения: файл «ударения.json» рядом с сервером, например {"лендинга": "лЕндинга"}.
const stressMap = (() => {
  const map = {};
  try {
    const d = JSON.parse(fs.readFileSync(STRESS_FILE, 'utf8'));
    for (const [k, v] of Object.entries(d)) if (!k.startsWith('_')) map[k] = v;
  } catch {}
  return Object.assign(map, { лида: 'лидА' });
})();

function withStress(text) {
  return text.replace(/[А-Яа-яЁё]+/g, (w) => {
    const v = stressMap[w.toLowerCase()];
    if (!v) return w;
    const marked = v.replace(/[АЕЁИОУЫЭЮЯ]/g, (c) => `${c.toLowerCase()}́`);
    return w[0] === w[0].toUpperCase() ? marked[0].toUpperCase() + marked.slice(1) : marked;
  });
}

const TTS_MODELS = ['eleven_turbo_v2_5', 'eleven_multilingual_v2', 'eleven_v3'];

async function tts(req, res) {
  const { text, voice_id, model_id, speed } = JSON.parse((await readBody(req, 64 * 1024)).toString() || '{}');
  const key = elevenKey();
  if (!key) return json(res, 500, { error: 'Нет ключа ElevenLabs' });
  if (!text || !/^[A-Za-z0-9]{10,40}$/.test(voice_id || '')) return json(res, 400, { error: 'Нет текста или голоса' });
  const model = TTS_MODELS.includes(model_id) ? model_id : TTS_MODELS[0];
  const body = { text: withStress(String(text).slice(0, 500)), model_id: model };
  if (model.includes('v2_5')) body.language_code = 'ru';
  if (model !== 'eleven_v3' && speed && speed >= 0.7 && speed <= 1.2) body.voice_settings = { speed, stability: 0.5, similarity_boost: 0.8 };
  const up = await fetch(`https://api.elevenlabs.io/v1/text-to-speech/${voice_id}/stream?output_format=mp3_44100_128`, {
    method: 'POST', headers: { 'xi-api-key': key, 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!up.ok) return json(res, up.status, { error: `ElevenLabs: ${(await up.text()).slice(0, 200)}` });
  res.writeHead(200, { 'Content-Type': 'audio/mpeg', 'Cache-Control': 'no-store' });
  Readable.fromWeb(up.body).pipe(res);
}

async function voices() {
  const key = elevenKey();
  if (!key) return { voices: [], default: null };
  const r = await fetch('https://api.elevenlabs.io/v2/voices?page_size=100', { headers: { 'xi-api-key': key } });
  const d = await r.json();
  const list = (d.voices || []).map((v) => ({ key: v.voice_id, id: v.voice_id, name: v.name, speed: null }));
  return { voices: list, default: list[0]?.key || null };
}

function scribeForm(model, audio, type) {
  const fd = new FormData();
  fd.append('model_id', model);
  fd.append('language_code', 'rus');
  fd.append('tag_audio_events', 'false');
  if (audio) fd.append('file', new Blob([audio], { type }), 'speech.webm');
  return fd;
}

let scribe = { ok: null, at: 0 };
async function scribeAvailable() {
  if (Date.now() - scribe.at < 5 * 60 * 1000 && scribe.ok !== null) return scribe.ok;
  const key = elevenKey();
  if (!key) return false;
  try {
    // Запрос без файла ничего не тратит: 401 значит, что у ключа нет права.
    const r = await fetch('https://api.elevenlabs.io/v1/speech-to-text', { method: 'POST', headers: { 'xi-api-key': key }, body: scribeForm('scribe_v2') });
    scribe = { ok: r.status !== 401 && r.status !== 403, at: Date.now() };
  } catch { scribe = { ok: false, at: Date.now() }; }
  return scribe.ok;
}

async function stt(req, res) {
  const audio = await readBody(req, 25 * 1024 * 1024);
  const type = req.headers['content-type'] || 'audio/webm';
  const key = elevenKey();
  for (const model of ['scribe_v2', 'scribe_v1']) {
    const r = await fetch('https://api.elevenlabs.io/v1/speech-to-text', { method: 'POST', headers: { 'xi-api-key': key }, body: scribeForm(model, audio, type) });
    if (r.ok) { const d = await r.json(); return json(res, 200, { text: d.text || '' }); }
    if (r.status === 401 || r.status === 403) { scribe = { ok: false, at: Date.now() }; return json(res, 401, { error: 'У ключа ElevenLabs нет права speech_to_text' }); }
    if (model === 'scribe_v1') return json(res, r.status, { error: `Scribe: ${(await r.text()).slice(0, 200)}` });
  }
}

// ---------- статус ----------
let statusCache = { at: 0, data: null };
async function status() {
  if (statusCache.data && Date.now() - statusCache.at < 60000) return statusCache.data;
  const bin = findClaude();
  const out = { claude: {}, eleven: {}, meta: { token: !!metaToken() }, models: MODELS, defaultModel: DEFAULT_MODEL, port: PORT };
  try {
    const a = JSON.parse(execFileSync(bin, ['auth', 'status'], { env: subscriptionEnv(), encoding: 'utf8', timeout: 15000 }));
    out.claude = { loggedIn: a.loggedIn, method: a.authMethod, plan: a.subscriptionType };
  } catch (e) { out.claude = { error: 'Не удалось проверить вход в Claude' }; }
  try { out.claude.version = execFileSync(bin, ['--version'], { env: subscriptionEnv(), encoding: 'utf8', timeout: 15000 }).trim(); } catch {}
  const key = elevenKey();
  if (key) {
    try {
      const r = await fetch('https://api.elevenlabs.io/v1/user/subscription', { headers: { 'xi-api-key': key } });
      const d = await r.json();
      out.eleven = { ok: r.ok, tier: d.tier, used: d.character_count, limit: d.character_limit };
    } catch { out.eleven = { ok: false }; }
    out.eleven.scribe = await scribeAvailable();
  }
  statusCache = { at: Date.now(), data: out };
  return out;
}

// ---------- HTTP ----------
function json(res, code, data) { res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' }); res.end(JSON.stringify(data)); }
function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    const chunks = []; let size = 0;
    req.on('data', (c) => { size += c.length; if (size > limit) { reject(new Error('Слишком большой запрос')); req.destroy(); } else chunks.push(c); });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

// Сервер умеет тратить деньги в кабинетах: чужие сайты и подмена Host отсекаются.
const ALLOWED_HOSTS = new Set([`localhost:${PORT}`, `127.0.0.1:${PORT}`]);
function trusted(req) {
  if (!ALLOWED_HOSTS.has(req.headers.host)) return false;
  if (req.method === 'GET') return true;
  const origin = req.headers.origin;
  if (origin && !ALLOWED_HOSTS.has(origin.replace(/^https?:\/\//, ''))) return false;
  return req.headers['x-dashboard'] === '1';
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://localhost:${PORT}`);
  const p = decodeURIComponent(url.pathname);
  if (!trusted(req)) return json(res, 403, { error: 'Запрос отклонён' });
  try {
    if (req.method === 'GET') {
      if (p === '/' || p === '/index.html') {
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
        return fs.createReadStream(path.join(HERE, 'public/index.html')).pipe(res);
      }
      if (p === '/api/events') {
        res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store', Connection: 'keep-alive' });
        res.write(':ok\n\n');
        clients.add(res);
        const ping = setInterval(() => res.write(':ping\n\n'), 20000);
        req.on('close', () => { clearInterval(ping); clients.delete(res); });
        return;
      }
      if (p === '/api/projects') {
        const list = loadProjects().map(({ body, path: _p, ...x }) => ({ ...x, busy: !!sessions.get(x.slug)?.busy }));
        if (metricsStale()) refreshMetrics();
        return json(res, 200, { projects: list, metrics, loading: !!metricsRun });
      }
      if (p.startsWith('/api/passport/')) {
        const item = loadProjects().find((x) => x.slug === p.slice('/api/passport/'.length));
        return item ? json(res, 200, { body: item.body, updated: item.updated, dir: item.dir }) : json(res, 404, { error: 'Нет паспорта' });
      }
      if (p.startsWith('/api/chat/')) {
        const f = chatFile(p.slice('/api/chat/'.length));
        const rows = fs.existsSync(f) ? fs.readFileSync(f, 'utf8').trim().split('\n').filter(Boolean).slice(-120).map((l) => JSON.parse(l)) : [];
        return json(res, 200, { rows });
      }
      if (p === '/api/status') return json(res, 200, await status());
      if (p === '/api/voices') return json(res, 200, await voices());
    } else if (req.method === 'POST') {
      if (p === '/api/tts') return await tts(req, res);
      if (p === '/api/stt') return await stt(req, res);
      const body = JSON.parse((await readBody(req, 64 * 1024)).toString() || '{}');
      if (p === '/api/message') { const r = handleMessage(body); return json(res, r.error ? 400 : 200, r); }
      if (p === '/api/stop') { sessions.get(body.slug)?.stop(); return json(res, 200, { ok: true }); }
      if (p === '/api/reset') {
        sessions.get(body.slug)?.stop();
        sessions.delete(body.slug);
        writeSession(body.slug, null);
        const f = chatFile(String(body.slug));
        if (fs.existsSync(f)) fs.renameSync(f, `${f}.${Date.now()}.old`);
        return json(res, 200, { ok: true });
      }
      if (p === '/api/refresh') { refreshMetrics(); return json(res, 200, { ok: true }); }
    }
    json(res, 404, { error: 'Не найдено' });
  } catch (e) {
    if (!res.headersSent) json(res, 500, { error: e.message });
    else res.end();
  }
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`AI-таргетолог: http://localhost:${PORT}`);
  console.log(`Claude: ${findClaude()}`);
  if (metricsStale()) refreshMetrics();
});
function shutdown() { for (const s of sessions.values()) s.kill(); process.exit(0); }
process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
