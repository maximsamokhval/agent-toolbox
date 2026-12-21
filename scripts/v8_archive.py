# /// script
# requires-python = ">=3.11,<3.15"
# dependencies = ["v8unpack==1.2.15", "pydantic>=2.10,<3"]
# ///
"""Локальна розпаковка та збірка контейнерів 1С через saby v8unpack."""

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, NonNegativeInt

EXTENSIONS = {".cf", ".cfe", ".epf", ".erf"}
MANIFEST = ".v8-archive.json"


class Result(BaseModel):
    status: Literal["ok"] = "ok"
    operation: Literal["extract", "build"]
    output: str
    engine_version: str
    bsl: NonNegativeInt
    json_files: NonNegativeInt
    other: NonNegativeInt
    changed_metadata: list[str] = []
    metadata_differences: NonNegativeInt = 0

    def render(self) -> str:
        action = "Розпаковано" if self.operation == "extract" else "Зібрано"
        return (
            f"OK: {action} {json.dumps(self.output, ensure_ascii=False)} | "
            f"BSL: {self.bsl} | JSON: {self.json_files} | інші: {self.other}"
            + (
                f" | змінено JSON: {self.metadata_differences}"
                if self.metadata_differences
                else ""
            )
        )


class Failure(BaseModel):
    status: Literal["error"] = "error"
    code: str
    message: str


