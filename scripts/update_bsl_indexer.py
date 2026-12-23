# /// script
# requires-python = ">=3.11"
# dependencies = ["pydantic>=2.10,<3"]
# ///
"""Щоденне оновлення локального Code Index MCP у Windows."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
import zipfile
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

API = "https://api.github.com/repos/Regsorm/code-index-mcp/releases/latest"
ASSET = "bsl-indexer-windows-x64.zip"


class Result(BaseModel):
    status: Literal["unchanged", "available", "updated", "error"]
    previous: str | None = None
    latest: str | None = None
    indexed: int = 0
    total: int = 0
    message: str = ""


def version_tuple(text: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not match:
        raise ValueError(f"Непідтримувана версія: {text!r}")
    return tuple(map(int, match.groups()))


def request(url: str):
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "agent-toolbox-updater"}),
        timeout=120,
    )


def release() -> tuple[str, str, str]:
    with request(API) as response:
        data = json.load(response)
    tag = data["tag_name"]
    version_tuple(tag)
    if data["draft"] or data["prerelease"]:
        raise RuntimeError("Реліз не є стабільним")
    asset = next(a for a in data["assets"] if a["name"] == ASSET)
    url = asset["browser_download_url"]
    expected_url = (
        f"https://github.com/Regsorm/code-index-mcp/releases/download/{tag}/{ASSET}"
    )
    digest = asset.get("digest", "")
    if url != expected_url or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise RuntimeError("Немає підтвердженого SHA-256 або URL пакета")
    return tag.lstrip("v"), url, digest.removeprefix("sha256:")


def download(url: str, digest: str, dest: Path) -> Path:
    archive = dest / ASSET
    with request(url) as response, archive.open("wb") as file:
        shutil.copyfileobj(response, file)
    with archive.open("rb") as file:
        actual = hashlib.file_digest(file, "sha256").hexdigest()
    if actual != digest:
        raise RuntimeError("SHA-256 не збігається")
    target = dest / "bsl-indexer.exe"
    with zipfile.ZipFile(archive) as package:
        members = [x for x in package.infolist() if x.filename == target.name]
        if len(members) != 1 or members[0].file_size > 200 * 1024**2:
            raise RuntimeError("Неочікуваний вміст архіву")
        with package.open(members[0]) as source, target.open("wb") as file:
            shutil.copyfileobj(source, file)
    return target


def run(exe: Path, args: list[str], env: dict[str, str], timeout: int = 60) -> str:
    result = subprocess.run(
        [str(exe), *args], env=env, capture_output=True, timeout=timeout, check=False
    )
    if result.returncode:
        raise RuntimeError(f"{args[0]}: код виходу {result.returncode}")
    return result.stdout.decode("utf-8", errors="replace")


def read_version(exe: Path, env: dict[str, str]) -> str:
    text = run(exe, ["--version"], env)
    match = re.search(r"\b(\d+\.\d+\.\d+)\b", text)
    if not match:
        raise RuntimeError("Не вдалося визначити версію")
    return match.group(1)


def paths(config: Path) -> list[tuple[str, Path]]:
    with config.open("rb") as file:
        data = tomllib.load(file)
    result = []
    seen = set()
    for item in data.get("paths", []):
        path = Path(item["path"])
        if not path.is_absolute():
            raise ValueError("Шлях у daemon.toml має бути абсолютним")
        path = path.resolve(strict=True)
        if path in seen:
            continue
        if not (path / ".code-index" / "index.db").is_file():
            raise ValueError("Відсутній наявний локальний індекс")
        seen.add(path)
        result.append((str(item.get("alias", path.name)), path))
    if not result:
        raise ValueError("У daemon.toml немає локальних шляхів")
    return result


@contextmanager
def lock(home: Path):
    import msvcrt

    with (home / "updater.lock").open("a+b") as file:
        file.seek(0)
        if not file.read(1):
            file.write(b"0")
            file.flush()
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("Інше оновлення вже виконується") from exc
        try:
            yield
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def db_path(path: Path) -> Path:
    return path / ".code-index" / "index.db"


def backup_db(source: Path, target: Path) -> None:
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db,
        closing(sqlite3.connect(target)) as copy,
    ):
        db.backup(copy)


def stop_local(exe: Path, env: dict[str, str], *, grace_seconds: int = 30) -> None:
    # Не зупиняємо Codex, віддалені процеси або інші інсталяції.
    try:
        run(exe, ["daemon", "stop"], env)
    except (RuntimeError, subprocess.TimeoutExpired):
        # Відсутність демона допустима, але перевіряємо процес.
        pass
    time.sleep(3)
    ps = r"""
