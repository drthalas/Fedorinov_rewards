"""One SQLite/media profile per local Windows runtime."""
from collections.abc import Iterable
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import tempfile
from threading import Lock

from ..config import Settings


class WorkspaceError(RuntimeError):
    pass


class WorkspaceBusy(WorkspaceError):
    pass


BUSY = "Выполняется другая операция с данными. Дождитесь её завершения и повторите."
STALE = "Рабочая папка изменилась. Откройте карточку или форму заново."
RECOVERY = "Рабочая папка недоступна. Выберите доступную папку в разделе «О программе»."
RECENT_LIMIT = 3

# Optional additions (for example biography, guide images and rating) have
# compatibility paths in the repositories and are intentionally absent here.
REWARD_COLUMNS = (
    "id id_gos id_catigory id_sub_catigory id_name id_link number instock "
    "date_purchase price_purchase price_now front_foto back_foto book1_foto book2_foto"
)
REQUIRED_COLUMNS = {
    "person": "id fio birthday id_rank person_foto main_foto rewards_foto book1_foto book2_foto card1_foto card2_foto link1 link2 comment",
    "rewards": REWARD_COLUMNS + " person_id reward_list",
    "mark": REWARD_COLUMNS,
    "guide": "id name",
    **{f"guide_lev_{level}": "id idl name" for level in range(5)},
}


def _local_windows(settings: Settings) -> bool:
    return os.name == "nt" and settings.app_host in {"127.0.0.1", "::1"}


def _writable_directory(path: Path) -> bool:
    if os.name != "nt":
        return os.access(path, os.W_OK | os.X_OK)
    # os.access on Windows only checks basic attributes. Open the existing
    # directory with FILE_ADD_FILE and without creating a test file.
    from ctypes import WinDLL
    from ctypes import wintypes

    kernel = WinDLL("kernel32", use_last_error=True)
    open_directory = kernel.CreateFileW
    open_directory.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    open_directory.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = open_directory(str(path), 2, 7, None, 3, 0x02000000, None)
    if handle == wintypes.HANDLE(-1).value:
        return False
    kernel.CloseHandle(handle)
    return True


def _check_folder(path: Path) -> None:
    with os.scandir(path) as entries:
        next(entries, None)


def _database_error(exc: sqlite3.Error) -> WorkspaceError:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return WorkspaceBusy("База SQLite заблокирована другой операцией. Повторите после её завершения.")
    if code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
        return WorkspaceError("Файл SQLite повреждён или имеет неподдерживаемый формат.")
    if code in {sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR}:
        return WorkspaceError("Нет доступа к файлу SQLite в текущем режиме.")
    return WorkspaceError("Не удалось проверить схему базы SQLite.")


def _connect(path: Path, writable: bool, stack: ExitStack) -> sqlite3.Connection:
    mode = "rw" if writable else "ro"
    uri = f"{path.resolve().as_uri()}?mode={mode}"
    connection = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0)))
    if writable:
        connection.execute("BEGIN IMMEDIATE")
    return connection


def validate_profile(settings: Settings, stack: ExitStack) -> None:
    path = settings.rewards_db_path
    writable = settings.write_mode and not settings.read_only
    try:
        _check_folder(settings.rewards_data_dir)
    except NotADirectoryError as exc:
        raise WorkspaceError("Выберите папку Rewards с базой SQLite и фотографиями.") from exc
    except OSError as exc:
        raise WorkspaceError("Папка данных недоступна. Проверьте путь и права доступа.") from exc

    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise WorkspaceError("В выбранной папке не найдена рабочая база SQLite.")
        with path.open("rb"):
            pass
        for directory in (settings.source_dir, settings.source_mark_dir, settings.guide_images_dir):
            if directory.exists():
                _check_folder(directory)
                if writable and not _writable_directory(directory):
                    raise WorkspaceError("Нет права записи в папку фотографий.")
        if writable and (
            not _writable_directory(path.parent) or not _writable_directory(settings.rewards_data_dir)
        ):
            raise WorkspaceError("Для рабочего режима нужен доступ на запись к папкам базы и данных.")
    except FileNotFoundError as exc:
        raise WorkspaceError("В выбранной папке не найдена рабочая база SQLite.") from exc
    except OSError as exc:
        raise WorkspaceError("Не удалось открыть базу SQLite или папку фотографий.") from exc

    try:
        connection = _connect(path, writable, stack)
        tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        for table, columns in REQUIRED_COLUMNS.items():
            actual = {column[1] for column in connection.execute(f"PRAGMA table_info({table})")}
            if table not in tables or not set(columns.split()).issubset(actual):
                raise WorkspaceError(f"Формат базы не поддерживается (таблица {table}).")
        if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise WorkspaceError("Проверка целостности SQLite обнаружила повреждение.")
        # Closing without a commit releases the probe lock without modifying rows.
    except sqlite3.Error as exc:
        raise _database_error(exc) from exc


