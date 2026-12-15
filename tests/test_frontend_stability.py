"""Устойчивость интерфейса (1.27.1): долгие запросы «Почты», ошибки загрузки раздела, опрос заданий, сбои связи.

Логика проверяется в node: из файлов интерфейса берутся нужные функции, браузерное окружение заменено
заглушками (fetch с AbortSignal, document.hidden, таймеры).
"""
import json
import os
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS = os.path.join(ROOT, "mailarchiver", "web", "static", "js")


def _src(name):
    with open(os.path.join(JS, name), encoding="utf-8") as fh:
        return fh.read()


def _cut(text, start, end_marker="\n}\n"):
    """Кусок исходника от ``start`` до конца функции (первая «}» в начале строки)."""
    i = text.index(start)
    return text[i:text.index(end_marker, i) + len(end_marker)]


def _run_node(tmp_path, prelude, body):
    script = tmp_path / "t.js"
    script.write_text(_HARNESS.replace("PRELUDE_JSON", prelude).replace("/*BODY*/", body), encoding="utf-8")
    res = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr + res.stdout
    return json.loads(res.stdout.strip().splitlines()[-1])


_HARNESS = r"""
const vm = require('vm');
const calls = [];
// fetch: запросы ждут, пока тест не ответит; отмена (AbortSignal) — AbortError, как в браузере
function fakeFetch(url, o) {
  return new Promise((res, rej) => {
    const c = {url, done: false, aborted: false};
    c.reply = (body, status = 200, ct = 'application/json') => { if (c.done) return; c.done = true;
      res({ok: status < 400, status, headers: {get: () => ct}, json: async () => (typeof body === 'function' ? body() : body)}); };
    calls.push(c);
    const sig = o && o.signal;
    if (sig) {
      const ab = () => { if (!c.done) { c.done = true; c.aborted = true; rej(new DOMException('aborted', 'AbortError')); } };
      if (sig.aborted) ab(); else sig.addEventListener('abort', ab);
    }
  });
}
const listeners = {};
const ctx = {
  fetch: fakeFetch, AbortController, DOMException, setTimeout, clearTimeout, console, JSON, Promise, Map, Set, Error,
  document: {hidden: false, cookie: '', addEventListener(t, f) { (listeners[t] = listeners[t] || []).push(f); }},
  State: {routeSeq: 1, view: 'mail', user: {}}, AUTH_PATHS: new Set(['/login']),
  t: (s, ...a) => { let i = 0; return String(s).replace(/\{\}/g, () => String(a[i++])); },
  sessionGone() {}, twoFactorModal() {},
};
vm.createContext(ctx);
const fire = (t) => (listeners[t] || []).forEach(f => f());
const flush = () => new Promise(r => setTimeout(r, 5));
const pending = () => calls.filter(c => !c.done);
vm.runInContext(PRELUDE_JSON, ctx);
(async () => {
  const out = {};
  /*BODY*/
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _prelude(*chunks):
    return json.dumps("\n".join(chunks))


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_sla_rounding_carries_minutes_and_hours(tmp_path):
    prelude = _prelude(_cut(_src("analytics.js"), "function fmtDur("))
    out = _run_node(tmp_path, prelude, """
      out.values = [null, Infinity, -1, 59, 61, 3569, 3570, 3599, 7199, 86399, 172799].map(ctx.fmtDur);
    """)
    assert out["values"] == ["—", "—", "0 с", "59 с", "1 мин", "59 мин", "1 ч", "1 ч", "2 ч", "1 д", "2 д"]


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_mail_wait_is_single_and_paused_in_hidden_tab(tmp_path):
    """Раньше каждая смена ящика и каждый возврат в «Почту» добавляли ожидание новой почты (до 25 с), не прерывая
    прежнее: через десяток переходов их висело полтора десятка, новая почта приходила через минуты, а соединения
    с сервером были заняты. Теперь ожидание одно, прежнее прерывается сразу, в скрытой вкладке его нет."""
    app = _src("app.js")
    ms = _src("mail-settings.js")
    prelude = _prelude(
        _cut(app, "async function api("),
        "function isTransient(e){ return !!e && (e.network || e.status>=500); }",
        "var Mail={pushSeq:0, acc:1, st:{push:true, online:true}, special:{inbox:'INBOX'}, folder:'INBOX', search:null, view:'folder'};",
        "function mailOnline(){ return true; } async function loadMailFolders(){} function loadMailMessages(){}",
        "var syncs=0; function mailSync(){ syncs++; }",
        ms[ms.index("const MailPush="):ms.index("// сохранённые поиски")])
    body = r"""
  vm.runInContext('mailPushLoop(1)', ctx); await flush();
  pending()[0].reply({version: 0, changed: false, push: 'idle'}); await flush();
  out.first = pending().map(c => c.url);
  // смена ящика: прежнее ожидание прерывается, новое — одно
  vm.runInContext('Mail.acc=2; mailPushLoop(2)', ctx); await flush();
  out.afterSwitch = pending().map(c => c.url);
  out.abortedOnSwitch = calls.filter(c => c.aborted).length;
  for (let i = 0; i < 5; i++) { vm.runInContext('mailPushLoop(2)', ctx); await flush(); }
  out.afterRepeats = pending().length;
  // вкладку скрыли — ожидание прерывается, новых запросов нет
  ctx.document.hidden = true; fire('visibilitychange'); await flush(); await flush();
  out.hidden = pending().length;
  const n = calls.length;
  ctx.document.hidden = false; fire('visibilitychange'); await flush();
  out.visibleAgain = pending().length; out.newAfterVisible = calls.length - n; out.syncs = ctx.syncs;
  // ушли из «Почты»: ожидание прерывается, цикл кончается
  vm.runInContext("State.view='jobs'; State.routeSeq++; mailPushStop()", ctx); await flush(); await flush();
  out.left = pending().length; out.total = calls.length;
  await flush(); out.totalLater = calls.length;
