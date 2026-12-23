# /// script
# requires-python = ">=3.11"
# dependencies = ["pydantic>=2.10,<3"]
# ///
"""Check or format BSL sources with compact, CI-friendly output.

Selects a compatible installed Java from the actual JAR bytecode.
uv installs the inline Pydantic dependency.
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
import zipfile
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
        raise ValueError("невідомий рівень діагностики")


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
            return 0, [f"OK: {self.file_count} файл(ів), {self.threshold.name}+: 0"]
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
                f"Усього: {len(self.findings)} · {counts} · показано: {len(lines)} · приховано: {hidden}"
            )
        return 1, lines


class ConsoleFormatReport(BaseModel):
    file_count: OneBased
    changed_count: ZeroBased

    def render(self) -> str:
        return f"OK: format; змінено: {self.changed_count}/{self.file_count}"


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
            f"GitHub не підтвердив останній реліз (HTTP {e.code}); "
            "для вже завантаженої версії: --no-install"
        ) from e
    tag = release["tag_name"]
    if (
        release.get("draft")
        or release.get("prerelease")
        or not re.fullmatch(r"v?[0-9]+(?:\.[0-9]+)+", tag)
    ):
        raise ValueError("GitHub не повернув стабільний реліз BSL LS")
    assets = [a for a in release["assets"] if a["name"].endswith("-exec.jar")]
    if len(assets) != 1:
        raise ValueError("в останньому релізі не знайдено єдиний *-exec.jar")
    asset = assets[0]
    name = asset["name"]
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    checksum = asset.get("digest") or ""
    if (
        not re.fullmatch(r"bsl-language-server-[A-Za-z0-9._-]+-exec\.jar", name)
        or asset["browser_download_url"] != url
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", checksum)
    ):
        raise ValueError("неочікувана URL-адреса або відсутня SHA-256 релізу")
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
                        raise ValueError("JAR перевищив ліміт завантаження 256 МіБ")
                    out.write(chunk)
        if digest(tmp) != sha256:
            raise ValueError("SHA-256 завантаженого JAR не збігається")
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
            raise ValueError("JAR не знайдено; спочатку запусти без --no-install")
        state = json.loads(marker.read_text(encoding="utf-8"))
        name, sha256 = state["name"], state["sha256"]
        if not re.fullmatch(r"bsl-language-server-[A-Za-z0-9._-]+-exec\.jar", name):
            raise ValueError("некоректна назва JAR у кеші")
        jar = cache / name
        if not jar.is_file() or digest(jar) != sha256:
            raise ValueError("JAR відсутній або пошкоджений; запусти без --no-install")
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


def required_java(jar: Path) -> int:
    """Read executable class versions, not the release name or Build-Jdk header."""
    try:
        with zipfile.ZipFile(jar) as archive:
            with archive.open("META-INF/MANIFEST.MF") as manifest:
                raw = manifest.read(65537)
            if len(raw) > 65536:
                raise ValueError("маніфест JAR перевищує 64 КіБ")
            # JAR manifest continuation lines start with a single space.
            attributes = {}
            for line in re.sub(r"\r?\n ", "", raw.decode("utf-8")).splitlines():
                if not line:
                    break
                key, sep, value = line.partition(": ")
                if sep:
                    attributes[key.lower()] = value
            entry = attributes.get("main-class")
            if not entry:
                raise ValueError("у JAR відсутній Main-Class")
            names = set(archive.namelist())
            main = entry.replace(".", "/") + ".class"
            # Spring Boot launcher and application are compiled separately.
            classes = {main}
            if application := attributes.get("start-class"):
                application = application.replace(".", "/") + ".class"
                classes.add(
                    "BOOT-INF/classes/" + application
                    if "BOOT-INF/classes/" + application in names
                    else application
                )
            # Scan the application's ordinary classes for a higher target.
            # Exclude multi-release variants (the JVM selects compatible ones).
            classes.update(
                name
                for name in names
                if name.startswith("BOOT-INF/classes/")
                and name.endswith(".class")
                and "/META-INF/versions/" not in name
            )
            maximum = 0
            for name in classes:
                with archive.open(name) as class_file:
                    header = class_file.read(8)
                if len(header) != 8 or header[:4] != b"\xca\xfe\xba\xbe":
                    raise ValueError("некоректний заголовок класу JAR")
                maximum = max(maximum, int.from_bytes(header[6:8], "big"))
            if maximum < 45:
                raise ValueError("невідома версія байткоду Java")
            return maximum - 44
    except (zipfile.BadZipFile, KeyError, UnicodeError) as exc:
        raise ValueError("неможливо визначити вимоги Java з JAR") from exc


def java_major(output: str) -> int:
    match = re.search(
        r'(?:java|openjdk)\s+version\s+"([0-9]+)(?:\.([0-9]+))?', output, re.IGNORECASE
    )
    if not match:
        raise ValueError("java -version не повернула відому версію")
    first, second = match.groups()
    major = int(second) if first == "1" and second else int(first)
    if major < 1:
        raise ValueError("некоректна версія Java")
    return major


def java_candidates(explicit: Path | None, platform: str, minimum: int) -> list[str]:
    if explicit is not None:
        return [str(explicit.expanduser().resolve())]
    name = "java.exe" if platform == "win32" else "java"
    candidates = []
    if home := os.environ.get("JAVA_HOME"):
        candidates.append(str(Path(home.strip('"')).expanduser() / "bin" / name))
    if found := shutil.which(name):
        candidates.append(found)
    # Look for side-by-side JDKs without altering user/system settings.
    roots = [Path.home() / ".jdks", Path.home() / ".sdkman/candidates/java"]
    if platform == "darwin":
        if Path("/usr/libexec/java_home").is_file():
            try:
                result = subprocess.run(
                    ["/usr/libexec/java_home", "-F", "-v", f"{minimum}+"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    check=False,
                )
                if result.returncode == 0 and (home := result.stdout.strip()):
                    candidates.append(str(Path(home) / "bin" / name))
            except (OSError, subprocess.TimeoutExpired):
                pass
        roots.extend(
            [
                Path.home() / "Library/Java/JavaVirtualMachines",
                Path("/Library/Java/JavaVirtualMachines"),
                Path("/opt/homebrew/opt"),
                Path("/usr/local/opt"),
            ]
        )
    elif platform == "win32":
        for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if base := os.environ.get(env):
                roots.extend(
                    Path(base) / vendor
                    for vendor in (
                        "Java",
                        "Eclipse Adoptium",
                        "Microsoft",
                        "Amazon Corretto",
                        "Zulu",
                    )
                )
    else:
        roots.extend([Path("/usr/lib/jvm"), Path("/opt/java"), Path("/opt/jdk")])
    for root in roots:
        try:
            for child in sorted(root.iterdir()):
                # Homebrew opt contains many non-JDK packages.
                if root.name == "opt" and not child.name.startswith(
                    ("openjdk", "temurin", "zulu")
                ):
                    continue
                for home in (
                    child,
                    child / "Contents/Home",
                    child / "libexec/openjdk.jdk/Contents/Home",
                ):
                    path = home / "bin" / name
                    if path.is_file():
                        candidates.append(str(path))
        except OSError:
            continue
    return list(dict.fromkeys(candidates))


def resolve_java(
    explicit: Path | None, minimum: int, platform: str = sys.platform
) -> str:
    problem = "виконуваний файл не знайдено"
    installed = set()
    for path in java_candidates(explicit, platform, minimum):
        if not Path(path).is_file():
            continue
        try:
            version = subprocess.run(
                [path, "-version"], capture_output=True, timeout=5, check=False
            )
            details = (version.stderr + version.stdout).decode(
                "utf-8", errors="replace"
            )
            if version.returncode == 0:
                major = java_major(details)
                installed.add(major)
                if major >= minimum:
                    return path
            else:
                problem = compact(
                    details or f"java -version: код {version.returncode}", 100
                )
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            problem = compact(str(exc), 100)
    if installed:
        found = ", ".join(map(str, sorted(installed)))
        raise RuntimeError(
            f"JAR потребує Java {minimum}+, знайдено Java {found}. "
            f"Встанови JDK {minimum}+ або вкажи сумісну Java через --java"
        )
    raise RuntimeError(
        f"JAR потребує Java {minimum}+: {problem}. Перевір --java, JAVA_HOME або PATH"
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
                return f"Несумісна Java: JAR потребує Java {required - 44}+, запущено Java {installed - 44}. Вкажи потрібну через --java"
        return "Несумісна версія Java для цього JAR; вкажи потрібну через --java (деталі: --debug)"
    return f"BSL LS завершився з кодом {code}; подробиці: --debug"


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
            raise ValueError("format приймає лише .bsl або .os")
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
                        f"format: каталог-посилання не підтримується: {path}"
                    )
            for name in names:
                path = directory / name
                if path.suffix.lower() in suffixes:
                    if path.is_symlink() or not path.is_file():
                        raise ValueError(f"format: не звичайний файл: {path}")
                    paths.append(path)
    else:
        raise ValueError(f"джерело не знайдено: {src}")
    if not paths:
        raise ValueError("format: не знайдено файлів .bsl або .os")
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
        raise ValueError("format: LSP повернув рядок поза документом")
    line = lines[position.line]
    units = 0
    for index, char in enumerate(line):
        if units == position.character:
            break
        units += 2 if ord(char) > 0xFFFF else 1
        if units > position.character:
            raise ValueError("format: LSP повернув позицію всередині пари UTF-16")
    else:
        index = len(line)
    if units != position.character:
        raise ValueError("format: LSP повернув стовпець поза рядком")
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
            raise ValueError("format: некоректні або перехресні правки LSP")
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
                    raise RuntimeError("format: LSP закрив потік")
                size = int(headers["content-length"])
                if not 0 < size <= 128 << 20:
                    raise ValueError("format: неприпустимий розмір відповіді LSP")
                body = stream.read(size)
                if len(body) != size:
                    raise RuntimeError("format: неповна відповідь LSP")
                message = json.loads(body)
                if not isinstance(message, dict):
                    raise TypeError("format: некоректна відповідь LSP")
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
                raise RuntimeError(f"LSP {method}: відсутній результат")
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
            raise RuntimeError("BSL LS не підтримує форматування документів")
        if capabilities.get("positionEncoding", "utf-16") != "utf-16":
            raise RuntimeError("format: непідтримуване кодування позицій LSP")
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
                f"format: BSL LS завершився з кодом {self.process.returncode}"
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
                    raise RuntimeError(f"format: файл змінився під час роботи: {path}")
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
            "format: вихідні файли змінилися під час роботи; запис скасовано"
        )
    for path, data in changed.items():
        if digest(path) != before[path]:
            raise RuntimeError(f"format: вихідний файл змінено перед записом: {path}")
        atomic_source_write(path, data)
    return ConsoleFormatReport(file_count=len(before), changed_count=len(changed))


def run(args: argparse.Namespace) -> int:
    formatting = args.command == "format"
    if formatting and args.src.is_symlink():
        raise ValueError("format: символічне посилання замість джерела")
    src = args.src.resolve()
    before = format_snapshot(src) if formatting else {}
    if not formatting and not src.is_dir():
        raise ValueError(f"каталог вихідних файлів не знайдено: {src}")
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
        java = resolve_java(args.java, required_java(jar))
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
                raise ValueError("BSL LS не створив JSON-звіт; використовуй --debug")
            result_report = findings(report, src, LEVELS[args.level])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            if formatting:
                detail = (
                    f"BSL LS не завершився за {args.timeout} с"
                    if isinstance(exc, subprocess.TimeoutExpired)
                    else str(exc)
                )
                raise RuntimeError(
                    f"format: {detail}; можливі часткові зміни, перевір diff"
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
        raise argparse.ArgumentTypeError("очікується ціле число більше нуля")
    return value


def main() -> int:
    if os.name == "nt":
        # Python's redirected console streams can otherwise use a legacy code page.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(
        prog="check_bsl.py",
        description="BSL Language Server: діагностика (check) та форматування (format).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Приклади використання для AI-агентів:

  # Діагностика без зміни вихідних файлів
  uv run check_bsl.py check src

  # Форматування каталогу (змінює вихідні файли)
  uv run check_bsl.py format src

  # Форматування одного файла
  uv run check_bsl.py format src/Module.bsl

  # Додаткові діагностичні зауваження з обмеженням виводу
  uv run check_bsl.py check src --level Warning --max-findings 10

  # Перевірка з конкретними Java та JAR (без мережі BSL LS)
  uv run check_bsl.py check src --java path/to/java --jar path/to/bsl.jar --no-install

  # Старий синтаксис: check
  uv run check_bsl.py src

  uv run check_bsl.py check --help
  uv run check_bsl.py format --help

Для AI-агента: використовуй check для перевірки, format лише для запитаних файлів.
Після format перевір git diff та повтори check.
Код 1: проаналізуй виведені зауваження; якщо вивід обмежено, збільш --max-findings.
Код 2: усунь проблему запуску, за потреби повтори з --debug.

Python 3.11+ та сумісна Java на macOS, Windows або Linux.
Вимоги Java визначаються з байткоду JAR; Java 25+ для BSL LS 1.1.0-rc.12.
Автоматично обирається сумісна встановлена Java; системні налаштування незмінні.
Без --jar перевіряється останній стабільний реліз GitHub; JAR кешується.
Для запуску без мережі підготуй кеш uv та BSL LS, потім використовуй
UV_OFFLINE=1 та --no-install (у PowerShell: $env:UV_OFFLINE="1").

Коди виходу: 0 - успіх; 1 - знайдено зауваження (лише check);
2 - помилка аргументів або запуску, результат не вважається успішним.
format змінює вихідні файли на місці; у разі помилки можливі часткові зміни.""",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--java",
        type=Path,
        metavar="PATH",
        help="явний шлях до java або java.exe (без автоматичного підбору)",
    )
    common.add_argument(
        "--jar",
        type=Path,
        metavar="PATH",
        help="наявний довірений JAR або шлях для завантаження нового",
    )
    common.add_argument(
        "--cache-dir",
        type=Path,
        metavar="PATH",
        help="кеш JAR із правом запису; типово системний каталог кешу",
    )
    common.add_argument(
        "--no-install",
        action="store_true",
        help="без звернень до GitHub: використовувати кеш або наявний --jar",
    )
    common.add_argument(
        "--timeout",
        type=positive,
        default=120,
        metavar="SECONDS",
        help="ліміт часу роботи Java, SECONDS >= 1 (типово: 120)",
    )
    common.add_argument(
        "--debug", action="store_true", help="до 12 рядків журналу Java в stderr"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check",
        parents=[common],
        help="діагностика, вихідні файли не змінюються",
        description="Діагностика BSL; вивід файл:рядок:стовпець [код] повідомлення.",
    )
    check.add_argument("src", type=Path, metavar="SRC", help="каталог вихідних файлів")
    check.add_argument(
        "--level",
        choices=LEVELS,
        default="Error",
        help="мінімальний рівень важливості, включно з вищими (типово: Error)",
    )
    check.add_argument(
        "--max-findings",
        type=positive,
        default=20,
        metavar="N",
        help="максимум рядків діагностики, N >= 1 (типово: 20)",
    )
    fmt = sub.add_parser(
        "format",
        parents=[common],
        help="форматування, змінює файли на місці",
        description="Форматує BSL через LSP-форматер сервера. Не виправляє зауваження. Перевір git diff.",
    )
    fmt.add_argument("src", type=Path, metavar="SRC", help="каталог або файл .bsl/.os")
    argv = sys.argv[1:]
    # Preserve the original invocation: check_bsl.py DIR [check options].
    if argv and argv[0] not in ("check", "format", "-h", "--help"):
        argv = ["check", *argv]
    args = parser.parse_args(argv)
    try:
        return run(args)
    except subprocess.TimeoutExpired:
        failure = ConsoleFailure(message=f"BSL LS не завершився за {args.timeout} с")
    except ValidationError as e:
        first = e.errors(include_input=False, include_context=False, include_url=False)[
            0
        ]
        location = ".".join(map(str, first["loc"])) or "report"
        failure = ConsoleFailure(
            message=f"некоректний звіт BSL: {location} ({first['type']})"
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
