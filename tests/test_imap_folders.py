r"""
Тесты списка папок и открытия папок по IMAP — на заглушке почтового клиента.

Проверяем три беды, пойманные на боевом сервере (Axigen, mx.vodokomfort.ru):
  * сервер вернул одну и ту же папку в LIST дважды — копировать её надо ОДИН
    раз, иначе счётчики и трафик удваиваются;
  * папка-контейнер (\Noselect / \NonExistent, флаг в любом регистре)
    пропускается молча, без «ошибки»;
  * отказ SELECT повторяется один раз, после чего папка попадает в
    skipped_folders, а в тексте ошибки виден ФАКТИЧЕСКИЙ ответ сервера.

Сеть не нужна: подменяется только самый нижний слой (клиент imapclient),
весь остальной код — настоящий.
"""
import re
import types

from imapclient.exceptions import IMAPClientError

from mailarchiver import models
from mailarchiver.imap import backup as backup_mod
from mailarchiver.imap import client as client_mod

RAW = (b"From: a@example.com\r\nSubject: test\r\nMessage-ID: <1@example.com>\r\n\r\n"
       b"\xd1\x82\xd0\xb5\xd0\xbb\xd0\xbe")  # «тело»


class FakeIMAP:
    """Заглушка imapclient: отвечает заранее заданными данными и считает вызовы."""

    def __init__(self, folders, messages=None, select_errors=None, uidvalidity=1000,
                 status_messages=None):
        self.folders = folders                    # [(флаги, разделитель, имя)]
        self.messages = messages or {}            # {папка: {uid: письмо}}
        # {папка: [исключение | None, …]} — по одному элементу на попытку SELECT;
        # когда список кончился, папка открывается нормально.
        self.select_errors = {k: list(v) for k, v in (select_errors or {}).items()}
        # {папка: сколько писем показывает STATUS}. Папки, которой тут нет,
        # сервер по STATUS не отвечает — как настоящий сервер на битой папке.
        self.status_messages = dict(status_messages or {})
        self.uidvalidity = uidvalidity
        self.select_calls = []
        self.status_calls = []
        self.current = None
        self._imap = types.SimpleNamespace(untagged_responses={})

    # -- то, что вызывает ImapConnection -----------------------------------
    def capabilities(self):
        return [b"IMAP4REV1"]

    def list_folders(self, directory="", pattern="*"):
        if pattern and pattern != "*":
            # Как настоящий сервер: «*» — любые символы, «%» — кроме разделителя.
            rx = re.escape(pattern).replace(r"\*", ".*").replace(r"\%", "[^/]*")
            return [f for f in self.folders if re.fullmatch(rx, f[2])]
        return list(self.folders)

    def select_folder(self, folder, readonly=False):
        self.select_calls.append(folder)
        queue = self.select_errors.get(folder)
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc
        self.current = folder
        msgs = self.messages.get(folder, {})
        return {b"UIDVALIDITY": self.uidvalidity, b"UIDNEXT": max(9999, max(msgs, default=0) + 1),
                b"EXISTS": len(msgs.keys() - getattr(self, "gone", set()))}

    def folder_status(self, folder, what):
        self.status_calls.append(folder)
        if folder not in self.status_messages:
            raise IMAPClientError("STATUS failed")
        return {b"MESSAGES": int(self.status_messages[folder]),
                b"UIDNEXT": max(9999, max(self.messages.get(folder, {}), default=0) + 1),
                b"UIDVALIDITY": self.uidvalidity}

    def search(self, criteria):
        uids = sorted(self.messages.get(self.current, {}))
        if isinstance(criteria, (list, tuple)) and criteria and criteria[0] == "UID":
            wanted = set(self._expand(criteria[1].replace("*", str(max(uids or [0])))))
            uids = [u for u in uids if u in wanted]
        return [u for u in uids if u not in getattr(self, "gone", set())]

    @staticmethod
    def _expand(uids):
        """Набор UID как его шлёт клиент: список или строка вида «1:3,5»."""
        if isinstance(uids, (list, tuple, set)):
            return [int(u) for u in uids]
        out = []
        for part in str(uids).split(","):
            if ":" in part:
                lo, hi = part.split(":")
                out.extend(range(int(lo), int(hi) + 1))
            elif part:
                out.append(int(part))
        return out

    def fetch(self, uids, fields):
        msgs = self.messages.get(self.current, {})
        out = {}
        wanted = self._expand(uids)
        if b"BODY.PEEK[]" in fields:
            broken = set(wanted) & getattr(self, "fetch_fail", set())
            if broken:
                raise IMAPClientError(f"fetch failed: Message {min(broken)} is corrupt")
            vanish = set(wanted) & getattr(self, "vanish_on_fetch", set())
            if vanish:
                # письма удалены на сервере прямо во время копирования
                self.gone = getattr(self, "gone", set()) | vanish
                self.not_returned = getattr(self, "not_returned", set()) | vanish
            if getattr(self, "drop_on_fetch", 0):
                self.drop_on_fetch -= 1
                import imaplib
                raise imaplib.IMAP4.abort("socket error: EOF")
        for uid in wanted:
            raw = msgs.get(uid)
            if raw is None:
                continue
            if b"BODY.PEEK[]" in fields and uid in getattr(self, "not_returned", set()):
                continue
            if b"BODY.PEEK[HEADER]" in fields:
                # по частям сервер отдаёт и то письмо, которое не отдаёт целиком (split_ok)
                if uid in getattr(self, "split_ok", set()):
                    head, _, text = raw.partition(b"\r\n\r\n")
                    out[uid] = {b"BODY[HEADER]": head + b"\r\n\r\n", b"BODY[TEXT]": text, b"FLAGS": (),
                                b"INTERNALDATE": None, b"RFC822.SIZE": len(raw)}
                continue
            if b"BODY.PEEK[]" in fields:
                out[uid] = {b"BODY[]": raw, b"FLAGS": (b"\\Seen",),
                            b"INTERNALDATE": None, b"RFC822.SIZE": len(raw)}
            else:
                out[uid] = {b"RFC822.SIZE": len(raw)}
        return out

    def logout(self):
        return b"BYE"

    def shutdown(self):
        pass


