"""Состояние сервиса и доставка уведомлений на изолированных имитаторах."""
import asyncio
import json
import queue
from types import SimpleNamespace

import pytest

from mailarchiver import notify
from mailarchiver.web import ws


def test_shared_snapshot_one_refresh_for_multiple_waiters(monkeypatch):
    async def scenario():
        hub = ws._LiveHub()
        svc = object()
        snapshots = []

        def collect(item):
            assert item is svc
            snapshots.append(True)
            return {"version": len(snapshots)}

        monkeypatch.setattr(ws, "_collect_snapshot", collect)
        hub.subscribe(svc)
        hub.subscribe(svc)
        try:
            first, second = await asyncio.wait_for(
                asyncio.gather(hub.next_snapshot(0), hub.next_snapshot(0)), timeout=5)
            assert first == second == (1, {"version": 1})
            assert not hub._waiters and len(snapshots) == 1
            waiting = asyncio.create_task(hub.next_snapshot(1))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert not hub._waiters
        finally:
            hub.unsubscribe()
            assert hub._task is not None
            hub.unsubscribe()
            await asyncio.sleep(0)
        assert hub._task is None and hub._services is None

    asyncio.run(scenario())


def test_unrelated_apps_do_not_share_live_state(monkeypatch):
    """Одновременные тестовые установки имеют разные сведения о заданиях."""
    monkeypatch.setattr(ws, "_INTERVAL_S", 0.005)
    monkeypatch.setattr(ws, "_collect_snapshot", lambda services: {"logs": [services.label]})
    monkeypatch.setattr(ws, "check_origin", lambda *args: True)
    monkeypatch.setattr(ws, "_ws_user", lambda socket: {"role": "admin"})

    class Socket:
        scope = {}

        def __init__(self, label):
            svc = SimpleNamespace(label=label, rt=lambda *_: True)
            self.app = SimpleNamespace(state=SimpleNamespace(services=svc))
            self.received = []

        async def accept(self):
            pass

        async def send_text(self, msg):
            self.received.append(json.loads(msg)["logs"])
            if len(self.received) == 3:
                raise ws.WebSocketDisconnect()

    async def scenario():
        a, b = Socket("A"), Socket("B")
        await asyncio.wait_for(asyncio.gather(ws.ws_live(a), ws.ws_live(b)), timeout=5)
        assert a.received == [["A"]] * 3 and b.received == [["B"]] * 3
        assert a.app.state.live_hub._task is None and b.app.state.live_hub._task is None

    asyncio.run(scenario())


def test_live_endpoint_and_session_revocation(client, monkeypatch):
    monkeypatch.setattr(ws, "_INTERVAL_S", 0.02)
    monkeypatch.setattr(ws, "_RECHECK_EVERY", 2)
    headers = {"Origin": "http://testserver"}
    with client.websocket_connect("/ws", headers=headers) as channel:
        assert channel.receive_json()["message"] == "unauthorized"
    args = {"username": "admin", "password": "Sample-Test01!"}
    client.post("/api/setup", json=args)
    assert client.post("/api/login", json=args).status_code == 200
    with client.websocket_connect("/ws", headers=headers) as channel:
        assert channel.receive_json()["type"] == "live"
        client.app.state.services.db.execute("DELETE FROM sessions")
        assert any(channel.receive_json().get("message") == "unauthorized" for _ in range(8))


@pytest.mark.parametrize("reply", [b"[]", b"null", b'{"ok":"false"}', b"bad-json", b"fake-token"])
def test_malformed_telegram_response(services, monkeypatch, reply):
    services.set_rt("notifications", "telegram_bot_token", "fake-token")
    services.set_rt("notifications", "telegram_chat_id", 42)
    monkeypatch.setattr(notify, "_post", lambda *a, **kw: reply)
    with pytest.raises(RuntimeError, match="Telegram") as error:
        services.notifier.send_telegram("Пример", "Сообщение")
    assert "fake-token" not in str(error.value)


def test_notification_arriving_on_worker_timeout(services, monkeypatch):
    notifier = services.notifier
    seen = []
    item = ("backup", "partial", "Заголовок", "Текст")
    get = notifier._queue.get
    calls = []

    def at_timeout(timeout):
        calls.append(timeout)
        if len(calls) == 1:
            notifier._queue.put_nowait(item)
            raise queue.Empty
        return get(block=False)

    monkeypatch.setattr(notifier._queue, "get", at_timeout)
    monkeypatch.setattr(notifier, "notify_job", lambda *args: seen.append(args) or True)
    notifier._drain()
    assert seen == [item] and notifier._queue.empty()


@pytest.mark.parametrize("secure", ["ssl", "starttls"])
def test_smtp_with_secondary_channel_unavailable(services, monkeypatch, secure):
    events = []

    class FakeSMTP:
        def __init__(self, host, port, **options):
            events.append((host, port, "context" in options))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            events.append("closed")

        def starttls(self, context):
            assert context
            events.append("tls")

        def send_message(self, msg):
            assert str(msg["To"]) == "a@example.test, b@example.test"
            assert msg.get_content().strip() == "Сообщение"
            events.append("sent")

    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify, "smtp_login", lambda *args: events.append("login"))
    for name, value in {"enabled": True, "smtp_host": "hostname.test", "smtp_user": "me@example.test",
                        "smtp_port": 1234, "smtp_security": secure, "mail_to": "a@example.test, b@example.test",
                        "webhook_url": "invalid"}.items():
        services.set_rt("notifications", name, value)
    assert services.notifier.notify_job("backup", "partial", "Письмо", "Сообщение")
    assert events[0] == ("hostname.test", 1234, secure == "ssl")
    assert events[1:] == (["tls"] if secure == "starttls" else []) + ["login", "sent", "closed"]
