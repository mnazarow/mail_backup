"""Приёмка в Chromium, Firefox или WebKit. Запуск из дерева с тестами. Данные и профиль временные."""
from __future__ import annotations

import argparse
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
import yaml
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]


def run(area, chrome, screenshots, engine="chromium"):
    for key in ("MA_TEST_PG", "MAILARCHIVER_DATABASE_URL", "MAILARCHIVER_INSIGHTS_MODEL"):
        os.environ.pop(key, None)
    root = area / "versions"
    root.mkdir()
    cfg = area / "config.yaml"
    cfg.write_text(yaml.safe_dump({"scheduler": {"enabled": False}, "history": {"roots": [str(root)]},
                                   "search": {"enabled": True, "semantic": True},
                                   "logging": {"to_stdout": False}, "server": {"ui_language": "ru"}}))
    os.environ.update(MAILARCHIVER_CONFIG=str(cfg), MAILARCHIVER_DATA=str(area / "data"),
                      MAILARCHIVER_WORKER_PROCESS="0")
    from pytest import MonkeyPatch
    from mailarchiver import assurance, insights, replies, search, semantic
    from mailarchiver.native import acl
    from test_imap_folders import FakeIMAP, _patch_connection
    from mailarchiver.replica import history
    from mailarchiver.security import hash_password
    from mailarchiver.web.app import app
    from test_quarantine import _acc, _put, _raw

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            limit = time.monotonic() + 25
            while not server.started:
                if not thread.is_alive() or time.monotonic() > limit:
                    raise RuntimeError("Не запущен изолированный сервер")
                time.sleep(0.1)
            svc = app.state.services
            assert Path(svc.cfg.data_dir) == area / "data" and not svc.db.is_pg
            aid = _acc(svc, "QA")
            raw = _raw("Тарифы <тест>", mid="qa@example.test")
            _put(svc, aid, "INBOX", 1, raw)
            replies.index_pending(svc)
            insights.refresh(svc)
            search.index_pending(svc)
            semantic.index(svc)
            history.capture(svc, root, aid)
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            with sync_playwright() as pw:
                browser = getattr(pw, engine).launch(headless=True, executable_path=chrome)
                page = browser.new_page(locale="ru-RU", viewport={"width": 1370, "height": 930})
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.on("response", lambda r: errors.append((r.status, r.url)) if r.status >= 400 else None)
                page.set_default_timeout(15000)

                def shot(name):
                    if screenshots:
                        page.screenshot(path=str(screenshots / (name + ".png")), full_page=True,
                                        animations="disabled", style=".toast {visibility: hidden}")

                try:
                    page.goto(url)
                    page.fill("#su", "admin")
                    for selector in ("#sp", "#sp2"):
                        page.fill(selector, "Qa-local-only-453!")
                    page.click("#sb")
                    page.click('[data-view="recovery"]')
                    page.wait_for_selector("#rc-home")
                    page.click("#rc-savings")
                    page.locator("#rc-saved").get_by_text("Совпадающие письма").wait_for()
                    shot("health")
                    page.click("#rc-assurance")
                    page.wait_for_selector("#rc-check")
                    page.locator("#rc-log").get_by_text("Нет недавней сверки").wait_for()
                    with MonkeyPatch.context() as m:
                        mailbox = {1: raw}
                        fake = FakeIMAP([((), "/", "INBOX")], {"INBOX": mailbox}, uidvalidity=100)
                        m.setattr(acl, "ImapConnection", _patch_connection(m, fake))
                        assert not assurance.run(svc, aid, strong=True)["blocked"]
                        mailbox.clear()
                        assert assurance.run(svc, aid)["blocked"]
                    page.click("#rc-refresh")
                    page.wait_for_selector("[data-release]")
                    shot("assurance")
                    page.click("[data-release]")
                    page.click(".modal [data-ok]")
                    page.locator("#rc-log").get_by_text("Блокировка снята", exact=False).wait_for()
                    assert not assurance.blocked(svc, aid)
                    page.click("#rc-home")
                    page.click("[data-versions]")
                    page.fill("#rc-day", "2001-01-01")
                    page.locator("#rc-day").dispatch_event("change")
                    assert page.is_disabled("#rc-plan") and page.is_disabled("#rc-heal")
                    page.fill("#rc-day", "")
                    page.locator("#rc-day").dispatch_event("change")
                    page.click("#rc-browse")
                    page.wait_for_selector("[data-mid]")
                    assert "Тарифы <тест>" in page.inner_text("#rc-list")
                    page.fill("#rc-prefix", "Проверка")
                    page.click("[data-mid]")
                    page.wait_for_selector(".modal [data-ok]")
                    shot("confirm")
                    page.click(".modal [data-c]")
                    assert svc.db.count_messages() == 1
                    page.click("#rc-plan")
                    page.click(".modal [data-ok]")
                    page.wait_for_selector("#rc-result a")
                    for _ in range(100):
                        if svc.db.count_messages() == 2:
                            break
                        time.sleep(0.1)
                    assert svc.db.count_messages() == 2
                    page.click("#rc-compare")
                    page.locator("#rc-list").get_by_text("Добавлено", exact=False).first.wait_for()
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.evaluate("Promise.all(document.querySelector('.sidebar').getAnimations().map(a=>a.finished))")
                    pos = page.locator(".sidebar").bounding_box()
                    assert pos and pos["x"] + pos["width"] < 1
                    shot("mobile")
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                    page.set_viewport_size({"width": 1370, "height": 930})
                    page.click('[data-view="insights"]')
                    page.wait_for_selector("[data-card]")
                    shot("kanban")
                    page.locator("[data-card]").first.drag_to(page.locator('[data-lane="working"]'))
                    page.wait_for_selector('[data-lane="working"] [data-card]')
                    page.locator("[data-card]").first.click()
                    page.click("#ixSimilar >> xpath=../summary")
                    page.click("#ixSimilar button")
                    page.wait_for_selector("#ixSimilarResults [data-match-source]")
                    shot("similar")
                    page.fill("#ixOwner", "Дежурный")
                    page.click("#ixSave")
                    page.wait_for_selector("#ixSave", state="detached")
                    page.click("[data-tab=clients]")
                    page.wait_for_selector("[data-client]")
                    page.select_option("#ixClients [name=view]", "domains")
                    page.click("#ixClients button")
                    page.click("[data-domain]")
                    page.wait_for_selector("[data-client]")
                    customer = page.locator("[data-client]").first.inner_text()
                    assert "@" in customer
                    shot("clients")
                    page.click("[data-client]")
                    page.wait_for_selector("[data-original]")
                    shot("profile")
                    page.select_option("#ixKind", "unanswered")
                    page.wait_for_selector("[data-original]")
                    page.click("[data-thread]")
                    page.click("#ixClient")
                    page.wait_for_selector("[data-original]")
                    page.click(".modal .x")
                    page.click("[data-tab=workload]")
                    page.wait_for_selector("#ixStaff table")
                    shot("workload")
                    page.fill("#ixCapacity [name=min_open]", "1")
                    prior_table = page.wait_for_selector("#ixStaff table")
                    page.click("#ixCapacity button")
                    page.wait_for_function("el => !el.isConnected", arg=prior_table)
                    page.wait_for_selector("#ixStaff table")
                    page.set_viewport_size({"width": 390, "height": 900})
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                    page.wait_for_function("""() => {
                        const table = document.querySelector("#ixStaff table");
                        return table && table.scrollWidth > table.parentNode.clientWidth;
                    }""")
                    assert page.locator("#ixStaff table").first.evaluate("""el => {
                        const wrap = el.parentNode;
                        wrap.scrollLeft = 60;
                        const moved = wrap.scrollLeft > 0;
                        wrap.scrollLeft = 0;
                        return moved;
                    }""")
                    shot("workload-small")
                    page.set_viewport_size({"width": 1370, "height": 930})
                    page.click("[data-tab=analysis]")
                    page.fill("#ixText [name=query]", "тарифы")
                    page.click("#ixText button")
                    page.wait_for_selector("#ixResults [data-source]")
                    shot("analysis")
                    page.click("[data-tab=report]")
                    page.wait_for_selector("#ixSchedule")
                    shot("report")
                    page.select_option("#ixBuilder [name=group_by]", "peer")
                    page.check("#ixBuilder [name=mask]")
                    page.fill("#ixBuilder [name=watermark]", "Ограниченная выдача")
                    page.select_option("#ixBuilder [name=cutoff]", "date")
                    page.fill("#ixBuilder [name=as_of]", "2025-03-01")
                    page.click("#ixBuilder button")
                    page.wait_for_selector("#ixReport table")
                    assert not page.locator("#ixSchedule").count()
                    page.select_option("#ixBuilder [name=cutoff]", "each")
                    page.click("#ixBuilder button")
                    page.wait_for_selector("#ixSchedule")
                    report = page.inner_text("#ixReport")
                    assert "Ограниченная выдача" in report and "Группа " in report and customer.lower() not in report.lower()
                    shot("report-dated")
                    with page.expect_download() as downloaded:
                        page.locator("#ixReport a[download]").filter(has_text="PDF").click()
                    assert downloaded.value.path().read_bytes().startswith(b"%PDF-")
                    page.select_option("#ixBuilder [name=group_by]", "day")
                    page.click("#ixBuilder button")
                    page.locator("#ixReport").get_by_text("Предыдущий период").wait_for()
                    assert page.locator("#ixReport table").count() == 2
                    page.click("#ixFormula summary")
                    page.click("#ixFormula [data-example]")
                    page.click("#ixBuilder button")
                    page.wait_for_selector("#ixReport table")
                    page.click("#ixSchedule")
                    page.fill("#ixSend [name=name]", "Проверка отчётов")
                    page.fill("#ixSend [name=recipients]", "admin@example.invalid")
                    page.click("#ixSend button")
                    page.click("#ixSchedules [data-remove]")
                    page.click(".modal [data-ok]")
                    page.wait_for_selector("#ixSchedules [data-remove]", state="detached")
                    assert not svc.db.scalar("SELECT COUNT(*) FROM report_schedules")
                    page.click('[data-view="semantic"]')
                    page.wait_for_url("**/#/semantic")
                    page.select_option("#sem-account", str(aid))
                    page.fill("#sem-query", "тарифы")
                    assert page.locator("#sem-fast").bounding_box()["width"] < 30
                    page.check("#sem-fast")
                    page.check("#sem-answer")
                    page.click("#sem-start")
                    page.wait_for_selector("#sem-list a")
                    assert "Тарифы <тест>" in page.inner_text("#sem-list")
                    assert page.locator("#sem-list a").first.get_attribute("href").startswith(f"#/mail?open={aid}.")
                    shot("semantic")
                    page.wait_for_selector("#sem-list blockquote")
                    page.set_viewport_size({"width": 390, "height": 844})
                    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
                    shot("semantic-mobile")
                    page.set_viewport_size({"width": 1370, "height": 930})
                    page.locator("#sem-list [data-vote]").first.click()
                    page.locator("#sem-list").get_by_text("Оценка сохранена").wait_for()
                    page.locator("#sem-list a").first.click()
                    page.locator(".rsubj").get_by_text("Тарифы <тест>").wait_for()
                    page.click('[data-view="semantic"]')
                    page.fill("#sem-query", "несуществующееслово")
                    page.click("#sem-start")
                    page.locator("#sem-list").get_by_text("Ничего не найдено").wait_for()
                    password = os.urandom(24).hex()
                    limited_id = svc.db.create_user("qa-observer", hash_password(password), role="limited")
                    page.click('[data-view="control"]')
                    page.wait_for_url("**/#/control")
                    # Обновление заменяет всю форму, включая ещё не сохранённые значения.
                    before_refresh = page.wait_for_selector("#ctl-form")
                    page.click("#ctl-refresh")
                    page.wait_for_function("el => !el.isConnected", arg=before_refresh)
                    page.select_option("#ctl-person", str(limited_id))
                    page.select_option("#ctl-kind", "analyst")
                    page.select_option("#ctl-scope", str(aid))
                    page.fill("#ctl-hours", "2")
                    assert page.input_value("#ctl-kind") == "analyst"
                    page.click("#ctl-form button")
                    page.wait_for_selector("[data-gid]")
                    assert svc.db.scalar("SELECT COUNT(*) FROM access_grants WHERE user_id=? AND kind='analyst' "
                                         "AND scope=?", (limited_id, str(aid))) == 1
                    shot("control")
                    observer = browser.new_page(locale="ru-RU", viewport={"width": 390, "height": 844})
                    observer.set_default_timeout(15000)
                    observer.on("pageerror", lambda e: errors.append(str(e)))
                    observer.goto(url + "/#/mail")
                    observer.fill("#lu", "qa-observer")
                    observer.fill("#lp", password)
                    observer.click("#lb")
                    observer.wait_for_selector("[data-gid]")
                    assert observer.locator('[data-view="mail"]').count() == 0
                    observer.click("[data-gid]")
                    observer.locator("#ctl-detail").get_by_text("QA", exact=True).wait_for()
                    assert "Тарифы" not in observer.inner_text("body")
                    page.click("[data-gid]")
                    page.wait_for_selector("[data-gid]", state="detached")
                    observer.click("#ctl-refresh")
                    observer.wait_for_selector("[data-gid]", state="detached")
                    assert observer.locator("#ctl-detail table").count() == 0
                    assert not svc.db.scalar("SELECT COUNT(*) FROM access_grants")
                    observer.close()
                    assert not errors, errors
                    print(f"OK {engine}: setup, versions, dates, cancel, restore, compare, mobile, board, "
                          "customer profile, workload, analysis, masking, historical report, PDF, schedules, "
                          "assurance, domains, similar, KPI formula, semantic quotes, vote, grant and revoke")
                except Exception:
                    shot("failure")
                    print("Browser errors", errors, "Page:", page.locator("body").inner_text()[-650:])
                    raise
                finally:
                    browser.close()
        finally:
            server.should_exit = True
            thread.join(20)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("chromium", "firefox", "webkit"), default="chromium",
                        help="Браузер Playwright (по умолчанию Chromium)")
    parser.add_argument("--chrome", help="Готовый исполняемый файл Chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.chrome and args.engine != "chromium":
        parser.error("--chrome можно использовать только с --engine chromium")
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mail-browser-") as tmp:
        run(Path(tmp), args.chrome, args.screenshots, args.engine)