class FakeDB:
    """Минимальная БД в памяти: состояние папок, индекс писем и история отказов."""

    def __init__(self):
        self.folder_state = {}
        self.indexed = []
        self.problems = {}

    # -- история папок, которые не открываются ------------------------------
    def record_folder_problem(self, account_id, folder, error="", delimiter=""):
        row = self.problems.setdefault((account_id, folder),
                                       {"fails": 0, "first_failed": "2026-09-01T00:00:00+00:00",
                                        "last_error": "", "delimiter": ""})
        row["fails"] += 1
        row["last_error"] = error
        if delimiter:
            row["delimiter"] = delimiter
        return row["fails"]

    def clear_folder_problem(self, account_id, folder):
        self.problems.pop((account_id, folder), None)

    def get_folder_problem(self, account_id, folder):
        return self.problems.get((account_id, folder))

    def get_folder_state(self, account_id, folder):
        return self.folder_state.get((account_id, folder))

    def upsert_folder_state(self, account_id, folder, uidvalidity, last_uid, msg_count):
        self.folder_state[(account_id, folder)] = {
            "uidvalidity": uidvalidity, "last_uid": last_uid, "msg_count": msg_count,
        }

    def existing_uids(self, account_id, folder, uidvalidity):
        return {r["uid"] for r in self.indexed
                if r["folder"] == folder and r["uidvalidity"] == uidvalidity}

    def add_message_index(self, account_id, folder, uidvalidity, uid, message_id, size,
                          internaldate, flags, stored_path, sha256,
                          subject="", from_addr="", has_attach=0):
        self.indexed.append({"folder": folder, "uidvalidity": uidvalidity, "uid": uid})


class FakeStore:
    """Хранилище-заглушка: запоминает сохранения, файлы не пишет."""

    def __init__(self):
        self.stored = []

    def store_message(self, account_id, folder, delimiter, uid, raw, flags=(), internaldate=None):
        self.stored.append((folder, uid))
        return f"cur/{folder}-{uid}", "sha256", len(raw)


def _patch_connection(monkeypatch, fake):
    """Подменить соединение: сеть не нужна, разбор ответов — настоящий."""

    class _Conn(client_mod.ImapConnection):
        def connect(self):
            self.client = fake

        def close(self, *, force=False):
            self.client = None

    monkeypatch.setattr(backup_mod, "ImapConnection", _Conn)
    monkeypatch.setattr(client_mod, "ImapConnection", _Conn)
    monkeypatch.setattr(client_mod, "SELECT_RETRY_DELAY_S", 0)  # тесты не спят
    monkeypatch.setattr(client_mod, "RECONNECT_DELAY_S", 0)
    return _Conn


def _run_backup(monkeypatch, fake, **engine_kw):
    """Прогнать бэкап на заглушке. Возвращает (результат, БД, хранилище, журнал)."""
    _patch_connection(monkeypatch, fake)
    db, store = FakeDB(), FakeStore()
    engine = backup_mod.BackupEngine(db, store, client_mod.ConnectOptions(), **engine_kw)
    acc = models.Account(id=1, name="Ящик", host="mx.example.org", username="u", password="p")
    events = []
    res = engine.run(acc, event_cb=lambda level, msg: events.append((level, msg)))
    return res, db, store, events


def _messages(*names):
    return {name: {i: RAW for i in range(1, 3)} for name in names}


