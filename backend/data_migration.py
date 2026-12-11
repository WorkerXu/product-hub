"""Move a stopped Desktop data directory and publish its new location."""

from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import mkdtemp
from uuid import uuid4

from backend.task_queue import own_task_queue


DATABASE = "desktop.db"
LOCATION_FILE = "data-directory.txt"
SQLITE_FILES = {DATABASE, f"{DATABASE}-wal", f"{DATABASE}-shm", f"{DATABASE}-journal", "task-queue.lock"}


def _plain_path(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"无法迁移符号链接或目录联接：{path}")
    return info


def _configured_source(user_data: Path) -> Path:
    pointer = user_data / LOCATION_FILE
    if not pointer.exists():
        saved = user_data / "data"
    else:
        _plain_path(pointer)
        saved = Path(pointer.read_text(encoding="utf-8").strip())
    if not saved.is_absolute():
        raise ValueError("当前数据目录配置无效。")
    _plain_path(saved)
    return saved.resolve()


def validate_destination(user_data: Path, requested: Path) -> tuple[Path, Path]:
    if not requested.is_absolute():
        raise ValueError("请选择一个本地绝对路径。")
    _plain_path(requested)
    source = _configured_source(user_data)
    target = requested.resolve()
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("目标目录不能与当前数据目录相同，也不能互相包含。")
    if not target.is_dir() or any(target.iterdir()):
        raise ValueError("请选择空目录，迁移不会覆盖已有文件。")
    if not stat.S_ISREG(_plain_path(source / DATABASE).st_mode):
        raise ValueError("当前目录没有可迁移的 GeeFox Desktop 数据库。")
    return source, target


def _digest(path: Path) -> bytes:
    with path.open("rb") as file:
        return file_digest(file, "sha256").digest()


def _copy_tree(source: Path, stage: Path, *, top: bool = False) -> None:
    for item in source.iterdir():
        mode = _plain_path(item).st_mode
        if top and item.name in SQLITE_FILES:
            continue
        output = stage / item.name
        if stat.S_ISDIR(mode):
            output.mkdir()
            _copy_tree(item, output)
        elif stat.S_ISREG(mode):
            shutil.copy2(item, output)
            if _digest(item) != _digest(output):
                raise OSError(f"文件校验失败：{item.name}")
        else:
            raise ValueError(f"目录中包含无法迁移的文件：{item}")


def _rebase_path(value: str, source: Path, target: Path) -> str:
    original = Path(value)
    if not original.is_absolute():
        return value
    # Paths outside the managed directory remain user-configured.
    resolved = original.resolve()
    return str(target / resolved.relative_to(source)) if resolved.is_relative_to(source) else value


def _copy_database(source: Path, stage: Path, target: Path) -> None:
    with closing(sqlite3.connect((source / DATABASE).as_uri() + "?mode=ro", uri=True)) as origin:
        with closing(sqlite3.connect(stage / DATABASE)) as destination, destination:
            origin.backup(destination)
            # Keep profiles and bundled executables under the managed data directory attached.
            rows = destination.execute("SELECT id, user_data_dir, executable_path FROM runtime_profiles").fetchall()
            destination.executemany(
                "UPDATE runtime_profiles SET user_data_dir = ?, executable_path = ? WHERE id = ?",
                [(_rebase_path(profile, source, target), _rebase_path(exe, source, target), key)
                 for key, profile, exe in rows],
            )
            if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise OSError("迁移后的 SQLite 数据库校验未通过。")


def _publish_location(user_data: Path, target: Path) -> None:
    temporary = user_data / f".data-directory-{uuid4().hex}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as file:
            file.write(str(target))
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(user_data / LOCATION_FILE)
    finally:
        temporary.unlink(missing_ok=True)


def migrate(user_data: Path, requested: Path, expected_source: Path | None = None) -> dict[str, str]:
    source, target = validate_destination(user_data, requested)
    if expected_source is not None and expected_source != source:
        raise ValueError("当前数据目录已变化，请重新选择目标目录。")
    source_id = _plain_path(source)
    stage = Path(mkdtemp(prefix=".geefox-migration-", dir=target.parent))
    installed = False
    try:
        with own_task_queue(source):
            _copy_tree(source, stage, top=True)
            _copy_database(source, stage, target)
            if _configured_source(user_data) != source:
                raise ValueError("当前数据目录已变化，请重新选择目标目录。")
            _plain_path(target)
            target.rmdir()  # Fails if someone added any data while copying.
            try:
                stage.rename(target)
                installed = True
            except OSError:
                target.mkdir(exist_ok=True)
                raise
            try:
                _publish_location(user_data, target)
            except OSError as exc:
                raise OSError(f"未能切换数据目录。原目录仍在使用，副本保留在 {target}。{exc}") from exc
    finally:
        if not installed:
            shutil.rmtree(stage, ignore_errors=True)

    result = {"dataDir": str(target)}
    try:
        if not os.path.samestat(source_id, _plain_path(source)):
            raise ValueError("旧目录在迁移期间发生变化。")
        shutil.rmtree(source)
    except (OSError, ValueError) as exc:
        result["warning"] = f"数据已迁移，旧目录未能完全清理：{source}。{exc}"
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["check", "move"])
    parser.add_argument("user_data", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    try:
        if args.operation == "check":
            source, target = validate_destination(args.user_data, args.target)
            result = {"source": str(source), "target": str(target)}
        else:
            result = migrate(args.user_data, args.target, args.source)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        result = {"error": str(exc)}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