class ArchiveError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def compact(message: str, limit: int = 240) -> str:
    value = " ".join(message.split())
    value = "".join(c if c.isprintable() else "?" for c in value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("очікується число більше нуля")
    return number


def validate_paths(operation: str, source: Path, target: Path) -> tuple[Path, Path]:
    source = source.expanduser().resolve(strict=True)
    target = target.expanduser()
    if target.exists() or target.is_symlink():
        raise ArchiveError("EXISTS", "результат уже існує; обери новий шлях")
    target = target.resolve()
    if operation == "extract":
        if not source.is_file() or source.suffix.lower() not in EXTENSIONS:
            raise ArchiveError("INVALID_INPUT", "очікується файл CF, CFE, EPF або ERF")
    else:
        if not source.is_dir() or target.suffix.lower() not in EXTENSIONS:
            raise ArchiveError(
                "INVALID_INPUT", "очікується каталог і новий файл CF, CFE, EPF або ERF"
            )
        if target.is_relative_to(source):
            raise ArchiveError(
                "INVALID_OUTPUT",
                "бінарний результат має бути поза каталогом вихідних файлів",
            )
    if not target.parent.is_dir():
        raise ArchiveError(
            "INVALID_OUTPUT", "батьківський каталог результату має існувати"
        )
    return source, target


def counts(root: Path) -> tuple[int, int, int]:
    bsl = json_count = other = 0
    for path in root.rglob("*"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ArchiveError(
                "LINK", "символічні посилання та точки з'єднання не підтримуються"
            )
        if not path.is_file() or path == root / MANIFEST:
            continue
        if path.suffix.lower() in {".bsl", ".1c"}:
            bsl += 1
        elif path.suffix.lower() == ".json":
            json_count += 1
        else:
            other += 1
    if not bsl + json_count + other:
        raise ArchiveError("EMPTY", "каталог не містить вихідних файлів")
    return bsl, json_count, other


def inventory(root: Path) -> dict[str, str]:
    result = {}
    for path in root.rglob("*"):
        if path.is_file():
            with path.open("rb") as file:
                result[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    file, "sha256"
                ).hexdigest()
    return result


def worker(
    operation: str, source: Path, target: Path, temp: Path, processes: int
) -> int:
    try:
        import v8unpack

        if operation == "extract":
            v8unpack.extract(
                str(source), str(target), temp_dir=str(temp), processes=processes
            )
        else:
            v8unpack.build(
                str(source), str(target), temp_dir=str(temp), processes=processes
            )
    except Exception as exc:  # noqa: BLE001 - межа процесу рушія
        print(
            f"WORKER_ERROR: {type(exc).__name__}: {compact(str(exc))}", file=sys.stderr
        )
        return 2
    return 0


def run_worker(
    operation: str, source: Path, target: Path, root: Path, args: argparse.Namespace
) -> None:
    log = root / "engine.log"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_worker",
        operation,
        str(source),
        str(target),
        str(root / "engine"),
        str(args.processes),
    ]
    with log.open("wb") as output:
        process = subprocess.Popen(
            cmd,
            cwd=root,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
        try:
            code = process.wait(timeout=args.timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if process.poll() is None:
                    process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            raise
        finally:
            if args.debug:
                output.flush()
                with log.open("rb") as file:
                    file.seek(max(0, log.stat().st_size - 8192))
                    for line in (
                        file.read().decode("utf-8", errors="replace").splitlines()[-8:]
                    ):
                        print(f"v8unpack: {compact(line, 200)}", file=sys.stderr)
    if code:
        raise ArchiveError(
            "ENGINE_FAILED", f"v8unpack завершився з кодом {code}; --debug"
        )


def run(args: argparse.Namespace) -> Result:
    source, target = validate_paths(args.operation, args.source, args.output)
    engine_version = version("v8unpack")
    changed = []
    with tempfile.TemporaryDirectory(
        prefix=".v8-archive-", dir=target.parent
    ) as directory:
        root = Path(directory)
        bundle = root / "bundle"
        tree = bundle / "src"
        bundle.mkdir()
        archive = root / target.name
        if args.operation == "extract":
            run_worker("extract", source, tree, root, args)
            if not tree.is_dir():
                raise ArchiveError("EMPTY", "рушій не створив каталог")
            if {p.name for p in root.iterdir()} - {"bundle", "engine", "engine.log"}:
                raise ArchiveError(
                    "EXTERNAL_INCLUDE",
                    "рушій створив файли поза деревом; шлях include виходить за межі пакета",
                )
            bsl, json_count, other = counts(bundle)
            if (bundle / MANIFEST).exists():
                raise ArchiveError(
                    "MANIFEST_EXISTS", "зарезервована назва маніфесту вже існує"
                )
            (bundle / MANIFEST).write_text(
                json.dumps(
                    {"engine_version": engine_version, "suffix": source.suffix.lower()}
                ),
                encoding="utf-8",
            )
            if target.exists() or target.is_symlink():
                raise ArchiveError("EXISTS", "результат уже існує")
            bundle.rename(target)
        else:
            bsl, json_count, other = counts(source)
            manifest = source / MANIFEST
            if manifest.is_file():
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
                if (
                    not isinstance(metadata, dict)
                    or metadata.get("engine_version") != engine_version
                ):
                    raise ArchiveError(
                        "VERSION_MISMATCH",
                        "потрібна та сама версія v8unpack, що й при розпакуванні",
                    )
                if metadata.get("suffix") != target.suffix.lower():
                    raise ArchiveError(
                        "TYPE_MISMATCH",
                        "тип результату відрізняється від типу початкового архіву",
                    )
            if manifest.is_file():
                if not (source / "src").is_dir():
                    raise ArchiveError(
                        "INVALID_INPUT", "відсутній каталог src у пакеті"
                    )
                shutil.copytree(source, bundle, dirs_exist_ok=True)
                (bundle / MANIFEST).unlink()
            else:
                shutil.copytree(source, tree)
            run_worker("build", tree, archive, root, args)
            if not archive.is_file() or archive.stat().st_size == 0:
                raise ArchiveError("EMPTY", "рушій не створив бінарний файл")
            # Reopen the produced container before exposing it. An engine exit
            # code alone is not proof of a readable archive.
            verified = root / "verified"
            verified.mkdir()
            try:
                run_worker("extract", archive, verified / "src", root, args)
                counts(verified)
            except ArchiveError as exc:
                raise ArchiveError(
                    "VERIFY_FAILED",
                    "зібраний файл не пройшов повторну розпаковку; --debug",
                ) from exc
            expected = inventory(bundle)
            actual = inventory(verified)
            if expected.keys() != actual.keys():
                raise ArchiveError(
                    "VERIFY_FAILED",
                    "склад файлів після повторної розпаковки відрізняється",
                )
            # The engine regenerates internal configuration version identifiers
            # and hashes. Compare every other file, including BSL and resources.
            regenerated = {"src/Configuration.json", "src/ConfigurationExtension.json"}
            changed = sorted(
                name for name in expected if expected[name] != actual[name]
            )
            unexpected = [name for name in changed if name not in regenerated]
            if unexpected and (
                not args.allow_metadata_drift
                or any(not name.endswith(".json") for name in unexpected)
            ):
                raise ArchiveError(
                    "VERIFY_FAILED",
                    f"вміст відрізняється: {unexpected[0]}; JSON: --allow-metadata-drift лише після перевірки",
                )
            # Hardlink/Windows rename fail if destination is already occupied.
            if os.name == "nt":
                archive.rename(target)
            else:
                os.link(archive, target)
    return Result(
        operation=args.operation,
        output=str(target),
        engine_version=engine_version,
        bsl=bsl,
        json_files=json_count,
        other=other,
        changed_metadata=changed[:10],
        metadata_differences=len(changed),
    )


def main() -> int:
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if len(sys.argv) == 7 and sys.argv[1] == "--_worker":
        return worker(
            sys.argv[2],
            Path(sys.argv[3]),
            Path(sys.argv[4]),
            Path(sys.argv[5]),
            int(sys.argv[6]),
        )
    parser = argparse.ArgumentParser(
        prog="v8_archive.py",
        description="Локальна розпаковка та збірка CF/CFE/EPF/ERF без платформи 1С.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Приклади використання для AI-агентів:
  uv run v8_archive.py extract report.epf src
  uv run v8_archive.py build src output.epf
  uv run v8_archive.py extract app.cf src --json --timeout 600
  uv run v8_archive.py build src extension.cfe --processes 2 --debug

Код 0: результат створено; код 2: помилка виконання або параметрів.
Наявні результати не перезаписуються. Працюй із довіреними файлами,
не запускай паралельні операції з однаковим шляхом. Формат JSON + BSL
відрізняється від XML конфігуратора. Успіх збірки не гарантує запуск у 1С.
Пакет містить src/ і відносні include поруч із ним.
Збірка повторно розпаковує файл і порівнює склад і вміст, крім
Configuration.json та ConfigurationExtension.json (службові версії та хеші).
Ці заголовки та роботу у 1С перевіряй окремо. Інші зміни JSON
блокуються, доки явно не вказано --allow-metadata-drift.
Багатопродуктові індекси не підтримуються.
Перший запуск uv встановлює залежності, далі можна використовувати --offline.
""",
    )
    parser.add_argument(
        "operation", choices=["extract", "build"], help="розпакувати або зібрати"
    )
    parser.add_argument("source", type=Path, help="вхідний файл або каталог")
    parser.add_argument(
        "output",
        type=Path,
        help="новий каталог або файл (батьківський каталог має існувати)",
    )
    parser.add_argument("--json", action="store_true", help="машиночитаний результат")
    parser.add_argument(
        "--timeout",
        type=positive,
        default=300,
        help="ліміт часу рушія у секундах (300)",
    )
    parser.add_argument(
        "--processes", type=positive, default=2, help="кількість процесів рушія (2)"
    )
    parser.add_argument(
        "--debug", action="store_true", help="до 8 останніх рядків журналу в stderr"
    )
    parser.add_argument(
        "--allow-metadata-drift",
        action="store_true",
        help="дозволити відмінності JSON після збірки; лише після перевірки",
    )
    args = parser.parse_args()
    if args.operation == "extract" and args.allow_metadata_drift:
        parser.error("--allow-metadata-drift доступний лише для build")
    try:
        result = run(args)
    except ArchiveError as exc:
        failure = Failure(code=exc.code, message=compact(str(exc)))
    except subprocess.TimeoutExpired:
        failure = Failure(
            code="TIMEOUT", message=f"рушій працює довше {args.timeout} с"
        )
    except FileExistsError:
        failure = Failure(code="EXISTS", message="результат уже існує")
    except (OSError, ValueError) as exc:
        failure = Failure(code="IO_ERROR", message=compact(str(exc)))
    except KeyboardInterrupt:
        failure = Failure(code="INTERRUPTED", message="операцію перервано")
    else:
        print(result.model_dump_json() if args.json else result.render())
        return 0
    print(
        failure.model_dump_json()
        if args.json
        else f"ERR [{failure.code}]: {failure.message}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