# ---------------------------------------------------------------------------
#  (а) дубликат папки в LIST обрабатывается один раз
# ---------------------------------------------------------------------------
def test_duplicate_folder_in_list_processed_once(monkeypatch):
    fake = FakeIMAP(
        folders=[
            ((b"\\HasNoChildren",), b"/", "INBOX"),
            ((b"\\HasNoChildren",), b"/", "Отправленные"),
            ((b"\\HasNoChildren",), b"/", "Отправленные"),  # сервер повторил запись
        ],
        messages=_messages("INBOX", "Отправленные"),
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.folders_total == 2  # дубль снят, порядок сервера сохранён
    # SELECT на папку ровно дважды: планирование + загрузка (а не четырежды)
    assert fake.select_calls.count("Отправленные") == 2
    # счётчики не удвоены
    assert res.messages_total == 4 and res.messages_new == 4
    assert [m for lvl, m in events if m.startswith("Новых писем к загрузке")] == \
           ["Новых писем к загрузке: 4"]
    assert sum(1 for _lvl, m in events if "«Отправленные»: загрузка" in m) == 1
    # письма сохранены по одному разу — без «сирот» в Maildir
    assert store.stored.count(("Отправленные", 1)) == 1
    assert len(db.indexed) == 4
    # причина видна в журнале задания
    assert any("повторно" in m for lvl, m in events if lvl == "WARNING")
    assert res.errors == 0 and res.status_label == "success"


def test_folders_differing_only_in_case_are_kept(monkeypatch):
    """Разный регистр — это могут быть РАЗНЫЕ папки: склеивать их нельзя."""
    fake = FakeIMAP(
        folders=[
            ((b"\\HasNoChildren",), b"/", "Отправленные"),
            ((b"\\HasNoChildren",), b"/", "отправленные"),
        ],
        messages=_messages("Отправленные", "отправленные"),
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.folders_total == 2 and res.messages_new == 4
    assert {f for f, _uid in store.stored} == {"Отправленные", "отправленные"}
    # но администратора предупреждаем: возможно, это одна и та же папка
    assert any("различающиеся только регистром" in m for lvl, m in events if lvl == "WARNING")


# ---------------------------------------------------------------------------
#  (б) папка с \Noselect пропускается без ошибки
# ---------------------------------------------------------------------------
def test_noselect_folder_skipped_without_error(monkeypatch):
    fake = FakeIMAP(
        folders=[
            ((b"\\Noselect", b"\\HasChildren"), b"/", "Отправленные"),
            ((b"\\NoSelect",), b"/", "Архив"),        # тот же флаг в другом регистре
            ((b"\\NONEXISTENT",), b"/", "Удалённая"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2018"),
        ],
        messages=_messages("Отправленные/s2018"),
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.folders_total == 1  # осталась только настоящая папка с письмами
    assert fake.select_calls == ["Отправленные/s2018", "Отправленные/s2018"]
    # пропуск контейнера — не ошибка и не «непрочитанная папка»
    assert res.errors == 0 and res.skipped_folders == []
    assert res.messages_new == 2 and res.status_label == "success"
    assert not any("Пропуск папки" in m for _lvl, m in events)


def test_list_folders_marks_unselectable_flags(monkeypatch):
    r"""Регистр флага значения не имеет: \Noselect, \NoSelect, \NOSELECT."""
    fake = FakeIMAP(folders=[
        ((b"\\HasNoChildren",), b"/", "INBOX"),
        ((b"\\Noselect",), b"/", "A"),
        ((b"\\NoSelect",), b"/", "B"),
        ((b"\\NOSELECT",), b"/", "C"),
        ((b"\\NonExistent",), b"/", "D"),
    ])
    conn_cls = _patch_connection(monkeypatch, fake)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p")
    with conn_cls(acc) as conn:
        selectable = {fi.name: fi.selectable for fi in conn.list_folders()}
    assert selectable == {"INBOX": True, "A": False, "B": False, "C": False, "D": False}


# ---------------------------------------------------------------------------
#  (в) отказ SELECT: повтор, пропущенная папка в результате, ответ сервера
# ---------------------------------------------------------------------------
def _axigen_refusal():
    # ровно то, что отдаёт imapclient на «NO failed EXAMINE» от Axigen
    return IMAPClientError("select failed: failed EXAMINE")


def test_select_failure_is_retried_and_reported(monkeypatch):
    fake = FakeIMAP(
        folders=[
            ((b"\\HasNoChildren",), b"/", "INBOX"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2018"),
        ],
        messages=_messages("INBOX"),
        # три отказа: два EXAMINE и запасная попытка обычным SELECT
        select_errors={"Отправленные/s2018": [_axigen_refusal()] * 3},
        status_messages={"Отправленные/s2018": 7},   # письма в папке есть — это потеря
    )
    # сервер объяснил причину в untagged-строке — её тоже нельзя терять
    fake._imap.untagged_responses = {"NO": [b"[ALERT] mailbox is locked by another session"]}

    res, db, store, events = _run_backup(monkeypatch, fake)

    # две попытки EXAMINE и одна запасная SELECT; папка в план не попала
    assert fake.select_calls.count("Отправленные/s2018") == 3
    assert res.skipped_folders == ["Отправленные/s2018"]
    assert res.errors == 1 and res.folders_read == 1

    detail = res.error_details[0]
    assert "Отправленные/s2018" in detail
    assert "попыток: 2" in detail
    assert "Ответ сервера: «failed EXAMINE»" in detail          # слова сервера как есть
    assert "STATUS сервер сообщает: писем 7" in detail           # сколько писем потеряно
    assert "mailbox is locked by another session" in detail      # и его untagged-строка
    assert "Что проверить на сервере:" in detail                 # подсказка администратору

    # копия неполная — это видно в статусе и в итоговой строке
    assert res.status_label == "partial"
    final = [m for _lvl, m in events if m.startswith("Бэкап завершён")][-1]
    assert "не удалось прочитать папки (1): Отправленные/s2018" in final
    assert [lvl for lvl, m in events if m.startswith("Бэкап завершён")] == ["WARNING"]
    # остальной ящик скопирован
    assert res.messages_new == 2


def test_select_retry_recovers_after_temporary_refusal(monkeypatch):
    """Первый отказ временный: вторая попытка открывает папку, потерь нет."""
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "Отправленные/S2019")],
        messages=_messages("Отправленные/S2019"),
        select_errors={"Отправленные/S2019": [_axigen_refusal()]},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert fake.select_calls.count("Отправленные/S2019") == 3  # 2 на план + 1 на загрузку
    assert res.skipped_folders == [] and res.errors == 0
    assert res.messages_new == 2 and res.status_label == "success"


def test_select_error_message_keeps_server_words(monkeypatch):
    """Прямая проверка select(): ошибка несёт ответ сервера и подсказку."""
    fake = FakeIMAP(folders=[], select_errors={"X": [_axigen_refusal()] * 3})
    conn_cls = _patch_connection(monkeypatch, fake)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p")
    from mailarchiver.errors import ImapProtocolError

    with conn_cls(acc) as conn:
        try:
            conn.select("X", readonly=True)
        except ImapProtocolError as exc:
            assert "failed EXAMINE" in exc.message
            assert exc.hint and "ACL" in exc.hint
        else:  # pragma: no cover - ошибка обязана подняться
            raise AssertionError("select() должен был бросить ошибку")
    assert fake.select_calls == ["X", "X", "X"]   # 2 × EXAMINE + запасной SELECT


# ---------------------------------------------------------------------------
#  диагностика: проверка подключения показывает дубли LIST
# ---------------------------------------------------------------------------
def test_probe_account_marks_duplicate_folders(monkeypatch):
    fake = FakeIMAP(folders=[
        ((b"\\HasNoChildren",), b"/", "INBOX"),
        ((b"\\HasNoChildren",), b"/", "Отправленные"),
        ((b"\\HasNoChildren",), b"/", "Отправленные"),
        ((b"\\Noselect", b"\\HasChildren"), b"/", "Архив"),
    ])
    _patch_connection(monkeypatch, fake)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p")
    res = client_mod.probe_account(acc)

    assert res["ok"] is True
    assert res["duplicate_folders"] == ["Отправленные"]
    dupes = [f["duplicate"] for f in res["folders"] if f["name"] == "Отправленные"]
    assert dupes == [False, True]
    archive = [f for f in res["folders"] if f["name"] == "Архив"][0]
    # по флагам видно, ПОЧЕМУ папка не копируется — SELECT для этого не нужен
    assert archive["selectable"] is False and "\\Noselect" in archive["flags"]


# ---------------------------------------------------------------------------
#  (г) папка не открывается по EXAMINE: запасной SELECT, STATUS и пустые папки
# ---------------------------------------------------------------------------
def test_examine_refused_but_plain_select_works(monkeypatch):
    """Axigen отвечает «failed EXAMINE», но обычный SELECT папку открывает.

    Раньше такая папка объявлялась непрочитанной и копия — неполной, хотя
    письма были доступны. Читать через SELECT безопасно: письма скачиваются
    командой BODY.PEEK, флаг \\Seen на сервере не ставится.
    """
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "Отправленные/s2022")],
        messages=_messages("Отправленные/s2022"),
        select_errors={"Отправленные/s2022": [_axigen_refusal(), _axigen_refusal()]},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.skipped_folders == [] and res.errors == 0
    assert res.messages_new == 2 and res.status_label == "success"
    assert fake.select_calls.count("Отправленные/s2022") == 4   # 2 EXAMINE + SELECT + загрузка


def test_unreadable_but_empty_folder_is_not_a_loss(monkeypatch):
    """Папка не открывается, но по STATUS в ней 0 писем — терять нечего.

    Так выглядят битые папки, оставшиеся на сервере: объявлять из-за них копию
    неполной на каждом прогоне неправильно, администратор перестанет замечать
    настоящие пропажи.
    """
    fake = FakeIMAP(
        folders=[
            ((b"\\HasNoChildren",), b"/", "INBOX"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2022_000"),
        ],
        messages=_messages("INBOX"),
        select_errors={"Отправленные/s2022_000": [_axigen_refusal()] * 3},
        status_messages={"Отправленные/s2022_000": 0},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.errors == 0 and res.skipped_folders == []
    assert res.empty_unreadable_folders == ["Отправленные/s2022_000"]
    assert res.status_label == "success"
    assert res.messages_new == 2                       # остальной ящик скопирован
    warned = [m for lvl, m in events if lvl == "WARNING" and "s2022_000" in m]
    assert warned and "ПУСТАЯ" in warned[0]
    final = [m for _lvl, m in events if m.startswith("Бэкап завершён")][-1]
    assert "писем в них нет" in final
    assert "КОПИЯ НЕПОЛНАЯ" not in final


def test_unreadable_folder_hints_at_server_made_duplicate(monkeypatch):
    """Имя вида «s2022_000» рядом с «s2022» — дубликат, созданный сервером."""
    fake = FakeIMAP(
        folders=[
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2022"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2022_000"),
        ],
        messages=_messages("Отправленные/s2022"),
        select_errors={"Отправленные/s2022_000": [_axigen_refusal()] * 3},
        status_messages={"Отправленные/s2022_000": 4},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.skipped_folders == ["Отправленные/s2022_000"] and res.errors == 1
    skip = [m for lvl, m in events if lvl == "WARNING" and m.startswith("Пропуск папки")][0]
    assert "Похоже на дубликат папки «Отправленные/s2022»" in skip
    assert "писем в ней по данным сервера: 4" in skip
    # строка про папку должна быть КОРОТКОЙ: длинная упирается в предел длины
    # события и обрезается ровно на счётчике прогонов
    assert len(skip) < 600, f"строка про папку слишком длинная: {len(skip)}"
    # подробности выводятся отдельным событием — и только один раз за прогон
    details = [m for lvl, m in events if lvl == "INFO" and m.startswith("Подробности по папкам")]
    assert len(details) == 1
    assert "Пропускать папки" in details[0]
    assert "дубликат" in details[0]
    assert "LIST по точному имени" in details[0]


def test_status_unavailable_keeps_folder_as_loss(monkeypatch):
    """Сервер молчит и на STATUS — считаем, что письма потеряны, и говорим об этом."""
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "Архив/битая")],
        select_errors={"Архив/битая": [_axigen_refusal()] * 3},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.skipped_folders == ["Архив/битая"] and res.errors == 1
    assert res.empty_unreadable_folders == []
    assert res.status_label == "failed"                # прочитать не удалось ничего
    final = [m for _lvl, m in events if m.startswith("Бэкап завершён")][-1]
    assert "КОПИЯ НЕПОЛНАЯ" in final


def test_select_error_names_every_attempt(monkeypatch):
    """Отчёт об отказе перечисляет всё, что пробовали: этим он и полезен.

    Администратору почтового сервера нужно показать, что клиент не «не умеет»
    открывать папку, а перебрал все способы: EXAMINE, обычный SELECT, STATUS и
    LIST по точному имени.
    """
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "Отправленные/s2022")],
        select_errors={"Отправленные/s2022": [_axigen_refusal()] * 3},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    detail = res.error_details[0]
    assert "EXAMINE — отказ (попыток: 2)" in detail
    assert "обычный SELECT — отказ" in detail
    assert "на команду STATUS сервер тоже не ответил" in detail
    # сервер имя знает — значит битая сама папка, а не имя
    assert "имя верное, а сама папка на сервере нерабочая" in detail


