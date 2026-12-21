# /// script
# requires-python = ">=3.11"
# dependencies = ["pydantic>=2.10,<3"]
# ///
"""Check or format BSL sources with compact, CI-friendly output.

Requires compatible Java. uv installs the inline Pydantic dependency.
Check: 0 clean at the selected level, 1 findings, 2 execution failed.
Format: 0 completed, 2 execution failed (inspect diff if writing failed).
Reports and engine logs are temporary; --debug prints the log tail to stderr.
"""

import argparse
import errno
import hashlib
import json
import ntpath
import os
import posixpath
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from enum import IntEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, BinaryIO, Literal
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    TypeAdapter,
    ValidationError,
    field_validator,
)

REPO = "1c-syntax/bsl-language-server"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"


class Severity(IntEnum):
    Error = 1
    Warning = 2
    Information = 3
    Hint = 4


LEVELS = Severity.__members__
ZeroBased = Annotated[StrictInt, Field(ge=0)]
OneBased = Annotated[StrictInt, Field(ge=1)]
NonEmptyString = Annotated[StrictStr, Field(min_length=1)]
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class Position(BaseModel):
    line: ZeroBased
    character: ZeroBased


class Range(BaseModel):
    start: Position


class EngineDiagnostic(BaseModel):
    severity: Severity
    range: Range
    code: StrictStr | StrictInt
    message: StrictStr

    @field_validator("severity", mode="before")
    @classmethod
    def accept_severity(cls, value: object) -> Severity:
        if isinstance(value, str) and value in LEVELS:
            return LEVELS[value]
        if type(value) is int and value in (1, 2, 3, 4):
            return Severity(value)
        raise ValueError("неизвестный уровень диагностики")


class AnalyzedFile(BaseModel):
    path: NonEmptyString
    diagnostics: list[EngineDiagnostic]


class EngineReport(BaseModel):
    fileinfos: Annotated[list[AnalyzedFile], Field(min_length=1)]


class ConsoleFinding(BaseModel):
    model_config = ConfigDict(frozen=True)
    severity: Severity
    path: NonEmptyString
    line: OneBased
    column: OneBased
    code: StrictStr | StrictInt
    message: StrictStr

    def render(self, *, mixed: bool) -> str:
        # Normal paths pass through exactly; escape only to keep control
        # characters from changing the terminal or breaking the line format.
        path = (
            json.dumps(self.path, ensure_ascii=True)
            if CONTROL.search(self.path)
            else self.path
        )
        label = f"{self.severity.name}/{self.code}" if mixed else str(self.code)
        return f"{path}:{self.line}:{self.column} [{compact(label, 100)}] {compact(self.message)}"


class ConsoleReport(BaseModel):
    file_count: OneBased
    threshold: Severity
    findings: list[ConsoleFinding]

    def render(self, limit: int) -> tuple[Literal[0, 1], list[str]]:
        if not self.findings:
            return 0, [f"OK: {self.file_count} файл(ов), {self.threshold.name}+: 0"]
        lines = [
            item.render(mixed=self.threshold != Severity.Error)
            for item in self.findings[:limit]
        ]
        if (hidden := len(self.findings) - len(lines)) > 0:
            counts = " · ".join(
                f"{level.name}: {count}"
                for level in Severity
                if (count := sum(item.severity == level for item in self.findings))
            )
            lines.append(
                f"Итого: {len(self.findings)} · {counts} · показано: {len(lines)} · скрыто: {hidden}"
            )
        return 1, lines


class ConsoleFormatReport(BaseModel):
    file_count: OneBased
    changed_count: ZeroBased

    def render(self) -> str:
        return f"OK: format; изменено: {self.changed_count}/{self.file_count}"


class ConsoleFailure(BaseModel):
    message: StrictStr

    def render(self) -> str:
        return f"ERR: {compact(self.message)}"