"""
    out = _run_node(tmp_path, prelude, body)
    assert out["first"] == ["/api/webmail/wait?account_id=1&since=0"]
    assert out["afterSwitch"] == ["/api/webmail/wait?account_id=2&since=-1"]
    assert out["abortedOnSwitch"] == 1
    assert out["afterRepeats"] == 1
    assert out["hidden"] == 0
    assert out["visibleAgain"] == 1 and out["newAfterVisible"] == 1
    assert out["syncs"] == 1                       # вкладку показали — открытая папка проверяется сразу
    assert out["left"] == 0 and out["totalLater"] == out["total"]


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_api_errors_are_classified(tmp_path):
    """Отмена запроса — AbortError (а не «нет связи»), страница прокси 502 и оборванный ответ — сбой связи с
    понятным сообщением (раньше — «Ошибка 502» и «Unexpected end of JSON input»)."""
    app = _src("app.js")
    prelude = _prelude(_cut(app, "async function api("))
    body = r"""
  const run = async (fn) => { try { await fn(); return 'ok'; } catch (e) { return {name: e.name, network: !!e.network, status: e.status || 0, msg: e.message}; } };
  const ctl = new AbortController();
  const p1 = run(() => ctx.api('/x', {signal: ctl.signal})); await flush(); ctl.abort();
  out.abort = await p1;
  const p2 = run(() => ctx.api('/y')); await flush(); pending()[0].reply('<html>502</html>', 502, 'text/html');
  out.gateway = await p2;
  const p3 = run(() => ctx.api('/z')); await flush(); pending()[0].reply(() => { throw new SyntaxError('Unexpected end of JSON input'); });
  out.cut = await p3;
  const p4 = run(() => ctx.api('/w')); await flush(); pending()[0].reply({detail: 'Нет такого ящика'}, 404);
  out.notFound = await p4;
"""
    out = _run_node(tmp_path, prelude, body)
    assert out["abort"]["name"] == "AbortError" and not out["abort"]["network"]
    assert out["gateway"]["network"] and out["gateway"]["status"] == 502 and "502" in out["gateway"]["msg"]
    assert "перезапускается" in out["gateway"]["msg"]
    assert out["cut"]["network"] and "оборвался" in out["cut"]["msg"]
    assert out["notFound"] == {"name": "Error", "network": False, "status": 404, "msg": "Нет такого ящика"}


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_poll_job_is_sequential_and_survives_network_errors(tmp_path):
    """Опрос задания: следующий запрос — только после ответа на предыдущий, сбой связи опрос не прекращает,
    ошибка без надежды (404) — прекращает."""
    app = _src("app.js")
    prelude = _prelude(_cut(app, "async function api("),
                       "function isTransient(e){ return !!e && (e.network || e.status>=500); }",
                       _cut(app, "function pollJob("))
    body = r"""
  let done = null, ticks = 0;
  ctx.pollJob(7, {every: 3, onTick: () => ticks++, onDone: (j) => { done = j.status; }});
  let maxPending = 0;
  const watch = setInterval(() => { maxPending = Math.max(maxPending, pending().length); }, 1);
  await new Promise(r => setTimeout(r, 30));
  pending()[0].reply('<html/>', 502, 'text/html');            // сбой связи — опрос продолжается
  await new Promise(r => setTimeout(r, 40));
  pending()[0].reply({status: 'running'});
  await new Promise(r => setTimeout(r, 40));
  pending()[0].reply({status: 'success'});
  await new Promise(r => setTimeout(r, 40));
  clearInterval(watch);
  out.done = done; out.ticks = ticks; out.maxPending = maxPending; out.after = pending().length;
  // 404 — опрос прекращается
  let done2 = null;
  ctx.pollJob(8, {every: 3, onDone: () => { done2 = 'x'; }});
  await new Promise(r => setTimeout(r, 20));
  pending()[0].reply({detail: 'Задание не найдено'}, 404);
  await new Promise(r => setTimeout(r, 30));
  out.after404 = pending().length; out.done2 = done2;