def test_select_error_detects_name_mismatch(monkeypatch):
    """LIST по точному имени не находит папку — значит шлём не то имя.

    Так выглядит беда с кодировкой или невидимым символом: сервер показал имя
    в общем списке, но своим его не признаёт.
    """
    hidden = "Отправленные/s2022 "          # NBSP на конце имени
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", hidden)],
        select_errors={hidden: [_axigen_refusal()] * 3},
    )
    # сервер знает папку под именем БЕЗ невидимого символа
    fake.folders_exact = []
    monkeypatch.setattr(fake, "list_folders",
                        lambda directory="", pattern="*": ([] if pattern != "*" else list(fake.folders)))
    res, db, store, events = _run_backup(monkeypatch, fake)

    detail = res.error_details[0]
    assert "LIST по точному имени эту папку НЕ находит" in detail
    assert "невидимый символ NBSP" in detail


def test_unopenable_folder_with_children_is_a_container(monkeypatch):
    """Папка не открывается, писем в ней 0, у неё есть вложенные — это контейнер.

    Некоторые серверы забывают пометить такую папку флагом \\Noselect. Своих
    писем она не хранит (STATUS: 0), вложенные копируются отдельно — копия полная.
    """
    fake = FakeIMAP(
        folders=[
            ((b"\\HasChildren",), b"/", "Отправленные"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/2022"),
        ],
        messages=_messages("Отправленные/2022"),
        select_errors={"Отправленные": [_axigen_refusal()] * 3},
        status_messages={"Отправленные": 0},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.errors == 0 and res.skipped_folders == []
    assert res.container_folders == ["Отправленные"]
    assert res.status_label == "success" and res.messages_new == 2
    note = [m for lvl, m in events if "контейнер" in m][0]
    assert "вложенные папки" in note
    final = [m for _lvl, m in events if m.startswith("Бэкап завершён")][-1]
    assert "КОПИЯ НЕПОЛНАЯ" not in final


def test_folder_with_children_and_own_messages_is_a_loss(monkeypatch):
    """Вложенные папки не делают папку «контейнером», если в ней самой есть письма.

    В IMAP папка может одновременно хранить письма и содержать подпапки. Раньше
    такие письма молча объявлялись «папкой-контейнером» при статусе «Успешно».
    """
    fake = FakeIMAP(
        folders=[
            ((b"\\HasChildren",), b"/", "Отправленные"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/2022"),
        ],
        messages=_messages("Отправленные/2022"),
        select_errors={"Отправленные": [_axigen_refusal()] * 3},
        status_messages={"Отправленные": 50},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.container_folders == []
    assert res.skipped_folders == ["Отправленные"] and res.errors == 1
    assert res.status_label == "partial"
    skip = [m for lvl, m in events if m.startswith("Пропуск папки")][0]
    assert "писем в ней по данным сервера: 50" in skip
    final = [m for _lvl, m in events if m.startswith("Бэкап завершён")][-1]
    assert "КОПИЯ НЕПОЛНАЯ" in final


def test_folder_with_children_and_unknown_status_is_not_silent(monkeypatch):
    """STATUS не отвечает, вложенные есть — это не «потерь нет»."""
    fake = FakeIMAP(
        folders=[
            ((b"\\HasChildren",), b"/", "Отправленные"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/2022"),
        ],
        messages=_messages("Отправленные/2022"),
        select_errors={"Отправленные": [_axigen_refusal()] * 3},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.container_folders == [] and res.skipped_folders == ["Отправленные"]
    skip = [m for lvl, m in events if m.startswith("Пропуск папки")][0]
    assert "возможно, это контейнер, но проверить нельзя" in skip


# ---------------------------------------------------------------------------
#  (д) проверка всех папок по кнопке
# ---------------------------------------------------------------------------
def test_diagnose_folders_sorts_folders_by_verdict(monkeypatch):
    fake = FakeIMAP(
        folders=[
            ((b"\\HasNoChildren",), b"/", "INBOX"),
            ((b"\\Noselect", b"\\HasChildren"), b"/", "Архив"),
            ((b"\\HasChildren",), b"/", "Отправленные"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2022"),
            ((b"\\HasNoChildren",), b"/", "Отправленные/s2022_000"),
            ((b"\\HasNoChildren",), b"/", "Спам"),
        ],
        messages=_messages("INBOX", "Отправленные/s2022"),
        select_errors={
            "Отправленные": [_axigen_refusal()],        # контейнер без \Noselect
            "Отправленные/s2022_000": [_axigen_refusal()],
        },
        status_messages={"Отправленные/s2022_000": 12, "Отправленные": 0},
    )
    _patch_connection(monkeypatch, fake)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p",
                         folder_exclude=["Спам"])
    d = client_mod.diagnose_folders(acc)

    assert d["ok"] is True
    by_name = {f["name"]: f for f in d["folders"]}
    assert by_name["INBOX"]["verdict"] == "ok" and by_name["INBOX"]["messages"] == 2
    assert by_name["Архив"]["verdict"] == "noselect"
    assert by_name["Отправленные"]["verdict"] == "container"
    assert by_name["Отправленные/s2022"]["verdict"] == "ok"
    assert by_name["Отправленные/s2022_000"]["verdict"] == "broken"
    assert by_name["Спам"]["verdict"] == "excluded"
    # итог: потеряно ровно то, что не читается
    assert d["broken_folders"] == ["Отправленные/s2022_000"]
    assert d["messages_lost"] == 12
    assert d["counts"]["ok"] == 2 and d["counts"]["container"] == 1


def test_diagnose_folders_reports_connection_error(monkeypatch):
    """Ошибку подключения диагностика возвращает в результате, а не исключением."""
    class _Broken(client_mod.ImapConnection):
        def connect(self):
            from mailarchiver.errors import ImapConnectionError
            raise ImapConnectionError("нет связи", hint="проверьте адрес")

    monkeypatch.setattr(client_mod, "ImapConnection", _Broken)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p")
    d = client_mod.diagnose_folders(acc)
    assert d["ok"] is False and "нет связи" in d["error"] and d["hint"]


# ---------------------------------------------------------------------------
#  (е) папка, нечитаемая много прогонов подряд, перестаёт быть «ошибкой»
# ---------------------------------------------------------------------------
def _engine_and_account(monkeypatch, fake, **kw):
    _patch_connection(monkeypatch, fake)
    db, store = FakeDB(), FakeStore()
    engine = backup_mod.BackupEngine(db, store, client_mod.ConnectOptions(), **kw)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p")
    return engine, acc, db, store


def test_chronically_unreadable_folder_stops_being_an_error(monkeypatch):
    """Три прогона папка — ошибка, дальше «известная нечитаемая».

    Счётчик ошибок перестаёт расти, но неполнота остаётся видна в статусе.
    """
    bad = "Отправленные/s2022"
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "INBOX"),
                 ((b"\\HasNoChildren",), b"/", bad)],
        messages=_messages("INBOX"),
        select_errors={bad: [_axigen_refusal()] * 60},
    )
    engine, acc, db, _store = _engine_and_account(monkeypatch, fake, unreadable_grace_runs=3)

    runs = []
    for _ in range(4):
        events = []
        runs.append((engine.run(acc, event_cb=lambda lvl, m: events.append((lvl, m))), events))

    assert [r.errors for r, _ in runs] == [1, 1, 1, 0]
    assert [r.status_label for r, _ in runs] == ["partial"] * 4
    assert all(not r.complete for r, _ in runs)
    assert runs[3][0].known_unreadable_folders == [bad]
    assert runs[3][0].skipped_folders == []

    # предупреждение никуда не делось — просто перестало быть ошибкой
    note = [m for lvl, m in runs[3][1] if bad in m and lvl == "WARNING"][0]
    assert "4-й прогон подряд" in note and "копия неполная" in note
    final = [m for _lvl, m in runs[3][1] if m.startswith("Бэкап завершён")][-1]
    assert "Известные нечитаемые папки (1)" in final and "КОПИЯ НЕПОЛНАЯ" in final
    # а в первых прогонах видно, сколько осталось до этого
    warn1 = [m for lvl, m in runs[0][1] if m.startswith("Пропуск папки")][0]
    assert "ещё 3" in warn1


def test_recovered_folder_resets_the_counter(monkeypatch):
    """Папка снова открылась — история отказов забыта, письма скопированы."""
    bad = "Отправленные/s2022"
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", bad)],
        messages=_messages(bad),
        select_errors={bad: [_axigen_refusal()] * 6},   # 2 EXAMINE + SELECT на каждый из 2 прогонов
    )
    engine, acc, db, _store = _engine_and_account(monkeypatch, fake, unreadable_grace_runs=3)

    first = engine.run(acc)
    second = engine.run(acc)
    assert first.errors == 1 and second.errors == 1
    assert db.problems[(1, bad)]["fails"] == 2

    third = engine.run(acc)                  # отказы кончились — папка открылась
    assert third.errors == 0 and third.messages_new == 2
    assert (1, bad) not in db.problems       # счётчик сброшен


def test_grace_can_be_switched_off(monkeypatch):
    """С нулём папка остаётся ошибкой всегда — для тех, кому нужен строгий режим."""
    bad = "Архив/битая"
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", bad)],
        select_errors={bad: [_axigen_refusal()] * 60},
    )
    engine, acc, _db, _store = _engine_and_account(monkeypatch, fake, unreadable_grace_runs=0)
    for _ in range(5):
        res = engine.run(acc)
    assert res.errors == 1 and res.skipped_folders == [bad]
    assert res.known_unreadable_folders == []


def test_skip_message_fits_the_event_limit(monkeypatch):
    """Строка про пропущенную папку не должна обрезаться пределом длины события.

    Раньше полный текст (с подсказкой и пояснением про дубликат) занимал больше
    тысячи символов и обрезался ровно на счётчике прогонов — самой нужной части.
    """
    from mailarchiver.database import Database

    bad = "Отправленные/s2022"
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", bad),
                 ((b"\\HasNoChildren",), b"/", bad + "_000")],
        select_errors={bad: [_axigen_refusal()] * 3, bad + "_000": [_axigen_refusal()] * 3},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    skips = [m for lvl, m in events if m.startswith("Пропуск папки")]
    assert len(skips) == 2
    for message in skips:
        assert len(message) < Database.JOB_EVENT_MAX_CHARS, f"{len(message)} символов"
        assert "прогон подряд" in message           # счётчик виден, а не обрезан
    # объяснение выводится один раз на весь прогон, а не для каждой папки
    assert len([m for lvl, m in events if m.startswith("Подробности по папкам")]) == 1