def choose_directory(initial: Path) -> Path | None:
    """Open the Windows folder picker on the interactive desktop."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        dialog = tk.Tk()
        try:
            dialog.withdraw()
            dialog.attributes("-topmost", True)
            selected = filedialog.askdirectory(
                parent=dialog,
                title="Выберите рабочую папку Rewards",
                initialdir=str(initial) if initial.is_dir() else None,
                mustexist=True,
            )
        finally:
            dialog.destroy()
    except Exception as exc:
        raise WorkspaceError("Не удалось открыть системный диалог выбора папки.") from exc
    return Path(selected) if selected else None


class Workspace:
    def __init__(self, base: Settings):
        self.base = base
        self.settings = base
        self.state_file = base.app_install_dir / "updates" / "workspace.json"
        identity = "\0".join(str(path.resolve()) for path in (
            base.app_install_dir, base.rewards_data_dir, base.rewards_db_path,
        ))
        self.generation = hashlib.sha256(identity.encode()).hexdigest()[:32]
        self.error = ""
        self.lock = Lock()
        self.requests = 0
        self.switching = False
        self.picker_lock = Lock()
        self.selection: tuple[str, Path] | None = None
        self.recent: tuple[Path, ...] = ()
        self._restore()

    def _profile(self, folder: Path, revision: str) -> Settings:
        original = folder == self.base.rewards_data_dir
        if not original:
            try:
                original = folder.resolve() == self.base.rewards_data_dir.resolve()
            except OSError:
                original = False
        database = self.base.rewards_db_path if original else folder / "database" / "MyDatabase.sqlite"
        return self.base.model_copy(update={
            "rewards_data_dir": self.base.rewards_data_dir if original else folder,
            "rewards_db_path": database,
            "workspace_revision": revision,
        })

    def _restore(self) -> None:
        try:
            contents = self.state_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            # The original installation already knows this pair through .env.
            # Only put it in history when it is a usable Rewards profile.
            try:
                with ExitStack() as checks:
                    validate_profile(self.base.model_copy(update={"write_mode": False}), checks)
                self.recent = (self.base.rewards_data_dir.resolve(),)
            except (WorkspaceError, OSError):
                pass
            return
        except OSError:
            self.error = "Не удалось прочитать сохранённый выбор рабочей папки."
            return

        try:
            value = json.loads(contents)
            folder = Path(value["folder"])
            revision = value["revision"]
            if not folder.is_absolute() or len(revision) != 32 or any(c not in "0123456789abcdef" for c in revision):
                raise ValueError("Invalid workspace state")
            self.generation = revision
            self.settings = self._profile(folder, revision)
            saved = value.get("recent", [])
            previous = (Path(item) for item in saved if isinstance(item, str)) if isinstance(saved, list) else ()
            self.recent = self._remember(folder, previous)
            with ExitStack() as checks:
                validate_profile(self.settings, checks)
        except (TypeError, ValueError, KeyError, OSError):
            self.error = "Не удалось восстановить сохранённую рабочую папку."
        except WorkspaceError as exc:
            self.error = str(exc)

    def choose(self) -> dict[str, str | bool]:
        if not self.picker_lock.acquire(blocking=False):
            raise WorkspaceBusy("Диалог выбора папки уже открыт.")
        try:
            self.selection = None
            folder = choose_directory(self.settings.rewards_data_dir)
            if folder is None:
                return {"cancelled": True}
            key = secrets.token_hex(16)
            self.selection = (key, folder)
            return {"selection": key, "folder": str(folder)}
        finally:
            self.picker_lock.release()

    @staticmethod
    def _remember(folder: Path, previous: Iterable[Path]) -> tuple[Path, ...]:
        # Successful selections are resolved before saving. Windows Path
        # equality also ignores case and slash spelling, without probing history.
        recent = [folder]
        for item in previous:
            if len(recent) == RECENT_LIMIT:
                break
            if item.is_absolute() and item not in recent:
                recent.append(item)
        return tuple(recent)

    def _save(self, folder: Path, revision: str, recent: tuple[Path, ...]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fd, filename = tempfile.mkstemp(dir=self.state_file.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                payload = {"folder": str(folder), "revision": revision, "recent": [str(item) for item in recent]}
                json.dump(payload, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(filename, self.state_file)
        finally:
            Path(filename).unlink(missing_ok=True)

    def apply(self, selection: str) -> str:
        if not self.selection or selection != self.selection[0]:
            raise WorkspaceError("Сначала выберите папку в системном диалоге.")
        return self._apply_folder(self.selection[1])

    def apply_recent(self, position: int) -> str:
        if not 0 <= position < len(self.recent):
            raise WorkspaceError("Обновите список последних баз и повторите выбор.")
        if position == 0 and not self.error:
            return self.generation
        return self._apply_folder(self.recent[position])

    def _apply_folder(self, folder: Path) -> str:
        from .data_operation_lock import exclusive
        from .updater import update_is_running
        from .write_guard import WriteBlockedError

        if update_is_running(self.settings):
            raise WorkspaceBusy("Идёт обновление программы. Дождитесь его завершения и повторите.")
        if _background_work_active(self.settings):
            raise WorkspaceBusy("Идёт фоновая обработка данных. Завершите её и повторите.")

        try:
            folder = folder.resolve()
            revision = secrets.token_hex(16)
            candidate = self._profile(folder, revision)
            current_db = self.settings.rewards_db_path.resolve()
            target_db = candidate.rewards_db_path.resolve()
            unchanged = not self.error and (
                candidate.rewards_data_dir.resolve() == self.settings.rewards_data_dir.resolve()
                and target_db == current_db
            )
            # Import/correction in another process uses the same database lease.
            databases = {current_db: self.settings, target_db: candidate}
            with ExitStack() as checks:
                for path, settings in sorted(databases.items()):
                    if path.is_file():
                        checks.enter_context(exclusive(settings))
                if (current_db != target_db and current_db.is_file() and not self.error
                        and self.settings.write_mode and not self.settings.read_only):
                    try:
                        _connect(current_db, True, checks)
                    except sqlite3.Error as exc:
                        error = _database_error(exc)
                        if isinstance(error, WorkspaceBusy):
                            raise error from exc
                validate_profile(candidate, checks)
                if unchanged:
                    self.selection = None
                    return self.generation
                active_folder = candidate.rewards_data_dir.resolve()
                recent = self._remember(active_folder, self.recent)
                self._save(active_folder, revision, recent)
        except WriteBlockedError as exc:
            raise WorkspaceBusy(str(exc)) from exc
        except OSError as exc:
            raise WorkspaceError("Не удалось открыть или сохранить выбранную рабочую папку.") from exc

        self.settings = candidate
        self.recent = recent
        self.generation = revision
        self.error = ""
        self.selection = None
        return revision


def _background_work_active(settings: Settings) -> bool:
    from .enrichment_export_jobs import jobs as exports
    from .enrichment_import_jobs import jobs as imports, preparations
    from .fio_corrections import jobs as corrections
    from .summary_booklets import summary_booklet_jobs
    from .summary_pdf_jobs import summary_pdf_jobs

    for coordinator in (imports, preparations, exports, corrections):
        with coordinator.lock:
            if any(not future.done() for future in coordinator.futures.values()):
                return True
    return bool(summary_booklet_jobs.active(settings) or summary_pdf_jobs.active(settings))


current: Workspace | None = None


def initialize(base: Settings) -> None:
    global current
    if _local_windows(base):
        current = Workspace(base)


def startup_settings(base: Settings) -> Settings:
    """Resolve the same saved profile in the updater's separate process."""
    return Workspace(base).settings if _local_windows(base) else base
