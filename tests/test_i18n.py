"""Языки интерфейса (1.24.0): каталог английского перевода и его применение."""
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import i18n_check  # noqa: E402


def test_catalog_covers_login_and_mail():
    """Каждая русская строка входа, оболочки, «Почты» и её сообщений сервера — в каталоге."""
    assert i18n_check.missing() == []


def test_catalog_placeholders_match():
    cat = i18n_check.catalog()
    assert len(cat) > 1000
    bad = {k: v for k, v in cat.items() if v is not None and k.count("{}") != v.count("{}")}
    assert not bad
    # кириллица в переводе — только буква русской раскладки в справке по клавишам
    assert [v for v in cat.values() if v and i18n_check.CYR.search(v)] == [
        "Keys also work in the Russian layout (for example, “у” — archive)."]


def test_bundle_order_and_setting(client):
    from mailarchiver.web.assets import JS_FILES
    assert JS_FILES[:3] == ("i18n-en.js", "i18n.js", "app.js")
    r = client.get("/api/needs-setup").json()
    assert r["ui_language"] == "ru"
    from mailarchiver.config import VALUE_CHOICES
    assert VALUE_CHOICES["server.ui_language"] == ("ru", "en", "auto")


_NODE = r"""
const vm = require('vm'), fs = require('fs');
const store = {};
const ctx = {
  localStorage: {getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; }},
  navigator: {language: 'de-DE'}, location: {reload(){}},
  document: {cookie: '', documentElement: {setAttribute(){}}, addEventListener(){}, createTreeWalker(){ return {nextNode(){ return null; }}; }},
  NodeFilter: {SHOW_ELEMENT: 1, SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2},
};
vm.createContext(ctx);
for (const f of process.argv.slice(2)) vm.runInContext(fs.readFileSync(f, 'utf8'), ctx, {filename: f});
vm.runInContext(`
  const out = {};
  out.ru = t('Входящие');
  i18nInit('auto');
  out.lang = uiLang(); out.locale = UI_LOCALE;
  out.exact = t('Входящие');
  out.args = t('Писем: {}', 5);
  out.pattern = i18nLookup('Писем: 7 — в архиве они остались.');
  out.nested = i18nLookup('Все входящие: 3 письма в 2 ящиках (из архива — новые письма появятся после проверки почты в каждом ящике).');
  out.server = i18nLookup('Папки «Проекты» на сервере нет.');
  out.unknown = i18nLookup('Совсем новая строка');
  out.garbled = [i18nLookup('Exchange Online через Microsoft Graph: учётные записи'), i18nLookup('Отчёт в папке проекта')];
  out.glued = [i18nLookup('всего: 3 · уволено: 1'), i18nLookup('ср. письмо 551 Б'), i18nLookup('активных: 5'),
               i18nLookup('— всё: ящики, письма, настройки, пользователи, удаление.'), i18nLookup('Сотрудник: совсем новое')];
  out.name = i18nLookup('Ящик: Иванов Иван (филиал СПб)');
  out.icon = i18nLookup('🏢 Вход через LDAP / Active Directory');
  out.plural = plural(1, 'письмо', 'письма', 'писем') + '/' + plural(5, 'письмо', 'письма', 'писем');
  globalThis.__out = JSON.stringify(out);
`, ctx);
console.log(ctx.__out);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_runtime_translation(tmp_path):
    js = os.path.join(ROOT, "mailarchiver", "web", "static", "js")
    script = tmp_path / "run.js"
    script.write_text(_NODE, encoding="utf-8")
    plural_src = tmp_path / "plural.js"
    with open(os.path.join(js, "admin.js"), encoding="utf-8") as fh:
        admin = fh.read()
    start = admin.index("function plural(")
    plural_src.write_text(admin[start:admin.index("\n}\n", start) + 3], encoding="utf-8")
    res = subprocess.run(["node", str(script), os.path.join(js, "i18n-en.js"), os.path.join(js, "i18n.js"),
                          str(plural_src)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["ru"] == "Входящие"                       # до выбора языка — русский
    assert out["lang"] == "en" and out["locale"] == "en-GB"   # auto + браузер не на русском
    assert out["exact"] == "Inbox"
    assert out["args"] == "Messages: 5"
    assert out["pattern"] == "Messages: 7 — they remain in the archive."
    assert out["nested"].startswith("All inboxes: 3 messages in 2 mailboxes")
    assert out["server"] == "The folder “Проекты” is not on the server."
    assert out["unknown"] is None
    # 1.27.0: короткий шаблон («{} ч{}», «{} в {}», «всего: {}») не переводит кусок чужой фразы — смеси языков нет
    assert out["garbled"] == [None, None]
    # фраза каталога + значение, части через «·», тире впереди и точка в конце (склеено в коде)
    assert out["glued"][:4] == ["total: 3 · dismissed: 1", "avg. message 551 B", "active: 5",
                                "— everything: mailboxes, messages, settings, users, deletion."]
    assert out["glued"][4] is None
    assert out["name"] == "Mailbox: Иванов Иван (филиал СПб)"   # имя с заглавной — подстановка
    assert out["icon"] == "🏢 Sign-in via LDAP / Active Directory"
    assert out["plural"] == "письмо/писем"


def test_user_content_is_not_translated():
    """Темы, отправители, свои папки и метки, имена — под translate="no" (1.25.0): иначе тема «Важно»
    в английском интерфейсе показывалась как «Important»."""
    from mailarchiver.web.assets import bundle_text
    js = bundle_text()
    assert "function uesc(" in js and '<span translate="no">' in js
    with open(os.path.join(ROOT, "mailarchiver", "web", "static", "js", "mail.js"), encoding="utf-8") as fh:
        mail = fh.read()
    for bad in ("${esc(r.subject", "${esc(m.subject", "${esc(hd.subject", "${esc(hd.from", "${esc(r.from",
                "${esc(m.from", "${esc(label)}"):
        assert bad not in mail, bad
    for good in ("uesc(r.subject,'(без темы)')", "uesc(hd.from,'—')", "mailFolderHtml(", "mailTagHtml("):
        assert good in mail, good


_NODE_BUCKETS = r"""
const vm = require('vm'), fs = require('fs');
const ctx = {
  localStorage: {getItem: () => null, setItem(){}}, navigator: {language: 'en-GB'}, location: {reload(){}},
  document: {cookie: '', documentElement: {setAttribute(){}}, addEventListener(){}, createTreeWalker(){ return {nextNode(){ return null; }}; }},
  NodeFilter: {SHOW_ELEMENT: 1, SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2},
};
vm.createContext(ctx);
for (const f of process.argv.slice(2)) vm.runInContext(fs.readFileSync(f, 'utf8'), ctx, {filename: f});
vm.runInContext(`
  i18nInit('en'); i18nBuild();
  const linear = s => { for (const p of I18N.pats) if (p.re.exec(s)) return p.idx; return -1; };
  const samples = [];
  for (const k of Object.keys(I18N_EN)) {
    if (k.indexOf('{}') < 0) continue;
    samples.push(k.replace(/\{\}/g, 'Ж7'), k.replace(/\{\}/g, ''), k.replace(/\{\}/g, '«Входящие» 3'),
                 'Ж ' + k.replace(/\{\}/g, '5'), k.replace(/\{\}/g, '5') + ' ж');
  }
  const bad = [];
  for (const s of samples) {
    const m = i18nMatch(s), want = linear(s);
    if ((m ? m.p.idx : -1) !== want) bad.push(s);
  }
  const t0 = Date.now();
  for (let r = 0; r < 3; r++) for (const s of samples) { I18N.cache.clear(); i18nLookup(s); }
  globalThis.__out = JSON.stringify({n: samples.length, bad: bad.slice(0, 5), ms: (Date.now() - t0) / 3,
                                     cached: i18nLookup(samples[0]) === i18nLookup(samples[0])});
`, ctx);
console.log(ctx.__out);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="нет node")
def test_pattern_buckets_match_linear_scan(tmp_path):
    """1.27.0: шаблонов больше тысячи — поиск идёт по корзинам (первый знак начала, последний знак конца), а
    находить должен тот же шаблон, что и перебор всех по порядку «длинные раньше»."""
    js = os.path.join(ROOT, "mailarchiver", "web", "static", "js")
    script = tmp_path / "buckets.js"
    script.write_text(_NODE_BUCKETS, encoding="utf-8")
    res = subprocess.run(["node", str(script), os.path.join(js, "i18n-en.js"), os.path.join(js, "i18n.js")],
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["n"] > 4000 and out["bad"] == [] and out["cached"]