# ---------------------------------------------------------------------------
#  (ж) обрывы связи, битые письма, место на диске
# ---------------------------------------------------------------------------
def test_connection_drop_while_planning_reconnects_and_continues(monkeypatch):
    """Обрыв связи — не отказ папки: переподключение и работа дальше."""
    import imaplib
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "INBOX"),
                 ((b"\\HasNoChildren",), b"/", "Архив")],
        messages=_messages("INBOX", "Архив"),
        select_errors={"Архив": [imaplib.IMAP4.abort("socket error: EOF")]},
    )
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.errors == 0 and res.skipped_folders == []
    assert res.messages_new == 4 and res.status_label == "success"
    assert res.reconnects == 1
    assert db.problems == {}          # исправная папка НЕ копит «неудачи»
    assert any("Переподключение" in m for _lvl, m in events)


def test_connection_drop_while_fetching_resumes_the_folder(monkeypatch):
    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "INBOX")],
                    messages={"INBOX": {i: RAW for i in range(1, 6)}})
    fake.drop_on_fetch = 1
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.messages_new == 5 and res.errors == 0 and res.reconnects == 1
    assert len(db.indexed) == 5 and len(store.stored) == 5


def test_one_broken_message_does_not_block_the_folder(monkeypatch):
    """Сервер не отдаёт одно письмо — остальные копируются, ошибка видна."""
    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "INBOX")],
                    messages={"INBOX": {i: RAW for i in range(1, 11)}})
    fake.fetch_fail = {4}
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.messages_new == 9 and res.messages_failed == 1
    assert res.errors == 1 and res.status_label == "partial"
    assert sorted(uid for _f, uid in store.stored) == [1, 2, 3, 5, 6, 7, 8, 9, 10]
    assert any("UID 4" in m and "отказался" in m for _lvl, m in events)