def compact(value: str, limit: int = 180) -> str:
    value = " ".join(CONTROL.sub(" ", value).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def request(url: str):
    return urlopen(Request(url, headers={"User-Agent": "check-bsl/2"}), timeout=45)


def release_asset() -> tuple[str, str, str]:
    try:
        with request(LATEST) as response:
            release = json.load(response)
    except HTTPError as e:
        raise ValueError(
            f"GitHub не подтвердил последний релиз (HTTP {e.code}); "
            "для уже скачанной версии: --no-install"
        ) from e
    tag = release["tag_name"]
    if (
        release.get("draft")
        or release.get("prerelease")
        or not re.fullmatch(r"v?[0-9]+(?:\.[0-9]+)+", tag)
    ):
        raise ValueError("GitHub не вернул стабильный релиз BSL LS")
    assets = [a for a in release["assets"] if a["name"].endswith("-exec.jar")]
    if len(assets) != 1:
        raise ValueError("в последнем релизе не найден единственный *-exec.jar")
    asset = assets[0]
    name = asset["name"]
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    checksum = asset.get("digest") or ""
    if (
        not re.fullmatch(r"bsl-language-server-[A-Za-z0-9._-]+-exec\.jar", name)
        or asset["browser_download_url"] != url
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", checksum)
    ):
        raise ValueError("неожиданный URL или отсутствует SHA-256 релиза")
    return name, url, checksum.split(":", 1)[1]


def download(target: Path, url: str, sha256: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
            tmp = Path(out.name)
            with request(url) as response:
                size = 0
                while chunk := response.read(1 << 20):
                    size += len(chunk)
                    if size > 256 << 20:
                        raise ValueError("JAR превысил лимит загрузки 256 МиБ")
                    out.write(chunk)
        if digest(tmp) != sha256:
            raise ValueError("SHA-256 скачанного JAR не совпал")
        tmp.replace(target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def write_marker(marker: Path, name: str, sha256: str) -> None:
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=marker.parent, mode="w", encoding="utf-8", delete=False
        ) as out:
            tmp = Path(out.name)
            json.dump({"name": name, "sha256": sha256}, out)
        tmp.replace(marker)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def jar_for(
    explicit: Path | None, cache: Path, fallback: Path | None, *, no_install: bool
) -> Path:
    # An existing explicit JAR is the opt-in to pin a trusted local version.
    if explicit is not None and explicit.is_file():
        return explicit
    marker = cache / "latest.json"
    if no_install:
        if explicit is not None or not marker.is_file():
            raise ValueError("JAR не найден; сначала запусти без --no-install")
        state = json.loads(marker.read_text(encoding="utf-8"))
        name, sha256 = state["name"], state["sha256"]
        if not re.fullmatch(r"bsl-language-server-[A-Za-z0-9._-]+-exec\.jar", name):
            raise ValueError("некорректное имя JAR в кеше")
        jar = cache / name
        if not jar.is_file() or digest(jar) != sha256:
            raise ValueError("JAR отсутствует или повреждён; запусти без --no-install")
        return jar

    name, url, sha256 = release_asset()
    target = explicit or cache / name
    try:
        if not target.is_file() or digest(target) != sha256:
            download(target, url, sha256)
        if explicit is None:
            write_marker(marker, name, sha256)
        return target
    except OSError as e:
        if (
            fallback is None
            or explicit is not None
            or e.errno
            not in (
                errno.EACCES,
                errno.EPERM,
                errno.EROFS,
            )
        ):
            raise
        # A cloud sandbox may have a read-only home directory.
        target = fallback / name
        download(target, url, sha256)
        return target


def source_path(value: str, root: Path, *, windows: bool = os.name == "nt") -> str:
    if value.lower().startswith("file:"):
        url = urlsplit(value)
        value = unquote(url.path)
        if url.netloc and url.netloc.lower() != "localhost":
            value = f"//{unquote(url.netloc)}{value}"
        elif windows and re.match(r"^/[A-Za-z]:/", value):
            value = value[1:]
    cls = PureWindowsPath if windows else PurePosixPath
    norm = ntpath.normpath if windows else posixpath.normpath
    path = cls(norm(value))
    base = cls(str(root))
    if path.is_absolute() and path.is_relative_to(base):
        return path.relative_to(base).as_posix()
    return path.as_posix()


def default_cache_dir(platform: str = sys.platform) -> Path:
    if xdg := os.environ.get("XDG_CACHE_HOME"):
        return Path(xdg).expanduser() / "check-bsl"
    if platform == "win32":
        base = (
            Path(os.environ["LOCALAPPDATA"])
            if os.environ.get("LOCALAPPDATA")
            else Path.home() / "AppData" / "Local"
        )
    elif platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path.home() / ".cache"
    return base / "check-bsl"


def java_candidates(explicit: Path | None, platform: str) -> list[str]:
    if explicit is not None:
        return [str(explicit.expanduser().resolve())]
    name = "java.exe" if platform == "win32" else "java"
    candidates = []
    if home := os.environ.get("JAVA_HOME"):
        candidates.append(str(Path(home.strip('"')).expanduser() / "bin" / name))
    if found := shutil.which(name):
        candidates.append(found)
    # macOS can expose only a launcher shim on PATH. Try the system JDK locator too.
    if platform == "darwin" and Path("/usr/libexec/java_home").is_file():
        try:
            result = subprocess.run(
                ["/usr/libexec/java_home"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        else:
            if (home := result.stdout.strip()) and result.returncode == 0:
                candidates.append(str(Path(home) / "bin" / name))
    return list(dict.fromkeys(candidates))


def resolve_java(explicit: Path | None, platform: str = sys.platform) -> str:
    problem = "не найден исполняемый файл"
    for path in java_candidates(explicit, platform):
        if not Path(path).is_file():
            continue
        try:
            version = subprocess.run(
                [path, "-version"], capture_output=True, timeout=5, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            problem = str(exc)
        else:
            if version.returncode == 0:
                return path
            details = (version.stderr or version.stdout).decode(
                "utf-8", errors="replace"
            )
            problem = compact(
                details or f"java -version: код {version.returncode}", 130
            )
    raise RuntimeError(
        f"Java не запускается: {problem}. Проверь --java, JAVA_HOME или PATH"
    )


def java_failure(log: Path, code: int) -> str:
    with log.open("rb") as f:
        f.seek(max(0, log.stat().st_size - 16384))
        tail = f.read().decode("utf-8", errors="replace")
    if "UnsupportedClassVersionError" in tail:
        versions = re.search(
            r"class file version (\d+)\.\d+.*?up to (\d+)\.\d+", tail, re.DOTALL
        )
        if versions:
            required, installed = map(int, versions.groups())
            if required >= 49 and installed >= 49:
                return f"Несовместимая Java: JAR требует Java {required - 44}+, запущена Java {installed - 44}. Укажи нужную через --java"
        return "Несовместимая версия Java для этого JAR; укажи нужную через --java (детали: --debug)"
    return f"BSL LS завершился с кодом {code}; подробности: --debug"


def findings(report: Path, root: Path, threshold: Severity) -> ConsoleReport:
    data = EngineReport.model_validate_json(report.read_bytes())
    found = set()
    for row in data.fileinfos:
        path = source_path(row.path, root)
        for item in row.diagnostics:
            if item.severity > threshold:
                continue
            start = item.range.start
            found.add(
                ConsoleFinding(
                    severity=item.severity,
                    path=path,
                    line=start.line + 1,
                    column=start.character + 1,
                    code=item.code,
                    message=item.message,
                )
            )
    return ConsoleReport(
        file_count=len(data.fileinfos),
        threshold=threshold,
        findings=sorted(
            found,
            key=lambda x: (
                x.severity,
                x.path,
                x.line,
                x.column,
                str(x.code),
                x.message,
            ),
        ),
    )


def format_snapshot(src: Path) -> dict[Path, str]:
    """Record original bytes before formatting and validate the scope."""
    suffixes = {".bsl", ".os"}
    if src.is_file():
        if src.suffix.lower() not in suffixes:
            raise ValueError("format принимает только .bsl или .os")
        paths = [src]
    elif src.is_dir():
        paths = []

        def raise_walk_error(error: OSError) -> None:
            raise error

        for dirname, dirs, names in os.walk(src, onerror=raise_walk_error):
            directory = Path(dirname)
            # Refuse linked directories rather than format outside the scope.
            for name in dirs:
                path = directory / name
                if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                    raise ValueError(
                        f"format: ссылочный каталог не поддерживается: {path}"
                    )
            for name in names:
                path = directory / name
                if path.suffix.lower() in suffixes:
                    if path.is_symlink() or not path.is_file():
                        raise ValueError(f"format: не обычный файл: {path}")
                    paths.append(path)
    else:
        raise ValueError(f"источник не найден: {src}")
    if not paths:
        raise ValueError("format: не найдено файлов .bsl или .os")
    return {path: digest(path) for path in sorted(paths)}


class EditRange(Range):
    end: Position


class FormatEdit(BaseModel):
    range: EditRange
    newText: StrictStr


FORMAT_EDITS = TypeAdapter(list[FormatEdit])


def lsp_offset(text: str, position: Position) -> int:
    # LSP defaults to UTF-16 code units, not Python code points.
    lines = text.split("\n")
    if position.line >= len(lines):
        raise ValueError("format: LSP вернул строку вне документа")
    line = lines[position.line]
    units = 0
    for index, char in enumerate(line):
        if units == position.character:
            break
        units += 2 if ord(char) > 0xFFFF else 1
        if units > position.character:
            raise ValueError("format: LSP вернул позицию внутри UTF-16 пары")
    else:
        index = len(line)
    if units != position.character:
        raise ValueError("format: LSP вернул колонку вне строки")
    return sum(len(previous) + 1 for previous in lines[: position.line]) + index


def apply_format_edits(text: str, edits: list[FormatEdit]) -> str:
    ranges = sorted(
        (
            lsp_offset(text, edit.range.start),
            lsp_offset(text, edit.range.end),
            edit.newText,
        )
        for edit in edits
    )
    previous_end = 0
    for start, end, _ in ranges:
        if start < previous_end or end < start:
            raise ValueError("format: некорректные или пересекающиеся правки LSP")
        previous_end = end
    for start, end, replacement in reversed(ranges):
        text = text[:start] + replacement + text[end:]
    return text


def atomic_source_write(path: Path, content: bytes) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temp = Path(output.name)
            output.write(content)
        shutil.copymode(path, temp)
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


class LspFormatter:
    """Minimal JSON-RPC client for BSL LS document formatting."""

    def __init__(self, process: subprocess.Popen[bytes], timeout: int):
        self.process = process
        self.timeout = timeout
        self.deadline = time.monotonic() + timeout
        self.sequence = 0
        self.messages: queue.Queue[dict | Exception] = queue.Queue()
        self.reader = threading.Thread(target=self.read_messages, daemon=True)
        self.reader.start()

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired("BSL LS LSP", self.timeout)
        return seconds

    def read_messages(self) -> None:
        assert self.process.stdout is not None
        stream: BinaryIO = self.process.stdout
        try:
            while True:
                headers = {}
                while line := stream.readline(8192):
                    if line in (b"\r\n", b"\n"):
                        break
                    key, value = line.decode("ascii").split(":", 1)
                    headers[key.lower()] = value.strip()
                else:
                    raise RuntimeError("format: LSP закрыл поток")
                size = int(headers["content-length"])
                if not 0 < size <= 128 << 20:
                    raise ValueError("format: недопустимый размер ответа LSP")
                body = stream.read(size)
                if len(body) != size:
                    raise RuntimeError("format: неполный ответ LSP")
                message = json.loads(body)
                if not isinstance(message, dict):
                    raise TypeError("format: неверный ответ LSP")
                self.messages.put(message)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            self.messages.put(error)

    def send(self, message: dict) -> None:
        self.remaining()
        assert self.process.stdin is not None
        body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode(
            "utf-8"
        )
        self.process.stdin.write(
            f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        )
        self.process.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        message: dict = {"method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def call(self, method: str, params: dict | None = None):
        self.sequence += 1
        request_id = self.sequence
        message: dict = {"method": method, "id": request_id}
        if params is not None:
            message["params"] = params
        self.send(message)
        while True:
            try:
                reply = self.messages.get(timeout=self.remaining())
            except queue.Empty as error:
                raise subprocess.TimeoutExpired("BSL LS LSP", self.timeout) from error
            if isinstance(reply, Exception):
                raise reply
            if "method" in reply:
                # A server notification is not a request for user action.
                if "id" in reply:
                    self.send(
                        {
                            "id": reply["id"],
                            "error": {
                                "code": -32601,
                                "message": "Method not supported",
                            },
                        }
                    )
                continue
            if reply.get("id") != request_id:
                continue
            if "error" in reply:
                error = reply["error"]
                raise RuntimeError(f"LSP {method}: {error}")
            if "result" not in reply:
                raise RuntimeError(f"LSP {method}: отсутствует результат")
            return reply["result"]

    def initialize(self, root: Path) -> None:
        uri = root.as_uri()
        result = self.call(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": uri,
                "capabilities": {"general": {"positionEncodings": ["utf-16"]}},
                "workspaceFolders": [{"uri": uri, "name": root.name}],
            },
        )
        capabilities = result.get("capabilities", {})
        if not capabilities.get("documentFormattingProvider"):
            raise RuntimeError("BSL LS не поддерживает форматирование документов")
        if capabilities.get("positionEncoding", "utf-16") != "utf-16":
            raise RuntimeError("format: неподдерживаемая кодировка позиций LSP")
        self.notify("initialized", {})

    def format_document(self, path: Path, text: str) -> str:
        uri = path.as_uri()
        self.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": "bsl",
                    "version": 1,
                    "text": text,
                }
            },
        )
        result = self.call(
            "textDocument/formatting",
            {
                "textDocument": {"uri": uri},
                "options": {"tabSize": 4, "insertSpaces": False},
            },
        )
        self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        edits = FORMAT_EDITS.validate_python(result if result is not None else [])
        return apply_format_edits(text, edits)

    def close(self) -> None:
        self.call("shutdown")
        self.notify("exit")
        self.process.wait(timeout=self.remaining())
        if self.process.returncode:
            raise RuntimeError(
                f"format: BSL LS завершился с кодом {self.process.returncode}"
            )


def format_sources(
    src: Path, before: dict[Path, str], java: str, jar: Path, log: Path, timeout: int
) -> ConsoleFormatReport:
    # The v1.0.7 CLI formatter fails with ScopeNotActiveException;
    # call the same server's actual document formatter via LSP instead.
    # Do not write any source until all format responses have arrived.
    changed: dict[Path, bytes] = {}
    root = src if src.is_dir() else src.parent
    with log.open("wb") as error_log:
        process = subprocess.Popen(
            [java, "-jar", str(jar), "--lsp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=error_log,
        )
        try:
            client = LspFormatter(process, timeout)
            client.initialize(root)
            for path, original_digest in before.items():
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != original_digest:
                    raise RuntimeError(
                        f"format: файл изменился во время работы: {path}"
                    )
                bom = raw.startswith(b"\xef\xbb\xbf")
                original = raw.decode("utf-8-sig")
                newline = "\r\n" if "\r\n" in original else "\n"
                normalized = original.replace("\r\n", "\n").replace("\r", "\n")
                result = client.format_document(path, normalized)
                if result != normalized:
                    result = result.replace("\r\n", "\n").replace("\r", "\n")
                    data = result.replace("\n", newline).encode("utf-8")
                    if bom:
                        data = b"\xef\xbb\xbf" + data
                    if data != raw:
                        changed[path] = data
            client.close()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()
    if format_snapshot(src) != before:
        raise RuntimeError(
            "format: исходники изменились во время работы; запись отменена"
        )
    for path, data in changed.items():
        if digest(path) != before[path]:
            raise RuntimeError(f"format: исходник изменён перед записью: {path}")
        atomic_source_write(path, data)
    return ConsoleFormatReport(file_count=len(before), changed_count=len(changed))


def run(args: argparse.Namespace) -> int:
    formatting = args.command == "format"
    if formatting and args.src.is_symlink():
        raise ValueError("format: символическая ссылка вместо источника")
    src = args.src.resolve()
    before = format_snapshot(src) if formatting else {}
    if not formatting and not src.is_dir():
        raise ValueError(f"каталог исходников не найден: {src}")
    java = resolve_java(args.java)
    cache = args.cache_dir or default_cache_dir()
    with tempfile.TemporaryDirectory(prefix="check-bsl-") as d:
        out = Path(d)
        explicit = args.jar.expanduser().resolve() if args.jar is not None else None
        jar = jar_for(
            explicit,
            cache.expanduser().resolve(),
            out if args.cache_dir is None else None,
            no_install=args.no_install,
        )
        log = out / "engine.log"
        try:
            if formatting:
                formatted = format_sources(src, before, java, jar, log, args.timeout)
                print(formatted.render())
                return 0
            command = [
                java,
                "-jar",
                str(jar),
                "--analyze",
                "--srcDir",
                str(src),
                "--reporter",
                "json",
                "--outputDir",
                d,
            ]
            with log.open("wb") as f:
                result = subprocess.run(
                    command,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    timeout=args.timeout,
                    check=False,
                )
            if result.returncode:
                raise RuntimeError(java_failure(log, result.returncode))
            report = out / "bsl-json.json"
            if not report.is_file():
                raise ValueError("BSL LS не создал JSON-отчёт; используй --debug")
            result_report = findings(report, src, LEVELS[args.level])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            if formatting:
                detail = (
                    f"BSL LS не завершился за {args.timeout} с"
                    if isinstance(exc, subprocess.TimeoutExpired)
                    else str(exc)
                )
                raise RuntimeError(
                    f"format: {detail}; возможны частичные изменения, проверь diff"
                ) from exc
            raise
        finally:
            if args.debug and log.is_file():
                with log.open("rb") as f:
                    f.seek(max(0, log.stat().st_size - 16384))
                    lines = f.read().decode("utf-8", errors="replace").splitlines()
                    for line in lines[-12:]:
                        print(f"BSL LS: {compact(line, 240)}", file=sys.stderr)
    exit_code, lines = result_report.render(args.max_findings)
    for line in lines:
        print(line)
    return exit_code


def positive(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("ожидается целое число больше нуля")
    return value


def main() -> int:
    if os.name == "nt":
        # Python's redirected console streams can otherwise use a legacy code page.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(
        prog="check_bsl.py",
        description="BSL Language Server: диагностика (check) и форматирование (format).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Примеры использования для AI-агентов:

  # Диагностика без изменения исходников
  uv run check_bsl.py check src

  # Форматирование каталога (изменяет исходники)
  uv run check_bsl.py format src

  # Форматирование одного файла
  uv run check_bsl.py format src/Module.bsl

  # Дополнительные диагностики с ограничением вывода
  uv run check_bsl.py check src --level Warning --max-findings 10

  # Старый синтаксис: check
  uv run check_bsl.py src

  uv run check_bsl.py check --help
  uv run check_bsl.py format --help

Для AI-агента: используй check для проверки, format только для запрошенных файлов.
После format проверь git diff и повтори check.
Код 1: разбери выведенные диагностики; при усечении увеличь --max-findings.
Код 2: исправь проблему запуска, при необходимости повтори с --debug.

Python 3.11+ и Java на macOS, Windows или Linux.
Без --jar проверяется последний стабильный релиз GitHub; JAR кешируется.
Для полностью офлайн-запуска прогрей кеш uv и BSL LS, затем используй
UV_OFFLINE=1 и --no-install (в PowerShell: $env:UV_OFFLINE="1").

Коды выхода: 0 - успех; 1 - найдены диагностики (только check);
2 - ошибка аргументов или запуска, результат не считается успешным.
format изменяет исходники на месте; при ошибке возможны частичные изменения.""",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--java", type=Path, metavar="PATH", help="явный путь к java или java.exe"
    )
    common.add_argument(
        "--jar",
        type=Path,
        metavar="PATH",
        help="существующий доверенный JAR или путь, куда скачать новый",
    )
    common.add_argument(
        "--cache-dir",
        type=Path,
        metavar="PATH",
        help="записываемый кеш JAR; по умолчанию системный каталог кеша",
    )
    common.add_argument(
        "--no-install",
        action="store_true",
        help="без обращений к GitHub: использовать кеш или существующий --jar",
    )
    common.add_argument(
        "--timeout",
        type=positive,
        default=120,
        metavar="SECONDS",
        help="лимит работы Java, SECONDS >= 1 (по умолчанию: 120)",
    )
    common.add_argument(
        "--debug", action="store_true", help="до 12 строк лога Java в stderr"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check",
        parents=[common],
        help="диагностика, исходники не изменяются",
        description="Диагностика BSL; вывод файл:строка:колонка [код] сообщение.",
    )
    check.add_argument("src", type=Path, metavar="SRC", help="каталог исходников")
    check.add_argument(
        "--level",
        choices=LEVELS,
        default="Error",
        help="минимальная серьёзность, включая более важные (по умолчанию: Error)",
    )
    check.add_argument(
        "--max-findings",
        type=positive,
        default=20,
        metavar="N",
        help="максимум строк диагностик, N >= 1 (по умолчанию: 20)",
    )
    fmt = sub.add_parser(
        "format",
        parents=[common],
        help="форматирование, изменяет файлы на месте",
        description="Форматирует BSL через LSP-форматтер сервера. Не исправляет диагностики. Проверь git diff.",
    )
    fmt.add_argument("src", type=Path, metavar="SRC", help="каталог или файл .bsl/.os")
    argv = sys.argv[1:]
    # Preserve the original invocation: check_bsl.py DIR [check options].
    if argv and argv[0] not in ("check", "format", "-h", "--help"):
        argv = ["check", *argv]
    args = parser.parse_args(argv)
    try:
        return run(args)
    except subprocess.TimeoutExpired:
        failure = ConsoleFailure(message=f"BSL LS не завершился за {args.timeout} с")
    except ValidationError as e:
        first = e.errors(include_input=False, include_context=False, include_url=False)[
            0
        ]
        location = ".".join(map(str, first["loc"])) or "report"
        failure = ConsoleFailure(
            message=f"некорректный отчёт BSL: {location} ({first['type']})"
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as e:
        failure = ConsoleFailure(message=str(e))
    print(failure.render(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
