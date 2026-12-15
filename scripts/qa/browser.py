"""Приёмка новых разделов в Chromium. Запуск из дерева с тестами. Данные и профиль временные."""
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


def run(area, chrome, screenshots):
    for key in ("MA_TEST_PG", "MAILARCHIVER_DATABASE_URL"):
        os.environ.pop(key, None)
    root = area / "versions"
    root.mkdir()
    cfg = area / "config.yaml"
    cfg.write_text(yaml.safe_dump({"scheduler": {"enabled": False}, "history": {"roots": [str(root)]},
                                   "logging": {"to_stdout": False}, "server": {"ui_language": "ru"}}))
    os.environ.update(MAILARCHIVER_CONFIG=str(cfg), MAILARCHIVER_DATA=str(area / "data"),
                      MAILARCHIVER_WORKER_PROCESS="0")
    from mailarchiver import insights, replies
    from mailarchiver.replica import history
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
            _put(svc, aid, "INBOX", 1, _raw("Тарифы <тест>", mid="qa@example.test"))
            replies.index_pending(svc)
            insights.refresh(svc)
            history.capture(svc, root, aid)
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, executable_path=chrome)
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
                    page.fill("#ixOwner", "Дежурный")
                    page.click("#ixSave")
                    page.wait_for_selector("#ixSave", state="detached")
                    page.click("[data-tab=analysis]")
                    page.fill("#ixText [name=query]", "тарифы")
                    page.click("#ixText button")
                    page.wait_for_selector("#ixResults [data-source]")
                    shot("analysis")
                    page.click("[data-tab=report]")
                    page.wait_for_selector("#ixSchedule")
                    shot("report")
                    with page.expect_download() as downloaded:
                        page.locator("#ixReport a[download]").filter(has_text="PDF").click()
                    assert downloaded.value.path().read_bytes().startswith(b"%PDF-")
                    page.select_option("#ixBuilder [name=group_by]", "day")
                    page.click("#ixBuilder button")
                    page.locator("#ixReport").get_by_text("Предыдущий период").wait_for()
                    assert page.locator("#ixReport table").count() == 2
                    page.click("#ixSchedule")
                    page.fill("#ixSend [name=name]", "Проверка отчётов")
                    page.fill("#ixSend [name=recipients]", "admin@example.invalid")
                    page.click("#ixSend button")
                    page.click("#ixSchedules [data-remove]")
                    page.click(".modal [data-ok]")
                    page.wait_for_selector("#ixSchedules [data-remove]", state="detached")
                    assert not svc.db.scalar("SELECT COUNT(*) FROM report_schedules")
                    assert not errors, errors
                    print("OK: setup, versions, dates, cancel, restore, compare, mobile, board, analysis, PDF, schedules")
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
    parser.add_argument("--chrome", help="Готовый исполняемый файл Chromium")
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mail-browser-") as tmp:
        run(Path(tmp), args.chrome, args.screenshots)