def test_message_not_returned_by_fetch_is_classified(monkeypatch):
    """Письмо не пришло в FETCH: удалено на сервере — не ошибка; лежит в папке — ошибка."""
    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "INBOX")],
                    messages={"INBOX": {i: RAW for i in range(1, 6)}})
    fake.not_returned = {4}               # UID 4 сервер не отдаёт, хотя оно в папке
    fake.vanish_on_fetch = {2}            # UID 2 удалили во время копирования
    res, db, store, events = _run_backup(monkeypatch, fake)

    assert res.messages_new == 3
    assert res.messages_vanished == 1 and res.messages_failed == 1
    assert res.errors == 1
    assert any("UID 4" in m for _lvl, m in events)


def test_message_returned_only_in_parts_is_saved(monkeypatch):
    """Журнал 12.11.2026: письмо не отдаётся целиком — пробуем заголовок и текст отдельно и сохраняем."""
    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "INBOX")],
                    messages={"INBOX": {i: RAW for i in range(1, 4)}})
    fake.not_returned = {2}
    fake.split_ok = {2}
    res, db, store, events = _run_backup(monkeypatch, fake)
    assert res.messages_new == 3 and res.messages_failed == 0 and res.errors == 0
    assert any("повторном запросе" in m for _lvl, m in events)
    assert ("INBOX", 2) in store.stored


