"""
Снимки базы данных: согласованная копия ``mailarchiver.db`` на момент снятия.

В базе — индекс писем (без него архив нельзя ни просматривать, ни выгружать),
ящики с зашифрованными паролями, расписания, настройки и история. Снимок
делается «на ходу» средствами SQLite (backup API): служба и задания не
останавливаются, а в копию попадает целостное состояние на одну точку времени.

Файлы: ``<каталог данных>/snapshots/mailarchiver-ГГГГММДДTЧЧММССZ.db.gz`` — сжатые
gzip; если включено шифрование копии, снимок дополнительно шифруется тем же
ключом (``….db.gz.enc``) — чтобы при выносе на другой сервер по нему нельзя
было прочитать темы писем и адреса. Хранятся последние N снимков
(``replica.db_snapshot_keep``), копия вне сервера получает те же файлы.

База на PostgreSQL (1.24.0): снимок — выгрузка схемы службы программой ``pg_dump``
(SQL, ``mailarchiver-….sql.gz[.enc]``), тоже согласованная на момент начала;
восстанавливается командой ``mailarchiver restore-snapshot``. С 1.27.2 выгрузку выполняет сама служба (psycopg,
по одному оператору), а не ``psql``: команды ``psql`` не выполняются никогда. Перед выполнением выгрузка
проверяется (:class:`_DumpGuard`, 1.25.0): операторы, которых pg_dump не пишет, — отказ.

Подпись (1.26.0): рядом со снимком — ``….sig``: SHA-256 файла и HMAC от неё ключом, производным от
secret.key (:func:`write_signature`). ``restore-snapshot`` проверяет подпись до разворачивания: подложенный в
копию вне сервера файл (база SQLite с триггерами, выгрузка с лишними операторами) не пройдёт, даже если
снимки не шифруются. Файлы ``.sig`` удаляются и копируются вне сервера вместе со снимками.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import itertools
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from ..errors import StorageError
from ..logging_setup import get_logger
from ..util import ensure_dir, disk_free_bytes

log = get_logger("snapshots")

SNAP_DIRNAME = "snapshots"
_NAME_RE = re.compile(r"^mailarchiver-(\d{8}T\d{6}Z)(?:-(\d{1,4}))?\.(db|sql)\.gz(\.enc)?$")
#: Последняя строка выгрузки pg_dump: без неё выгрузка оборвана.
_PG_DUMP_END = b"PostgreSQL database dump complete"
_LOCK = threading.Lock()
_COPY_CHUNK = 1024 * 1024
SIG_SUFFIX = ".sig"
_SIG_FORMAT = "mailarchiver-snapshot-signature"
_SIG_LABEL = "snapshot-signature-v1"


def snapshot_dir(cfg) -> str:
    return os.path.join(cfg.data_dir, SNAP_DIRNAME)


#: Насколько дата в имени файла может опережать часы сервера (1.27.2). Дальше — файл «из будущего»: часы сервера
#: когда-то убегали вперёд или файл пришёл извне (``replica-pull``). Такой файл не считается самым свежим (иначе
#: снимки перестали бы сниматься до его даты) и при обрезке удаляется первым.
FUTURE_SKEW_S = 3600
_FUTURE_WARNED: set = set()


def list_snapshots(cfg, *, strict: bool = False) -> List[Dict]:
    """Снимки, самые свежие первыми: имя, путь, размер, время (UTC), зашифрован ли, подписан ли. Снимки с датой
    «из будущего» (``future``) — в конце списка, как самые старые (1.27.2)."""
    folder = snapshot_dir(cfg)
    now = datetime.now(timezone.utc)
    out = []
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return out
    for name in names:
        match = _NAME_RE.match(name)
        if not match:
            continue
        path = os.path.join(folder, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            if strict:
                raise
            continue
        try:
            created = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:                  # 20261399T… — не дата
            continue
        future = (created - now).total_seconds() > FUTURE_SKEW_S
        out.append({"name": name, "path": path, "size": size, "created_at": created.isoformat(),
                    "encrypted": bool(match.group(4)), "signed": os.path.exists(path + SIG_SUFFIX),
                    "kind": "postgresql" if match.group(3) == "sql" else "sqlite", "future": future,
                    "_order": (not future, match.group(1), int(match.group(2) or 0))})
    out.sort(key=lambda item: item["_order"], reverse=True)
    for item in out:
        del item["_order"]
    return out


def newest_age_s(cfg) -> Optional[float]:
    """Возраст самого свежего снимка, с; None — снимков нет (снимки «из будущего» не в счёт, 1.27.2)."""
    snaps = list_snapshots(cfg)
    for snap in snaps:
        if snap["future"] and snap["name"] not in _FUTURE_WARNED:
            _FUTURE_WARNED.add(snap["name"])
            log.warning("Снимок базы %s датирован будущим (часы сервера убегали вперёд или файл положен извне) — "
                        "свежим не считается и при обрезке удаляется первым.", snap["name"])
    if not snaps or snaps[0]["future"]:
        return None
    created = datetime.fromisoformat(snaps[0]["created_at"])
    return (datetime.now(timezone.utc) - created).total_seconds()


def prune(cfg, keep: int) -> int:
    """Оставить ``keep`` самых свежих снимков (не меньше одного); подписи — вместе со снимками."""
    keep = max(1, int(keep))
    removed = 0
    for item in list_snapshots(cfg)[keep:]:
        try:
            os.unlink(item["path"])
            removed += 1
        except OSError as exc:
            log.warning("Не удалось удалить старый снимок базы %s: %s", item["path"], exc)
            continue
        try:
            os.unlink(item["path"] + SIG_SUFFIX)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("Не удалось удалить подпись снимка %s: %s", item["path"] + SIG_SUFFIX, exc)
    folder = snapshot_dir(cfg)
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return removed
    for name in names:                       # подпись без снимка (снимок удалили руками)
        if name.endswith(SIG_SUFFIX) and _NAME_RE.match(name[:-len(SIG_SUFFIX)]) \
                and not os.path.exists(os.path.join(folder, name[:-len(SIG_SUFFIX)])):
            try:
                os.unlink(os.path.join(folder, name))
            except OSError:
                pass
    return removed


# ---------------------------------------------------------------------------
#  Подпись снимка (1.26.0)
# ---------------------------------------------------------------------------
def _sig_key(box) -> bytes:
    return box.derive(_SIG_LABEL)


def _sig_kid(key: bytes) -> str:
    return hashlib.sha256(b"mailarchiver-snapshot-kid:" + key).hexdigest()[:16]


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_COPY_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _sig_mac(key: bytes, digest: str) -> str:
    return hmac.new(key, f"{_SIG_FORMAT}\n1\n{digest}".encode("ascii"), hashlib.sha256).hexdigest()


def signature_text(box, path: str) -> str:
    """Содержимое файла подписи для снимка ``path``."""
    key = _sig_key(box)
    digest = file_sha256(path)
    return json.dumps({"format": _SIG_FORMAT, "version": 1, "sha256": digest, "hmac": _sig_mac(key, digest),
                       "kid": _sig_kid(key)}, indent=1) + "\n"


def write_signature(box, path: str, sig_path: Optional[str] = None) -> str:
    sig_path = sig_path or path + SIG_SUFFIX
    from ..util import atomic_write_text
    atomic_write_text(sig_path, signature_text(box, path), mode=0o600)
    return sig_path


def verify_signature(box, path: str, sig_path: Optional[str] = None) -> Dict:
    """Проверить подпись снимка: ``{"status": ok | missing | no_key | other_key | bad, "message": …}``.
    ``sig_path`` — файл подписи, если снимок проверяется в копии (по умолчанию — рядом со снимком)."""
    sig_path = sig_path or path + SIG_SUFFIX
    if not os.path.exists(sig_path):
        return {"status": "missing", "message": "Подписи снимка (.sig) нет — снимок сделан до 1.26.0 или подпись "
                                                "не скопирована."}
    if box is None:
        return {"status": "no_key", "message": "Нет файла secret.key — подпись нечем проверить."}
    try:
        with open(sig_path, "r", encoding="utf-8") as fh:
            sig = json.loads(fh.read(64 * 1024))
        if not isinstance(sig, dict) or sig.get("format") != _SIG_FORMAT:
            raise ValueError("не та подпись")
        mac = sig.get("hmac")
        if not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{64}", mac):
            raise ValueError("неверный формат HMAC")
    except (OSError, ValueError) as exc:
        return {"status": "bad", "message": f"Файл подписи не читается: {exc}"}
    key = _sig_key(box)
    if sig.get("kid") != _sig_kid(key):
        return {"status": "other_key", "message": "Снимок подписан другим ключом secret.key (другой сервер или ключ "
                                                  "сменился)."}
    digest = file_sha256(path)
    if not hmac.compare_digest(mac, _sig_mac(key, digest)) or sig.get("sha256") != digest:
        return {"status": "bad", "message": "Подпись не совпадает: снимок изменён или повреждён после снятия."}
    return {"status": "ok", "message": "Подпись снимка верна."}


def _clean_leftovers(folder: str) -> None:
    for name in os.listdir(folder):
        if name.startswith(".tmp-"):
            try:
                os.unlink(os.path.join(folder, name))
            except OSError:
                pass


def pg_tool(name: str) -> str:
    """Путь к ``pg_dump`` или понятная ошибка (разворачивает снимок с 1.27.2 сама служба, без ``psql``)."""
    found = shutil.which(name)
    if not found:
        raise StorageError(f"Не найдена программа {name}: без неё снимок базы PostgreSQL не снять.",
                           hint="Установите клиент PostgreSQL той же или более новой версии, что и сервер базы "
                                "(Debian/Ubuntu: apt install postgresql-client-16).")
    return found


def _pg_dump(svc, gz_path: str) -> None:
    """Выгрузить схему службы в ``gz_path`` (SQL, gzip)."""
    from .. import pgcompat
    conninfo, schema = pgcompat.split_url(svc.cfg.db_url)
    dbname, env = pgcompat.libpq_env(conninfo)
    cmd = [pg_tool("pg_dump"), "--format=plain", "--no-owner", "--no-privileges", "--quote-all-identifiers",
           f"--schema={schema}", f"--dbname={dbname}"]
    tail = b""
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, env=env)
        try:
            with gzip.open(gz_path, "wb", compresslevel=6) as out:
                while True:
                    chunk = proc.stdout.read(_COPY_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    tail = (tail + chunk)[-4096:]
        finally:
            proc.stdout.close()
            code = proc.wait()
        err.seek(0)
        message = err.read().decode("utf-8", "replace").strip()
    if code != 0:
        hint = "Проверьте адрес базы и права пользователя базы."
        if "version mismatch" in message:
            hint = "Версия pg_dump старше сервера базы: установите клиент PostgreSQL той же версии, что сервер."
        raise StorageError(f"pg_dump завершился с ошибкой ({code}): {message[-500:]}", hint=hint)
    if _PG_DUMP_END not in tail:
        raise StorageError("Выгрузка базы PostgreSQL оборвалась (нет последней строки pg_dump).",
                           hint="Повторите снимок; если ошибка повторяется — проверьте журнал сервера базы.")


def snapshot_cipher(svc):
    """Не подменять требуемое шифрование открытым снимком при недоступном ключе."""
    cipher = svc.store.cipher if svc.store.encrypt else None
    if svc.store.encryption_blocked or (svc.rt("storage", "encrypt") and cipher is None):
        raise StorageError(svc.store.encryption_blocked or "Ключ шифрования снимка недоступен.",
                           hint="Восстановите ключ и повторите снимок. Прежние снимки сохранены.")
    return cipher


def make_snapshot(svc, *, keep: Optional[int] = None) -> Dict:
    """Снять снимок базы. Возвращает описание снимка.

    Порядок: backup API → проверка целостности копии (``PRAGMA quick_check``) →
    gzip → (шифрование) → атомарное переименование. Бракованный снимок не
    сохраняется: если проверка нашла повреждения, это повод немедленно
    разобраться с самой базой, а не хранить копию повреждённых данных.
    """
    cfg = svc.cfg
    folder = ensure_dir(snapshot_dir(cfg), 0o700)
    pg = bool(getattr(svc.db, "is_pg", False))
    with _LOCK:
        cipher = snapshot_cipher(svc)
        _clean_leftovers(folder)
        if not pg:
            try:
                os.stat(cfg.db_path)
            except OSError as exc:
                raise StorageError(f"Исходная база недоступна: {exc}") from exc
        db_size = svc.db.size_bytes() if pg else 0
        for suffix in (() if pg else ("", "-wal")):
            try:
                db_size += os.path.getsize(cfg.db_path + suffix)
            except OSError:
                pass
        free = disk_free_bytes(folder)
        need = int(db_size * 1.6) + 64 * 1024 * 1024
        if free < need:
            raise StorageError(
                f"Недостаточно места для снимка базы: свободно {free // (1024 * 1024)} МБ, "
                f"нужно около {need // (1024 * 1024)} МБ.",
                hint="Освободите место в каталоге данных или уменьшите число хранимых снимков.")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        ext = "sql" if pg else "db"
        raw_tmp = os.path.join(folder, f".tmp-{stamp}.{ext}")
        gz_tmp = raw_tmp + ".gz"
        enc_tmp = gz_tmp + ".enc"
        sig_tmp = raw_tmp + SIG_SUFFIX
        started = time.time()
        try:
            if pg:
                _pg_dump(svc, gz_tmp)
            else:
                _sqlite_snapshot(cfg, raw_tmp, gz_tmp, svc.db.get_meta("replica_marker_id"))
            if cipher is not None:
                size = os.path.getsize(gz_tmp)
                with open(gz_tmp, "rb") as fin, open(enc_tmp, "wb") as fout:
                    cipher.encrypt_stream(fin, fout, size)
                    fout.flush()
                    os.fsync(fout.fileno())
                os.unlink(gz_tmp)
                final_tmp, final_name = enc_tmp, f"mailarchiver-{stamp}.{ext}.gz.enc"
            else:
                with open(gz_tmp, "rb") as fh:
                    os.fsync(fh.fileno())
                final_tmp, final_name = gz_tmp, f"mailarchiver-{stamp}.{ext}.gz"
            if cipher is not snapshot_cipher(svc):
                raise StorageError("Режим шифрования изменился во время снятия снимка. Повторите операцию.")
            # Смена режима шифрования или типа БД не должна обнулять порядковый
            # номер внутри секунды. Иначе prune(keep=1) может стереть новый снимок.
            used = [int(m.group(2) or 1) for m in map(_NAME_RE.match, os.listdir(folder))
                    if m and m.group(1) == stamp]
            if used:
                final_name = final_name.replace(stamp, f"{stamp}-{max(used) + 1}", 1)
            final = os.path.join(folder, final_name)
            box = getattr(svc.db, "secret", None)
            if box is not None and hasattr(box, "derive"):
                # подпись — раньше снимка: снимка без подписи в каталоге не бывает
                write_signature(box, final_tmp, sig_tmp)
                os.replace(sig_tmp, final + SIG_SUFFIX)
            os.replace(final_tmp, final)
            os.chmod(final, 0o600)
        finally:
            for leftover in (raw_tmp, gz_tmp, enc_tmp, sig_tmp):
                if os.path.exists(leftover):
                    try:
                        os.unlink(leftover)
                    except OSError:
                        pass
        info = {"name": final_name, "path": final, "size": os.path.getsize(final),
                "encrypted": cipher is not None, "signed": os.path.exists(final + SIG_SUFFIX),
                "seconds": round(time.time() - started, 1),
                "db_size": db_size}
        if keep is None:
            try:
                keep = int(svc.rt("replica", "db_snapshot_keep") or 3)
            except (TypeError, ValueError):
                keep = 3
        info["pruned"] = prune(cfg, keep)
        log.info("Снимок базы: %s (%.1f МБ из %.1f МБ, %.1f с).", final_name, info["size"] / 1048576,
                 db_size / 1048576, info["seconds"])
        return info


def _read_sqlite(path: str, *, immutable: bool = False):
    # immutable применимо только к закрытой копии. Основную БД обязательно читать с WAL.
    uri = Path(path).resolve().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    return sqlite3.connect(uri, uri=True, timeout=60)


def _check_sqlite(db, marker: Optional[str] = None) -> None:
    verdict = db.execute("PRAGMA quick_check").fetchone()
    if not verdict or verdict[0] != "ok":
        raise StorageError(f"Проверка целостности снимка базы нашла повреждения: {str(verdict)[:300]}")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"accounts", "messages", "meta"}.issubset(tables):
        raise StorageError("Снимок не содержит обязательных таблиц MailArchiver.")
    if marker and db.execute("SELECT value FROM meta WHERE key='replica_marker_id'").fetchone() != (marker,):
        raise StorageError("Идентификатор архива в снимке не совпадает с действующим.")


def _sqlite_snapshot(cfg, raw_tmp: str, gz_tmp: str, marker: Optional[str] = None) -> None:
    """Копия файла SQLite через backup API, проверка, gzip."""
    try:
        with closing(_read_sqlite(cfg.db_path)) as src, closing(sqlite3.connect(raw_tmp)) as dst:
            src.backup(dst)
            _check_sqlite(dst, marker)
    except sqlite3.Error as exc:
        raise StorageError(f"Не удалось прочитать базу для снимка: {exc}",
                           hint="Проверьте путь и целостность базы. Прежние снимки не удалены.") from exc
    with open(raw_tmp, "rb") as fin, gzip.open(gz_tmp, "wb", compresslevel=6) as fout:
        shutil.copyfileobj(fin, fout, _COPY_CHUNK)
    os.unlink(raw_tmp)


def ensure_fresh(svc, max_age_s: float) -> Optional[Dict]:
    """Снять снимок, если самый свежий старше ``max_age_s`` (или снимков нет)."""
    encrypted = snapshot_cipher(svc) is not None
    kind = "postgresql" if svc.db.is_pg else "sqlite"
    age = newest_age_s(svc.cfg)
    if age is not None and age < max_age_s:
        snaps = list_snapshots(svc.cfg, strict=True)
        if snaps and snaps[0]["encrypted"] == encrypted and snaps[0]["kind"] == kind and snaps[0]["signed"]:
            return None
    return make_snapshot(svc)


def maybe_daily_snapshot(svc) -> Optional[Dict]:
    """Ежедневный снимок из часового обслуживания (если снимки включены)."""
    try:
        keep = int(svc.rt("replica", "db_snapshot_keep") or 0)
    except (TypeError, ValueError):
        keep = 0
    if keep <= 0:
        return None
    return ensure_fresh(svc, 23 * 3600)


def _publish_sqlite(tmp: str, dest: str, keep_as: Optional[str]) -> None:
    """Публикация при остановленной службе. Старый файл остаётся на месте до атомарной замены."""
    backup = keep_as or tmp + ".previous"
    suffixes = ("", "-wal", "-shm", "-journal")
    def present(path):
        try:
            os.lstat(path)
        except FileNotFoundError:
            return False
        return True

    if any(present(backup + suffix) for suffix in suffixes):
        raise StorageError(f"Резервная база {backup} уже существует. Укажите другое имя.")
    moved = []
    published = False
    try:
        if present(dest):
            # Для отката после повторного открытия достаточно второй ссылки на прежний файл.
            try:
                os.link(dest, backup)
            except OSError:
                # Например, на сетевом диске нет поддержки жёстких ссылок.
                with open(dest, "rb") as src, open(backup, "xb") as out:
                    moved.append("")
                    os.chmod(backup, 0o600)
                    shutil.copyfileobj(src, out, _COPY_CHUNK)
                    out.flush()
                    os.fsync(out.fileno())
            else:
                moved.append("")
        for suffix in suffixes[1:]:
            try:
                os.replace(dest + suffix, backup + suffix)
            except FileNotFoundError:
                continue
            moved.append(suffix)
        os.replace(tmp, dest)
        published = True
        with closing(_read_sqlite(dest, immutable=True)) as db:
            _check_sqlite(db)
    except BaseException as exc:
        failures = []
        if published and "" not in moved:
            try:
                os.unlink(dest)
            except OSError as error:
                failures.append(str(error))
        for suffix in reversed(moved):
            try:
                if suffix == "" and not published:
                    os.unlink(backup)
                else:
                    os.replace(backup + suffix, dest + suffix)
            except OSError as error:
                failures.append(str(error))
        if failures:
            raise StorageError(f"Не удалось полностью вернуть рабочую базу: {', '.join(failures)}",
                               hint=f"Не запускайте службу. Проверьте файлы {dest} и {backup}.") from exc
        raise
    if not keep_as:
        for suffix in moved:
            try:
                os.unlink(backup + suffix)
            except OSError as exc:
                log.warning("Не удалось удалить временную копию %s: %s", backup + suffix, exc)


def restore_snapshot(snapshot_path: str, dest_db: str, cipher=None, *, keep_as: Optional[str] = None) -> int:
    """Развернуть снимок в файл базы ``dest_db`` (через временный файл).

    Зашифрованный снимок (``.enc``) требует ключ шифрования копии. Существующая база (с ``-wal``/``-shm``)
    переименовывается в ``keep_as`` (без него — заменяется) **только после** того, как новый файл
    распакован и проверен: битый снимок или неверный ключ оставляют прежнюю базу на месте (1.25.0).
    Возвращает размер получившейся базы.
    """
    if not os.path.isfile(snapshot_path):
        raise StorageError(f"Файл снимка не найден: {snapshot_path}")
    tmp = None
    try:
        with open(snapshot_path, "rb") as raw, tempfile.NamedTemporaryFile(
            prefix=".restore-", dir=os.path.dirname(dest_db) or ".", delete=False
        ) as out:
            tmp = out.name
            stream, reader = _open_dump(snapshot_path, raw, cipher)
            try:
                with gzip.GzipFile(fileobj=stream, mode="rb") as gz:
                    shutil.copyfileobj(gz, out, _COPY_CHUNK)
            finally:
                if reader is not None:
                    reader.close()
            out.flush()
            os.fsync(out.fileno())
            size = out.tell()
        with closing(_read_sqlite(tmp, immutable=True)) as db:
            _check_sqlite(db)
        _publish_sqlite(tmp, dest_db, keep_as)
        return size
    except (OSError, EOFError, gzip.BadGzipFile, sqlite3.DatabaseError) as exc:
        raise StorageError(f"Не удалось развернуть снимок: {exc}", hint="База не изменена.") from exc
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _ident_char(ch: str) -> bool:
    """Символ, который у лексера PostgreSQL продолжает слово: латиница, цифры, ``_``, ``$`` и любые байты
    выше ASCII (scan.l: ``ident_cont``)."""
    return bool(ch) and (not ch.isascii() or ch.isalnum() or ch in "_$")


#: Кодировки клиента, допустимые в выгрузке. Служба работает только с базой в UTF-8 (так создаёт базы и учебное
#: разворачивание); клиентские кодировки SJIS, BIG5, GBK, UHC, GB18030 прятали бы «\» и кавычки во втором байте
#: символа (1.27.2).
_DUMP_ENCODINGS = ("utf8", "unicode")


class _DumpGuard:
    r"""Разбор и проверка выгрузки PostgreSQL перед разворачиванием (1.25.0; с 1.27.2 — без ``psql``).

    Выгрузка не отдаётся ``psql``: тот выполняет и свои команды (``\! команда`` — команда оболочки), а повторить
    его разбор точно нельзя — в 1.25.0–1.27.1 проверку обходили смена кодировки клиента и запись ``a$E'…'``.
    Теперь выгрузка выполняется самой службой через psycopg: :meth:`feed` режет её на операторы, каждый
    уходит на сервер отдельно расширенным протоколом (сервер выполнит ровно один оператор — «склеить» в него
    второй нельзя), данные ``COPY … FROM stdin`` — через ``cursor.copy()``. Метакоманд ``psql`` при этом нет
    как класса.

    Пропускается только то, что пишет ``pg_dump`` для схемы службы: команды SET, создание и изменение таблиц,
    индексов, функций на sql/plpgsql, триггеров, ``COPY … FROM stdin`` с данными, ``setval``. Обратная косая
    черта вне строк и данных COPY — отказ (строки ``\restrict``/``\unrestrict`` новых pg_dump убираются).
    Строки и идентификаторы в кавычках, E-строки, строки в долларах и комментарии разбираются как в лексере
    PostgreSQL. Подложенная выгрузка всё равно может выполнить SQL (функции на plpgsql, триггеры) — от этого
    защищают подпись и шифрование снимка, а не эта проверка.
    """

    _SET_OK = {"statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout", "transaction_timeout",
               "client_encoding", "standard_conforming_strings", "check_function_bodies", "xmloption",
               "client_min_messages", "row_security", "default_tablespace", "default_table_access_method",
               "search_path", "default_with_oids"}
    _STMT_OK = re.compile(
        r"^(?:CREATE\s+(?:SCHEMA|TABLE|UNLOGGED\s+TABLE|SEQUENCE|INDEX|UNIQUE\s+INDEX|FUNCTION|OR\s+REPLACE\s+"
        r"FUNCTION|TRIGGER|OR\s+REPLACE\s+TRIGGER|CONSTRAINT\s+TRIGGER|VIEW|OR\s+REPLACE\s+VIEW|TYPE|DOMAIN)\b"
        r"|ALTER\s+(?:TABLE|SEQUENCE|SCHEMA|FUNCTION|INDEX|VIEW|TYPE|DOMAIN|TRIGGER)\b|COMMENT\s+ON\b)", re.I)
    _COPY = re.compile(r'^COPY\s+(?:"[^"]+"|\w+)(?:\.(?:"[^"]+"|\w+))?\s*(?:\([^()]*\))?\s+FROM\s+stdin$', re.I)
    _SETVAL = re.compile(r"^SELECT\s+pg_catalog\.setval\('[^']*',\s*\d+,\s*(?:true|false)\)$", re.I)
    _SET_CONFIG = re.compile(r"^SELECT\s+pg_catalog\.set_config\('search_path',\s*'[^']*',\s*false\)$", re.I)
    _SET = re.compile(r"^SET\s+(\w+)\s*(?:=|TO)\s*(.+)$", re.I | re.S)
    _LANG = re.compile(r'\bLANGUAGE\s+"?(\w+)"?', re.I)
    _RESTRICT = re.compile(rb"^\\(?:un)?restrict [A-Za-z0-9]{1,128}\r?\n?$")
    #: начало строки в долларах: ``$$`` или ``$тег$`` (тег — как в scan.l: буквы, в том числе не латинские, _)
    _DOLLAR = re.compile(r"\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z_0-9\u0080-\U0010ffff]*)?\$")
    MAX_STMT = 1 << 20

    def __init__(self, record: bool = True):
        self.record = record       # копить ли то, что выполнить (False — только проверка)
        self.copy = False
        self.copy_table = ""
        self.rows: Dict[str, int] = {}   # строк данных COPY по таблицам (для учебной проверки, 1.26.0)
        self.quote = None          # None | "'" | "e'" | '"' | "$тег$"
        self.block = 0             # вложенность /* */
        self.raw: List[str] = []   # текст оператора без комментариев (для проверки SET и setval)
        self.code: List[str] = []  # текст оператора без строк и комментариев
        self.orig: List[str] = []  # текст оператора как в выгрузке (уходит на сервер)
        self.events: List[tuple] = []
        self.size = 0
        self.line_no = 0

    def _fail(self, what: str):
        raise StorageError(f"Снимок отклонён: {what} (строка {self.line_no}). Так pg_dump не пишет — файл мог "
                           f"быть изменён.", hint="База не изменена. Восстанавливайте снимки только из своей "
                                                  "копии; зашифрованные снимки (.enc) подделать без ключа нельзя.")

    def feed(self, line: bytes) -> None:
        """Строка выгрузки. Что выполнить — :meth:`take`: ``("sql", оператор)``, ``("copy", COPY … FROM stdin)``,
        ``("data", строка данных)``, ``("copy_end", None)``."""
        self.line_no += 1
        if self.copy:
            if line.rstrip(b"\r\n") == b"\\.":
                self.copy = False
                self._emit("copy_end", None)
            else:
                self.rows[self.copy_table] = self.rows.get(self.copy_table, 0) + 1
                self._emit("data", line)
            return
        if (self._RESTRICT.match(line) and self.quote is None and not self.block
                and not "".join(self.code).strip()):
            return
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError:
            self._fail("текст не в UTF-8")
        self._lex(text)

    def _emit(self, kind: str, payload) -> None:
        if self.record:
            self.events.append((kind, payload))

    def take(self) -> List[tuple]:
        out, self.events = self.events, []
        return out

    def finish(self) -> None:
        if self.copy or self.quote or self.block or "".join(self.code).strip():
            raise StorageError("Снимок оборван: выгрузка закончилась посреди оператора или данных.",
                               hint="База не изменена.")

    def _end(self) -> None:
        code = re.sub(r"\s+", " ", "".join(self.code)).strip()
        raw = re.sub(r"\s+", " ", "".join(self.raw)).strip()
        orig = "".join(self.orig)
        self.code, self.raw, self.orig, self.size = [], [], [], 0
        if not code:
            return
        head = code.split(" ", 1)[0].upper()
        if head == "SET":
            m = self._SET.match(raw)
            name = (m.group(1).lower() if m else "")
            if not m or name not in self._SET_OK:
                self._fail(f"команда «{raw[:80]}»")
            value = m.group(2).strip().strip("'").strip().lower()
            if name == "standard_conforming_strings" and value != "on":
                self._fail("standard_conforming_strings — только on")
            if name == "client_encoding" and value.replace("-", "").replace("_", "") not in _DUMP_ENCODINGS:
                self._fail(f"кодировка клиента «{value[:40]}» — только UTF8")
            self._emit("sql", orig)
            return
        if head == "SELECT":
            if not (self._SETVAL.match(raw) or self._SET_CONFIG.match(raw)):
                self._fail(f"запрос «{raw[:80]}»")
            self._emit("sql", orig)
            return
        if head == "COPY":
            if not self._COPY.match(code):
                self._fail(f"COPY не из выгрузки («{code[:80]}»)")
            name = re.match(r'^COPY\s+((?:"[^"]+"|\w+)(?:\.(?:"[^"]+"|\w+))?)', code).group(1)
            self.copy_table = name.split(".")[-1].strip('"')
            self.copy = True
            # на сервер — ровно проверенный текст (без строк и комментариев): COPY в простом протоколе
            self._emit("copy", code)
            return
        if not self._STMT_OK.match(code):
            self._fail(f"оператор «{code[:80]}»")
        if re.match(r"^CREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\b", code, re.I):
            lang = self._LANG.search(code)
            if not lang or lang.group(1).lower() not in ("sql", "plpgsql"):
                self._fail("функция не на sql/plpgsql")
        self._emit("sql", orig)

    def _add(self, raw: str, code: Optional[str] = None) -> None:
        """В текст оператора: ``raw`` — как есть, ``code`` — в текст без строк (по умолчанию то же)."""
        self.size += len(raw)
        if self.size > self.MAX_STMT:
            self._fail("слишком длинный оператор")
        self.raw.append(raw)
        self.code.append(raw if code is None else code)

    def _tail(self, k: int) -> str:
        """Последние ``k`` знаков текста оператора без строк и комментариев (строка в нём — ``''``)."""
        out = ""
        for piece in reversed(self.code):
            out = piece + out
            if len(out) >= k:
                break
        return out[-k:]

    def _lex(self, text: str) -> None:
        i, n, seg = 0, len(text), 0
        while i < n:
            c = text[i]
            q = self.quote
            if self.block:                              # /* … */, могут быть вложенными
                if text.startswith("*/", i):
                    self.block -= 1
                    i += 2
                    if not self.block:
                        self._add(" ")                  # комментарий разделяет слова, как пробел
                elif text.startswith("/*", i):
                    self.block += 1
                    i += 2
                else:
                    i += 1
                continue
            if q is not None:
                if q == "e'" and c == "\\":             # E'…': \' и \\ — внутри строки
                    self._add(text[i:i + 2], "")
                    i += 2
                    continue
                close = "'" if q == "e'" else q
                if text.startswith(close, i):
                    self.quote = None
                    self._add(close, close if q == '"' else "")
                    i += len(close)
                    continue
                self._add(c, c if q == '"' else "")
                i += 1
                continue
            if text.startswith("--", i):
                self._add(" ")
                break                                   # комментарий до конца строки
            if text.startswith("/*", i):
                self.block = 1
                i += 2
                continue
            if c == "'":
                # E-строка — только если E начинает слово: «a$E'…'» для PostgreSQL — слово a$E и обычная строка
                tail = self._tail(2)
                e_string = tail[-1:] in ("E", "e") and not _ident_char(tail[-2:-1])
                self.quote = "e'" if e_string else "'"
                self._add(c, "''")
                i += 1
                continue
            if c == '"':
                self.quote = '"'
                self._add(c)
                i += 1
                continue
            if c == "$":
                m = self._DOLLAR.match(text, i)
                if m and not _ident_char(self._tail(1)):
                    self.quote = m.group(0)
                    self._add(m.group(0), " $$ ")
                    i = m.end()
                    continue
            if c == "\\":
                self._fail("обратная косая черта вне строки (команды psql в выгрузке не бывает)")
            if c == ";":
                rest = text[i + 1:]
                self.orig.append(text[seg:i + 1])
                seg = i + 1
                self._end()
                if self.copy and rest.strip():
                    self._fail("после COPY … FROM stdin на той же строке что-то есть")
                i += 1
                continue
            self._add(c)
            i += 1
        self.orig.append(text[seg:])


def _open_dump(snapshot_path: str, raw, cipher):
    """Поток выгрузки (с расшифровкой ``.enc``) → (поток, читатель шифра или None)."""
    if snapshot_path.endswith(".enc"):
        if cipher is None:
            raise StorageError("Снимок зашифрован, а ключ шифрования не загружен.",
                               hint="Укажите файл ключа (--key) — тот, которым шифровался архив.")
        reader = cipher.open_reader(raw)
        return reader, reader
    return raw, None


def check_pg_snapshot(snapshot_path: str, cipher=None, *, on_message=None) -> Dict[str, int]:
    """Прочитать выгрузку PostgreSQL целиком той же проверкой, что перед разворачиванием, но никуда не
    разворачивая (учебная проверка, 1.26.0): расшифровка, распаковка, проверка :class:`_DumpGuard`, последняя
    строка pg_dump. → строк данных по таблицам. Ошибка — :class:`StorageError`."""
    guard = _DumpGuard(record=on_message is not None)
    escapes = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\"}
    columns = None
    tail = b""
    with open(snapshot_path, "rb") as raw:
        stream, reader = _open_dump(snapshot_path, raw, cipher)
        try:
            with gzip.GzipFile(fileobj=stream, mode="rb") as gz:
                for line in gz:
                    tail = (tail + line)[-4096:]
                    guard.feed(line)
                    if on_message is not None:
                        for event, payload in guard.take():
                            if guard.copy_table != "messages":
                                continue
                            if event == "copy":
                                names = [name.strip().strip('"') for name in
                                         payload.split("(", 1)[1].split(")", 1)[0].split(",")]
                                columns = (names.index("account_id"), names.index("stored_path"), names.index("sha256"))
                            elif event == "data":
                                fields = payload.rstrip(b"\r\n").split(b"\t")
                                account, path = fields[columns[0]], fields[columns[1]]
                                if path not in (b"", b"\\N"):
                                    # pg_dump в текстовом COPY экранирует управляющие символы и саму \.
                                    rel = re.sub(r"\\(.)", lambda m: escapes[m[1]], path.decode("utf-8"))
                                    digest = fields[columns[2]]
                                    on_message(int(account), rel, "" if digest == b"\\N" else digest.decode("ascii"))
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise StorageError(f"Снимок не читается: {exc}") from exc
        finally:
            if reader is not None:
                reader.close()
    guard.finish()
    if _PG_DUMP_END not in tail:
        raise StorageError("Снимок оборван (нет последней строки pg_dump).")
    if on_message is not None and columns is None:
        raise StorageError("В выгрузке PostgreSQL нет индекса писем.")
    return dict(guard.rows)


def visit_messages(svc, snap: Dict, on_message) -> None:
    """Пути именно из подписанного снимка. Живой индекс после очистки уже мог измениться."""
    cipher = svc.store.cipher
    if snap["kind"] == "postgresql":
        check_pg_snapshot(snap["path"], cipher, on_message=on_message)
        return
    folder = ensure_dir(svc.cfg.tmp_dir, 0o700)
    with tempfile.TemporaryDirectory(prefix="replica-index-", dir=folder) as private:
        name = os.path.join(private, "index.db")
        restore_snapshot(snap["path"], name, cipher)
        with closing(_read_sqlite(name, immutable=True)) as db:
            for account, rel, digest in db.execute(
                "SELECT account_id, stored_path, sha256 FROM messages WHERE stored_path<>'' ORDER BY id"
            ):
                on_message(account, rel, digest or "")


def trial_pg_restore(url: str, snapshot_path: str, cipher=None) -> Dict:
    """Учебное разворачивание выгрузки (1.27.0): во временную базу на том же сервере PostgreSQL — так же, как
    ``restore-snapshot`` (проверка выгрузки, выполнение службой), — подсчёт ящиков и писем, затем база
    удаляется. → ``{"accounts", "messages", "database"}`` или ``{"skipped": причина}`` (нет права CREATEDB)."""
    import urllib.parse
    import uuid

    import psycopg

    from .. import pgcompat
    conninfo, schema = pgcompat.split_url(url)
    tmp = f"mailarchiver_drill_{uuid.uuid4().hex[:12]}"
    try:
        with psycopg.connect(conninfo, autocommit=True) as conn:
            try:
                conn.execute(f'CREATE DATABASE "{tmp}" TEMPLATE template0 ENCODING \'UTF8\'')
            except psycopg.errors.InsufficientPrivilege:
                raise
            except psycopg.Error:
                conn.execute(f'CREATE DATABASE "{tmp}"')      # кластер не в UTF-8-совместимой локали
    except psycopg.errors.InsufficientPrivilege:
        return {"skipped": "у пользователя базы нет права создавать базы (CREATEDB)"}
    parts = urllib.parse.urlsplit(conninfo)
    query = urllib.parse.urlencode(urllib.parse.parse_qsl(parts.query) + [("schema", schema)])
    trial_url = urllib.parse.urlunsplit(parts._replace(path="/" + tmp, query=query))
    try:
        restore_pg_snapshot(snapshot_path, trial_url, cipher)
        engine = pgcompat.Engine(trial_url, 2)
        try:
            session = pgcompat.Session(engine)
            accounts = int(session.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] or 0)
            messages = int(session.execute("SELECT COUNT(*) FROM messages").fetchone()[0] or 0)
        finally:
            engine.close()
        return {"accounts": accounts, "messages": messages, "database": tmp}
    finally:
        try:
            with psycopg.connect(conninfo, autocommit=True) as conn:
                conn.execute(f'DROP DATABASE IF EXISTS "{tmp}" WITH (FORCE)')
        except psycopg.Error as exc:
            log.warning("Временная база учебного разворачивания %s не удалена: %s — удалите её: DROP DATABASE %s",
                        tmp, exc, tmp)


def _quiet_rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception as exc:  # noqa: BLE001 - соединение уже оборвано: сервер откатит сам
        log.debug("Откат разворачивания снимка: %s", exc)


def _run_dump(cur, lines, guard: "_DumpGuard", state: Dict) -> None:
    """Выполнить выгрузку оператор за оператором на курсоре ``cur`` (транзакция уже открыта).

    Оператор уходит расширенным протоколом (``binary=True`` → PQsendQueryParams): сервер выполнит ровно
    один оператор, даже если наш разбор и разбор сервера в чём-то разошлись. ``COPY`` — проверенным текстом
    без строк и комментариев, данные — :meth:`psycopg.Cursor.copy`."""
    for line in lines:
        state["total"] += len(line)
        state["tail"] = (state["tail"] + line)[-4096:]
        guard.feed(line)
        for kind, payload in guard.take():
            if kind == "sql":
                cur.execute(payload, binary=True)
            elif kind == "copy":
                with cur.copy(payload) as copy:
                    for data in lines:
                        state["total"] += len(data)
                        state["tail"] = (state["tail"] + data)[-4096:]
                        guard.feed(data)
                        events = guard.take()
                        if events and events[0][0] == "copy_end":
                            break
                        for _kind, row in events:
                            copy.write(row)
                    else:
                        raise StorageError("Снимок оборван: выгрузка закончилась посреди данных COPY.",
                                           hint="База не изменена.")


def restore_pg_snapshot(snapshot_path: str, url: str, cipher=None, *, keep_as: Optional[str] = None) -> int:
    """Развернуть выгрузку PostgreSQL (``….sql.gz[.enc]``) в схему службы из адреса ``url``.

    Всё — одной транзакцией, вместе с тем, что делается с прежней схемой службы: она переименовывается в
    ``keep_as`` (если в ней есть таблицы — без ``keep_as`` отказ) или удаляется (пустая). Ошибка, оборванная или
    подозрительная выгрузка (см. :class:`_DumpGuard`) — ничего не меняется, прежняя схема на месте под своим
    именем (1.25.0). Снимок другой схемы разворачивается под именем схемы службы. С 1.27.2 выгрузку выполняет
    сама служба (psycopg), а не ``psql``: команды ``psql``, в том числе команды оболочки, не выполняются никогда.
    Возвращает размер выгрузки (байт)."""
    import psycopg

    from .. import pgcompat
    if not os.path.isfile(snapshot_path):
        raise StorageError(f"Файл снимка не найден: {snapshot_path}")
    conninfo, schema = pgcompat.split_url(url)
    if schema in {"public", "information_schema"} or schema.startswith("pg_"):
        raise StorageError("Укажите отдельную схему MailArchiver для переноса.")
    engine = pgcompat.Engine(url, 2)
    try:
        engine.pool()                       # функции и правило сравнения, которые нужны таблицам службы
        session = pgcompat.Session(engine)
        tables = int(session.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname = ?", (schema,))
                     .fetchone()[0] or 0)
    finally:
        engine.close()
    if tables and not keep_as:
        raise StorageError(f"В схеме «{schema}» уже есть база службы.", hint="База не изменена.")
    if keep_as and not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", keep_as):
        raise StorageError(f"Недопустимое имя схемы: {keep_as}")
    guard = _DumpGuard()
    state: Dict = {"total": 0, "tail": b""}
    with open(snapshot_path, "rb") as raw:
        stream, reader = _open_dump(snapshot_path, raw, cipher)
        try:
            with gzip.GzipFile(fileobj=stream, mode="rb") as gz:
                lines = iter(gz)
                head: List[bytes] = []
                source, seen = "", 0
                for line in lines:                      # схема выгрузки — в первых строках
                    head.append(line)
                    seen += len(line)
                    found = re.match(rb'CREATE SCHEMA "([a-z_][a-z0-9_]{0,62})";', line)
                    if found:
                        source = found.group(1).decode()
                        break
                    if seen > 256 * 1024:
                        break
                if not source:
                    raise StorageError("Это не снимок базы службы: в выгрузке нет схемы.", hint="База не изменена.")
                try:
                    conn = psycopg.connect(conninfo, autocommit=False)
                except psycopg.Error as exc:
                    raise StorageError(f"Нет подключения к базе PostgreSQL: {exc}", hint="База не изменена.") from exc
                try:
                    with conn.cursor() as cur:
                        cur.execute("SET client_encoding = 'UTF8'")
                        if tables:
                            cur.execute(f'ALTER SCHEMA "{schema}" RENAME TO "{keep_as}"')
                        else:
                            # Ноль таблиц не означает, что схема пуста. В ней могут быть
                            # представления, функции и другие объекты чужого приложения.
                            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" RESTRICT')
                        _run_dump(cur, itertools.chain(head, lines), guard, state)
                        guard.finish()
                        if _PG_DUMP_END not in state["tail"]:
                            raise StorageError("Снимок оборван (нет последней строки pg_dump).",
                                               hint="База не изменена.")
                        if source != schema:
                            cur.execute(f'ALTER SCHEMA "{source}" RENAME TO "{schema}"')
                    conn.commit()
                except psycopg.Error as exc:
                    _quiet_rollback(conn)
                    raise StorageError(f"Сервер базы не принял выгрузку (строка {guard.line_no}): "
                                       f"{str(exc).strip()[-500:]}",
                                       hint="База не изменена (всё в одной транзакции). Если схема с именем из "
                                            "снимка уже есть в базе — переименуйте или удалите её.") from exc
                except BaseException:
                    _quiet_rollback(conn)
                    raise
                finally:
                    conn.close()
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise StorageError(f"Снимок не читается: {exc}", hint="База не изменена.") from exc
        finally:
            if reader is not None:
                reader.close()
    return state["total"]