$ErrorActionPreference='Stop'
$target=$env:TOOLBOX_INDEXER_EXE
$runtime=Join-Path $env:CODE_INDEX_HOME 'daemon.json'
function LocalProcesses {
    @(Get-CimInstance Win32_Process | Where-Object {$_.ExecutablePath -eq $target})
}
$deadline=(Get-Date).AddSeconds([int]$env:TOOLBOX_STOP_GRACE)
do {
    $left=@(LocalProcesses)
    if (-not $left) {exit 0}
    $left |
        Where-Object {$_.CommandLine -match '\sserve(\s|$)'} |
        ForEach-Object {Stop-Process -Id $_.ProcessId -ErrorAction Stop}
    Start-Sleep -Seconds 1
} while ((Get-Date) -lt $deadline)
$left=@(LocalProcesses)
if (-not $left) {exit 0}
# Аварійне завершення тільки одного осиротілого демона виділеного exe.
# Будь-який інший процес (зокрема index) або runtime-файл блокує дію.
if ($env:TOOLBOX_STOP_ORPHAN -eq '1' -and
    -not (Test-Path -LiteralPath $runtime) -and
    $left.Count -eq 1 -and $left[0].CommandLine -match '\sdaemon\s+run\s*$') {
    $candidate=$left[0]
    $fresh=Get-CimInstance Win32_Process -Filter "ProcessId=$($candidate.ProcessId)"
    if ($fresh -and $fresh.ExecutablePath -eq $target -and
        $fresh.CreationDate -eq $candidate.CreationDate -and
        $fresh.CommandLine -eq $candidate.CommandLine -and
        -not (Test-Path -LiteralPath $runtime) -and
        @(LocalProcesses).Count -eq 1) {
        Stop-Process -Id $fresh.ProcessId -ErrorAction Stop
        Start-Sleep -Seconds 1
        if (-not @(LocalProcesses)) {exit 0}
    }
}
exit 1
"""
    local_env = {
        **env,
        "TOOLBOX_INDEXER_EXE": str(exe),
        "TOOLBOX_STOP_GRACE": str(grace_seconds),
    }
    checked = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        env=local_env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if checked.returncode:
        raise RuntimeError("Не вдалося зупинити локальний MCP-процес")


def daemon_status(exe: Path, env: dict[str, str]) -> dict:
    return json.loads(run(exe, ["daemon", "status", "--json"], env, 10))


def canonical_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(value.removeprefix("\\\\?\\")))


def daemon_ready(status: dict, version: str, roots: list[tuple[str, Path]]) -> bool:
    if status.get("status") != "running" or status.get("version") != version:
        return False
    entries = status.get("paths", [])
    expected = {canonical_path(str(path)) for _, path in roots}
    actual = {
        canonical_path(entry["path"])
        for entry in entries
        if entry.get("status") == "ready"
    }
    return len(entries) == len(expected) and actual == expected


def start_daemon(
    exe: Path,
    env: dict[str, str],
    log: Path,
    roots: list[tuple[str, Path]],
    timeout: int,
) -> None:
    version = read_version(exe, env)
    try:
        status = daemon_status(exe, env)
    except (RuntimeError, subprocess.TimeoutExpired, ValueError):
        status = {}
    process = None
    if status.get("status") != "running":
        with log.open("ab") as file:
            process = subprocess.Popen(
                [str(exe), "daemon", "run"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=file,
                stderr=file,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            )
    deadline = time.monotonic() + timeout
    last = "статус недоступний"
    while True:
        running = False
        try:
            status = daemon_status(exe, env)
            running = status.get("status") == "running"
            if daemon_ready(status, version, roots):
                return
            last = ", ".join(
                f"{entry.get('path')}: {entry.get('status')}"
                for entry in status.get("paths", [])
            ) or str(status.get("status"))
        except (RuntimeError, subprocess.TimeoutExpired, ValueError, KeyError) as exc:
            last = str(exc)
        if process is not None and process.poll() is not None and not running:
            raise RuntimeError(
                f"Демон завершився: код {process.returncode}; журнал {log}"
            )
        if time.monotonic() >= deadline:
            break
        time.sleep(5)
    raise RuntimeError(
        f"Демон не підтвердив готовність усіх шляхів за {timeout} с: {last}; журнал {log}"
    )


def rebuild(
    exe: Path, path: Path, env: dict[str, str], log: Path, timeout: int
) -> None:
    with log.open("wb") as file:
        proc = subprocess.run(
            [str(exe), "index", str(path), "--force"],
            env=env,
            stdout=file,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    if proc.returncode:
        raise RuntimeError(f"Переіндексація: код виходу {proc.returncode}")
    stats = json.loads(run(exe, ["stats", "--path", str(path), "--json"], env))
    if stats.get("total_files", 0) <= 0:
        raise RuntimeError("Індекс порожній після переіндексації")


def restore_db(backup: Path, destination: Path) -> None:
    # SQLite-процеси вже зупинені. Видаляємо тільки похідні WAL/SHM.
    for suffix in ("-wal", "-shm"):
        destination.with_name(destination.name + suffix).unlink(missing_ok=True)
    replacement = destination.with_name("index.db.toolbox-restore")
    shutil.copy2(backup, replacement)
    os.replace(replacement, destination)


def update(args: argparse.Namespace) -> Result:
    if os.name != "nt":
        raise RuntimeError("Цей інструмент призначений для Windows")
    exe = args.exe.resolve(strict=True)
    home = args.home.resolve(strict=True)
    env = {
        **os.environ,
        "CODE_INDEX_HOME": str(home),
        "TOOLBOX_STOP_ORPHAN": "1" if getattr(args, "stop_orphan", False) else "0",
    }
    marker = home / "toolbox-updates" / "pending.json"
    if marker.exists():
        raise RuntimeError(
            "Попереднє оновлення перерване; перевірте pending.json та резервні копії"
        )
    old = read_version(exe, env)
    latest, url, digest = release()
    if version_tuple(latest) <= version_tuple(old):
        return Result(status="unchanged", previous=old, latest=latest)
    if args.check_only:
        return Result(status="available", previous=old, latest=latest)
    with lock(home):
        # Повторна перевірка під блокуванням.
        if marker.exists():
            raise RuntimeError("Є незавершене оновлення")
        if read_version(exe, env) != old:
            raise RuntimeError("Версія змінилася після перевірки")
        roots = paths(home / "daemon.toml")
        size = sum(db_path(p).stat().st_size for _, p in roots)
        if shutil.disk_usage(home).free < size * 2 + 1024**3:
            raise RuntimeError("Недостатньо місця для резервних копій і нових індексів")
        base = home / "toolbox-updates"
        base.mkdir(exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f"v{latest}-", dir=base))
        new = download(url, digest, work)
        if read_version(new, env) != latest:
            raise RuntimeError("Версія завантаженого файла не збігається")
        old_exe = work / "previous.exe"
        shutil.copy2(exe, old_exe)
        saved: list[tuple[Path, Path]] = []
        changed = False
        stopped = False
        count = 0
        try:
            # Якщо стоп частково пройшов, блок finally все одно спробує запуск.
            stopped = True
            stop_local(exe, env)
            for i, (_, path) in enumerate(roots):
                dst = work / f"index-{i}.db"
                backup_db(db_path(path), dst)
                saved.append((dst, db_path(path)))
            marker.write_text(
                json.dumps({"previous": old, "latest": latest, "backup": work.name}),
                encoding="utf-8",
            )
            replacement = exe.with_name(exe.name + ".toolbox-new")
            shutil.copy2(new, replacement)
            os.replace(replacement, exe)
            changed = True
            for i, (_, path) in enumerate(roots):
                # MCP-клієнт може повторно запустити демон між індексами.
                # Перед кожною наступною індексацією перевіряємо ексклюзивність.
                stop_local(exe, env)
                rebuild(exe, path, env, work / f"index-{i}.log", args.timeout)
                count += 1
            stop_local(exe, env)
            start_daemon(exe, env, work / "daemon.log", roots, args.daemon_timeout)
            stopped = False
            (work / "complete").write_text(latest, encoding="utf-8")
            marker.unlink()
        except Exception as exc:
            if changed:
                try:
                    # Не відновлюємо SQLite, доки процеси не зупинилися.
                    stop_local(exe, env)
                    shutil.copy2(old_exe, exe)
                    for src, dst in saved:
                        restore_db(src, dst)
                    stopped = True
                    marker.unlink(missing_ok=True)
                except Exception as rollback_exc:
                    stopped = False
                    raise RuntimeError(
                        f"Оновлення і відкат не завершено: {work.name}"
                    ) from rollback_exc
            if not changed:
                marker.unlink(missing_ok=True)
            raise RuntimeError(f"Оновлення перервано: {work.name}: {exc}") from exc
        finally:
            if stopped:
                start_daemon(exe, env, work / "restart.log", roots, args.daemon_timeout)
        # Зберігаємо останню успішну резервну копію; невдалі спроби не чіпаємо.
        for previous in base.iterdir():
            if (
                previous != work
                and previous.is_dir()
                and not previous.is_symlink()
                and previous.resolve().parent == base.resolve()
                and (previous / "complete").is_file()
                and re.fullmatch(r"v\d+\.\d+\.\d+-[a-z0-9_]+", previous.name)
            ):
                shutil.rmtree(previous)
        return Result(
            status="updated",
            previous=old,
            latest=latest,
            indexed=count,
            total=len(roots),
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Приклад: uv run scripts/update_bsl_indexer.py --exe C:\\tools\\bsl-indexer.exe --home C:\\tools\\code-index; --check-only лише перевіряє реліз.",
    )
    parser.add_argument(
        "--exe", type=Path, required=True, help="Наявний bsl-indexer.exe"
    )
    parser.add_argument(
        "--home", type=Path, required=True, help="CODE_INDEX_HOME з daemon.toml"
    )
    parser.add_argument(
        "--check-only", action="store_true", help="Не змінювати файли чи процеси"
    )
    parser.add_argument(
        "--timeout", type=int, default=3600, help="Ліміт секунд для одного індексу"
    )
    parser.add_argument(
        "--daemon-timeout",
        type=int,
        default=1800,
        help="Час очікування готовності всіх шляхів (с), типово 1800",
    )
    parser.add_argument(
        "--stop-orphan",
        action="store_true",
        help="Лише для виділеного exe: завершити один осиротілий демон без daemon.json",
    )
    parser.add_argument(
        "--log-file", type=Path, help="Додати результат до локального журналу JSONL"
    )
    args = parser.parse_args()
    if args.timeout <= 0 or args.daemon_timeout <= 0:
        parser.error("--timeout / --daemon-timeout має бути більше нуля")
    try:
        result = update(args)
    except Exception as exc:  # noqa: BLE001 - межа CLI
        result = Result(status="error", message=str(exc))
    if args.log_file:
        with args.log_file.open("a", encoding="utf-8") as file:
            file.write(
                json.dumps(
                    {
                        "time": datetime.now(UTC).isoformat(),
                        **result.model_dump(),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    print(
        result.model_dump_json(),
        file=sys.stderr if result.status == "error" else sys.stdout,
    )
    return 2 if result.status == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