def test_empty_message_is_a_warning_not_a_loss(monkeypatch):
    """Письмо длиной 0 байт: сервер «не отдаёт» его тело, но это не повреждение — предупреждение, не ошибка."""
    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "INBOX")],
                    messages={"INBOX": {1: RAW, 2: b"", 3: RAW}})
    res, db, store, events = _run_backup(monkeypatch, fake)
    assert res.messages_new == 2 and res.messages_failed == 0 and res.errors == 0
    assert res.messages_skipped == 1
    assert any(lvl == "WARNING" and "0 байт" in m for lvl, m in events)


def test_lost_message_report_says_how_to_find_it(monkeypatch):
    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "Мегатрон")],
                    messages={"Мегатрон": {52780: RAW, 52781: RAW}})
    fake.not_returned = {52781}
    res, db, store, events = _run_backup(monkeypatch, fake)
    assert res.messages_failed == 1
    err = [m for lvl, m in events if lvl == "ERROR"]
    assert err and "UID 52781" in err[0] and f"{len(RAW)} Б" in err[0] and "ни целиком, ни по частям" in err[0]


def test_disk_full_aborts_the_run_and_keeps_the_index(monkeypatch):
    """Место кончилось — прогон прерывается сразу, уже скачанное — в индексе."""
    import pytest
    from mailarchiver.errors import DiskSpaceError

    fake = FakeIMAP(folders=[((b"\\HasNoChildren",), b"/", "INBOX")],
                    messages={"INBOX": {i: RAW for i in range(1, 11)}})
    _patch_connection(monkeypatch, fake)
    db = FakeDB()

    class _Store(FakeStore):
        def store_message(self, account_id, folder, delimiter, uid, raw, flags=(), internaldate=None):
            if len(self.stored) >= 3:
                raise DiskSpaceError("Недостаточно места на диске")
            return super().store_message(account_id, folder, delimiter, uid, raw, flags, internaldate)

    store = _Store()
    engine = backup_mod.BackupEngine(db, store, client_mod.ConnectOptions())
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p")
    with pytest.raises(DiskSpaceError):
        engine.run(acc)
    assert len(db.indexed) == 3           # записи индекса не потеряны (flush в finally)