"""
    out = _run_node(tmp_path, prelude, body)
    assert out["done"] == "success" and out["ticks"] == 2
    assert out["maxPending"] == 1 and out["after"] == 0
    assert out["after404"] == 0 and out["done2"] is None


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_translated_text_is_not_translated_again(tmp_path):
    """Перевод с именем внутри остаётся с русскими буквами; его запись будила наблюдатель, и строку переводили
    снова (а если шаблон подходил и к переводу — по кругу). Записанное переводом второй раз не переводится."""
    script = tmp_path / "loop.js"
    script.write_text(r"""
const vm = require('vm'), fs = require('fs');
const ctx = {
  localStorage: {getItem: () => null, setItem(){}}, navigator: {language: 'en-GB'}, location: {reload(){}},
  document: {cookie: '', documentElement: {setAttribute(){}}, addEventListener(){}, createTreeWalker(){ return {nextNode(){ return null; }}; }},
  NodeFilter: {SHOW_ELEMENT: 1, SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2}, WeakMap,
};
vm.createContext(ctx);
for (const f of process.argv.slice(2)) vm.runInContext(fs.readFileSync(f, 'utf8'), ctx, {filename: f});
vm.runInContext(`
  i18nInit('en');
  const el = {closest: () => null, getAttribute: (a) => el.attrs[a] || null, setAttribute(a, v){ el.attrs[a] = v; }, attrs: {}, parentElement: null};
  const node = {nodeValue: ' Ящик: Иванов Иван (филиал СПб) ', parentElement: el};
  i18nText(node);
  const first = node.nodeValue;
  let lookups = 0; const real = i18nLookup;
  i18nLookup = (s, d) => { lookups++; return real(s, d); };
  i18nText(node); i18nText(node);
  const textLookups = lookups;
  el.attrs.title = 'Ящик: Иванов Иван (филиал СПб)';
  i18nAttrs(el); const attr = el.attrs.title; const before = lookups; i18nAttrs(el);
  globalThis.__out = JSON.stringify({first, second: node.nodeValue, lookups: textLookups, attr, attrLookups: lookups - before});
`, ctx);
console.log(ctx.__out);
""", encoding="utf-8")
    res = subprocess.run(["node", str(script), os.path.join(JS, "i18n-en.js"), os.path.join(JS, "i18n.js")],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["first"] == " Mailbox: Иванов Иван (филиал СПб) " and out["second"] == out["first"]
    assert out["lookups"] == 0
    assert out["attr"] == "Mailbox: Иванов Иван (филиал СПб)" and out["attrLookups"] == 0


def test_route_shows_error_and_ignores_stale_views():
    """Раздел, который не загрузился, показывает причину и «Повторить» (при сбое связи — повторяет сам); ошибки
    раздела, из которого уже ушли, не показываются; запуск страницы повторяет запросы, пока служба
    перезапускается, а форма входа — только на 401."""
    app = _src("app.js")
    route = _cut(app, "function route(){")
    assert ".catch(e=>viewFailed(c, seq, e))" in route and ".catch(toastErr)" not in route
    failed = _cut(app, "function viewFailed(")
    assert "seq!==State.routeSeq || !c.isConnected" in failed and "data-retry" in failed and "setTimeout(again" in failed
    boot = _cut(app, "async function boot(){")
    assert "bootRequest('/me')" in boot and "bootRequest('/needs-setup')" in boot
    assert "if(!isTransient(e)) throw e;" in _cut(app, "async function bootRequest(")
    assert "mailPushStop()" in route


def test_live_updates_keep_rows_and_buttons():
    """«Текущие операции» и «Очередь и задания» обновляют строки на месте: кнопки «Отменить» и «Детали» не
    пересоздаются каждые полторы (десять) секунд, щелчок по ним не теряется."""
    admin = _src("admin.js")
    live = _cut(admin, "function updateDashboardLive(")
    assert "box.innerHTML='';" not in live and "row.dataset.sig" in live and "setLiveText(" in live
    ops = _src("ops.js")
    rows = _cut(ops, "function renderJobsRows(")
    assert "tb.innerHTML='';" not in rows and "tr.dataset.sig" in rows


def test_live_snapshot_has_version(services):
    """Снимок живого обновления сообщает версию службы — вкладка, открытая до обновления, видит, что устарела."""
    from mailarchiver.version import __version__
    from mailarchiver.web.ws import collect_live
    snap = collect_live(services, {"role": "admin", "username": "admin"})
    assert snap["version"] == __version__
    app = _src("app.js")
    assert "liveVersionCheck(d.version)" in app and "update-bar" in app