def test_header_meta_uses_only_the_header_block():
    """Тема/отправитель и Message-ID — из блока заголовков, в том числе свёрнутый
    Message-ID после 13 КБ служебных заголовков (Exchange Online, ARC, DKIM)."""
    filler = b"".join(b"X-Filler-%d: " % i + b"a" * 120 + b"\r\n" for i in range(110))
    raw = (b"From: =?utf-8?b?0JjQstCw0L0=?= <ivan@example.com>\r\n" + filler +
           b"Subject: =?utf-8?b?0J/RgNC40LLQtdGC?=\r\nMessage-ID:\r\n <id-1@example.com>\r\n"
           b"Content-Type: multipart/mixed; boundary=x\r\n\r\n--x\r\n\r\nbody\r\n--x--\r\n")
    assert len(filler) > 8192
    subject, from_addr, has_attach = backup_mod.BackupEngine._extract_meta(raw)
    assert subject == "Привет" and from_addr == "ivan@example.com" and has_attach == 1
    assert backup_mod.BackupEngine._extract_message_id(raw) == "<id-1@example.com>"


def test_uid_set_compacts_ranges():
    assert client_mod.uid_set([1, 2, 3, 5, 7, 8]) == "1:3,5,7:8"
    assert client_mod.uid_set([9]) == "9" and client_mod.uid_set([]) == ""


def test_diagnose_uses_the_same_exclusions_as_backup(monkeypatch):
    """Папка, вложенная в исключённую (или исключённая глобально), — не «потеря»."""
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b"/", "INBOX"),
                 ((b"\\HasChildren",), b"/", "Архив"),
                 ((b"\\HasNoChildren",), b"/", "Архив/2020"),
                 ((b"\\HasNoChildren",), b"/", "Спам")],
        messages=_messages("INBOX"),
        select_errors={"Архив/2020": [_axigen_refusal()]},
        status_messages={"Архив/2020": 40},
    )
    _patch_connection(monkeypatch, fake)
    acc = models.Account(id=1, name="Ящик", host="h", username="u", password="p",
                         folder_exclude=["Архив"])
    d = client_mod.diagnose_folders(acc, global_exclude=["спам"])
    verdicts = {f["name"]: f["verdict"] for f in d["folders"]}
    assert verdicts == {"INBOX": "ok", "Архив": "excluded", "Архив/2020": "excluded", "Спам": "excluded"}
    assert d["broken_folders"] == [] and d["messages_lost"] == 0


def test_unreadable_folder_remembers_server_delimiter(monkeypatch):
    """Разделитель папок сервера запоминается вместе с нечитаемой папкой (для сравнения прежней копии)."""
    bad = "Архив.2019"
    fake = FakeIMAP(
        folders=[((b"\\HasNoChildren",), b".", "INBOX"),
                 ((b"\\HasNoChildren",), b".", bad)],
        messages=_messages("INBOX"),
        select_errors={bad: [_axigen_refusal()] * 6},
    )
    engine, acc, db, _store = _engine_and_account(monkeypatch, fake)
    engine.run(acc, event_cb=lambda lvl, m: None)
    assert db.problems[(acc.id, bad)]["delimiter"] == "."
