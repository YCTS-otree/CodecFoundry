#!/usr/bin/env python3
"""CodecFoundry v1.8.1: single-file PySide6 video transcoder.

The backend and desktop UI intentionally live in this one source file.  The GPU
capability database remains external data: driver/runtime discovery tells us which
GPUs exist, while ``gpus.json`` states how many independent encoding jobs the
operator wants to run and which codecs each GPU can encode/decode.
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import errno
from ctypes import wintypes
from difflib import SequenceMatcher
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
import queue
import re
import signal
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

import random
import unicodedata
import uuid
from email.utils import parsedate_to_datetime
from http.client import HTTPException


# Device identity from the CPVC licensing Core (YCTS_MACHINE_V1).
class MachineIdentityError(RuntimeError):
    pass


MACHINE_SCHEME = "YCTS_MACHINE_V1"
_COMPONENT_ORDER = (
    "SMBIOS_UUID",
    "BASEBOARD_SERIAL",
    "CPU_ID",
    "MACHINE_GUID",
)
_PLACEHOLDERS = {
    "NONE",
    "NULL",
    "UNKNOWN",
    "DEFAULT STRING",
    "TO BE FILLED BY O.E.M.",
    "TO BE FILLED BY OEM",
    "NOT SPECIFIED",
    "SYSTEM SERIAL NUMBER",
}
_WHITE_SPACE = frozenset(
    list(range(0x0009, 0x000E))
    + [0x0020, 0x0085, 0x00A0, 0x1680]
    + list(range(0x2000, 0x200B))
    + [0x2028, 0x2029, 0x202F, 0x205F, 0x3000]
)


@dataclass(frozen=True)
class MachineComponents:
    smbios_uuid: tuple[str, ...] = ()
    baseboard_serial: tuple[str, ...] = ()
    cpu_id: tuple[str, ...] = ()
    machine_guid: tuple[str, ...] = ()

    def as_protocol_mapping(self) -> dict[str, tuple[str, ...]]:
        return {
            "SMBIOS_UUID": self.smbios_uuid,
            "BASEBOARD_SERIAL": self.baseboard_serial,
            "CPU_ID": self.cpu_id,
            "MACHINE_GUID": self.machine_guid,
        }


def _collapse_unicode_whitespace(value: str) -> str:
    output: list[str] = []
    in_space = False
    for character in value:
        if ord(character) in _WHITE_SPACE:
            if output and not in_space:
                output.append(" ")
            in_space = True
        else:
            output.append(character)
            in_space = False
    if output and output[-1] == " ":
        output.pop()
    return "".join(output)


def normalize_component(value: object, *, is_uuid: bool = False) -> str | None:
    if value is None:
        return None
    text = str(value)
    if is_uuid and len(text) >= 2 and text.startswith("{") and text.endswith("}"):
        text = text[1:-1]
    text = text.replace("\x00", "")
    text = unicodedata.normalize("NFKC", text)
    text = _collapse_unicode_whitespace(text).upper()
    if not text or text in _PLACEHOLDERS:
        return None
    compact = text.replace("-", "").replace(" ", "")
    if compact and (set(compact) == {"0"} or set(compact) == {"F"}):
        return None
    if is_uuid:
        try:
            text = str(uuid.UUID(text)).upper()
        except ValueError:
            pass
    return text


def _normalize_many(values: Iterable[object], *, is_uuid: bool = False) -> tuple[str, ...]:
    normalized = {
        item
        for value in values
        if (item := normalize_component(value, is_uuid=is_uuid)) is not None
    }
    return tuple(sorted(normalized, key=lambda item: item.encode("utf-8")))


def normalize_components(
    *,
    smbios_uuid: Iterable[object] = (),
    baseboard_serial: Iterable[object] = (),
    cpu_id: Iterable[object] = (),
    machine_guid: Iterable[object] = (),
) -> MachineComponents:
    return MachineComponents(
        smbios_uuid=_normalize_many(smbios_uuid, is_uuid=True),
        baseboard_serial=_normalize_many(baseboard_serial),
        cpu_id=_normalize_many(cpu_id),
        machine_guid=_normalize_many(machine_guid),
    )


def canonical_machine_material(components: MachineComponents) -> bytes:
    mapping = components.as_protocol_mapping()
    if not any(mapping.values()):
        raise MachineIdentityError("no usable YCTS_MACHINE_V1 components are available")
    lines = [MACHINE_SCHEME]
    for key in _COMPONENT_ORDER:
        escaped = (
            value.replace("%", "%25").replace("|", "%7C")
            for value in mapping[key]
        )
        lines.append(f"{key}={'|'.join(escaped)}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def machine_id_from_components(components: MachineComponents) -> str:
    return hashlib.sha256(canonical_machine_material(components)).hexdigest()


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _read_machine_guid() -> object | None:
    try:
        import winreg

        access = winreg.KEY_READ
        if hasattr(winreg, "KEY_WOW64_64KEY"):
            access |= winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            access,
        ) as key:
            return winreg.QueryValueEx(key, "MachineGuid")[0]
    except (ImportError, OSError):
        return None


def collect_windows_components() -> MachineComponents:
    if os.name != "nt":
        raise MachineIdentityError("YCTS_MACHINE_V1 collection is supported only on Windows")

    script = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$OutputEncoding = [Console]::OutputEncoding
$csp = Get-CimInstance Win32_ComputerSystemProduct | Select-Object -First 1
$boards = @(Get-CimInstance Win32_BaseBoard | ForEach-Object { $_.SerialNumber })
$cpus = @(Get-CimInstance Win32_Processor | ForEach-Object { $_.ProcessorId })
[PSCustomObject]@{
  smbios_uuid = $csp.UUID
  baseboard_serial = $boards
  cpu_id = $cpus
} | ConvertTo-Json -Compress -Depth 3
"""
    try:
        process = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MachineIdentityError(f"failed to query Windows CIM: {exc}") from exc

    data: dict[str, object] = {}
    if process.returncode == 0 and process.stdout.strip():
        try:
            parsed = json.loads(process.stdout)
            if isinstance(parsed, dict):
                data = parsed
        except (json.JSONDecodeError, UnicodeError):
            data = {}

    components = normalize_components(
        smbios_uuid=_as_list(data.get("smbios_uuid")),
        baseboard_serial=_as_list(data.get("baseboard_serial")),
        cpu_id=_as_list(data.get("cpu_id")),
        machine_guid=_as_list(_read_machine_guid()),
    )
    if not any(components.as_protocol_mapping().values()):
        detail = process.stderr.strip() or "CIM and registry returned no usable values"
        raise MachineIdentityError(f"cannot build local machine identity: {detail}")
    return components


def get_machine_id() -> str:
    """Collect this Windows machine and return its YCTS_MACHINE_V1 identifier."""

    return machine_id_from_components(collect_windows_components())


USAGE_ENDPOINT = "https://license.ycts.top/api/v1/usage"
USAGE_RETRY_DELAYS = (5, 30, 120)


def _retry_after(value):
    if not value:
        return None
    try:
        value = value.strip()
        if value.isascii() and value.isdigit():
            return float(value)
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _report_usage(deadline):
    try:
        machine_id = get_machine_id()
        if not re.fullmatch("[0-9a-f]{64}", machine_id):
            return
        body = json.dumps({
            "software_id": "codecfoundry",
            "software_name": "CodecFoundry",
            "machine_id": machine_id,
            "event_id": str(uuid.uuid4()),
        }).encode("utf-8")
        request = Request(USAGE_ENDPOINT, data=body, method="POST",
                          headers={"Content-Type": "application/json"})
        for attempt in range(len(USAGE_RETRY_DELAYS) + 1):
            if time.monotonic() >= deadline:
                return
            delay = None
            try:
                with urlopen(request, timeout=5):
                    return
            except HTTPError as exc:
                with exc:
                    if exc.code == 429:
                        delay = _retry_after(exc.headers.get("Retry-After"))
                    elif exc.code != 408 and not 500 <= exc.code < 600:
                        return
            except (OSError, HTTPException):
                pass
            if attempt == len(USAGE_RETRY_DELAYS):
                return
            if delay is None:
                delay = USAGE_RETRY_DELAYS[attempt] * random.uniform(1, 1.2)
            if time.monotonic() + delay >= deadline:
                return
            time.sleep(delay)
    except Exception:
        # Fingerprint and transport failures are private and never affect startup.
        return


def report_startup():
    if os.name == "nt":
        try:
            threading.Thread(target=_report_usage, args=(time.monotonic() + 600,),
                             name="CodecFoundry-Usage", daemon=True).start()
        except RuntimeError:
            pass


def windows_creation_flags(*, new_process_group: bool = False) -> int:
    """Return Windows child-process flags that never allocate a console window."""
    if os.name != "nt":
        return 0
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return flags


def windows_console_window() -> int | None:
    """Return this process' console HWND, if Windows attached one."""
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return None
    try:
        get_console_window = ctypes.windll.kernel32.GetConsoleWindow
        get_console_window.restype = wintypes.HWND
        return get_console_window() or None
    except (AttributeError, OSError):
        return None


def relaunch_gui_with_pythonw() -> bool:
    """Hand a console-hosted GUI launch to pythonw.exe when it is available."""
    if not windows_console_window():
        return False
    executable = Path(sys.executable)
    if executable.name.casefold() != "python.exe":
        return False
    pythonw = executable.with_name("pythonw.exe")
    if not pythonw.is_file():
        return False
    try:
        subprocess.Popen(
            [str(pythonw), str(Path(__file__).resolve()), *sys.argv[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=(
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            ),
        )
    except OSError:
        return False
    return True


def detach_windows_console_for_gui() -> None:
    """Hide and release an accidentally attached console for GUI operation."""
    console_window = windows_console_window()
    if not console_window:
        return
    try:
        ctypes.windll.user32.ShowWindow(console_window, 0)  # SW_HIDE
        ctypes.windll.kernel32.FreeConsole()
    except (AttributeError, OSError):
        return
    # Prevent print() and libraries from writing through invalid console handles.
    sys.stdin = None
    sys.stdout = None
    sys.stderr = None


# Do this before importing PySide6 or discovering hardware.  A .pyw association
# may still point at python.exe on a user's machine; handing off early prevents its
# temporary console from lingering for the lifetime of the GUI application.
if __name__ == "__main__" and not ({"--cli", "--version"} & set(sys.argv)):
    if not os.environ.get("CODECFOUNDRY_NO_RELAUNCH"):
        if relaunch_gui_with_pythonw():
            raise SystemExit(0)
    detach_windows_console_for_gui()


VIDEO_EXTENSIONS = {
    ".3gp", ".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4",
    ".mpeg", ".mpg", ".mts", ".ts", ".webm", ".wmv",
}
CODECFOUNDRY_VERSION = "1.8.1"
DEFAULT_PARALLEL_MINUTES = 3
PARALLEL_SAMPLE_SECONDS = 5.0
PREFERENCES_FORMAT_VERSION = "1.3.7"
MIN_PREFERENCES_FORMAT_VERSION = (1, 3, 7, 0)
HEVC_TO_AV1_CQ_RATIO = 1.235
HLM_FORMAT = "FlashCut Highlight Markers"
SUPPORTED_HLM_VERSION = 2
CODEC_ALIASES = {
    "av01": "av1",
    "avc": "h264",
    "avc1": "h264",
    "h265": "hevc",
    "hev1": "hevc",
    "hvc1": "hevc",
    "mpeg2video": "mpeg2",
}
PRINT_LOCK = threading.Lock()
OUTPUT_CALLBACK = None
EVENT_CALLBACK = None
UNREADABLE_INPUT_CALLBACK = None
REFERENCE_PIXELS = 1920 * 1080

# Every FFmpeg/ffprobe PID this process ever spawned.  Used as a last-resort
# sweep so "停止全部" can never leave a stray encoder running, even if it was
# started outside the ProcessController's registration window.
_app_processes: set[int] = set()
_app_processes_lock = threading.Lock()


def _track_process(pid: int) -> None:
    with _app_processes_lock:
        _app_processes.add(pid)


def kill_all_app_processes() -> None:
    """taskkill every tracked PID; already-dead PIDs are harmless no-ops."""
    with _app_processes_lock:
        pids = list(_app_processes)
        _app_processes.clear()
    for pid in pids:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
                creationflags=windows_creation_flags(),
            )
            say(f"[进程] 已终止残留进程 PID {pid}")
        except (OSError, subprocess.TimeoutExpired):
            pass


class TranscodeError(RuntimeError):
    """An expected configuration, probing, or transcoding error."""


class NoHardwareEncoder(TranscodeError):
    """The request needs hardware and no enabled backend passed the probe."""


class InputPlanningPaused(TranscodeError):
    """The operator paused planning after an unreadable input was found."""


def run_captured_text(command: Sequence[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run a tool whose redirected output is UTF-8, regardless of Windows locale.

    Spawns via Popen so the child PID joins the app-wide process tracker: a
    stop-all can kill even an in-flight ffprobe during planning.
    """
    process = subprocess.Popen(
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=windows_creation_flags(),
    )
    _track_process(process.pid)
    try:
        stdout, stderr = process.communicate() if timeout is None else process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    return subprocess.CompletedProcess(list(command), process.returncode, stdout, stderr)


@dataclass(frozen=True)
class GpuCapability:
    index: int
    name: str
    encoder_engines: int
    encode: frozenset[str]
    decode: frozenset[str]
    uuid: str | None = None
    backend: str = "nvenc"

    def can_encode(self, codec: str) -> bool:
        return normalize_codec(codec) in self.encode

    def can_decode(self, codec: str) -> bool:
        return normalize_codec(codec) in self.decode

    @property
    def backend_name(self) -> str:
        return {"nvenc": "NVENC", "amf": "AMF", "qsv": "Quick Sync", "cpu": "CPU"}[self.backend]

    @property
    def validation_name(self) -> str:
        if self.backend == "nvenc":
            return f"GPU {self.index} / NVDEC"
        return {"amf": "AMD / D3D11VA", "qsv": "Intel / D3D11VA", "cpu": "CPU"}[self.backend]


@dataclass(frozen=True)
class VideoInfo:
    codec: str
    width: int
    height: int
    fps: float | None
    bitrate: int | None = None
    duration: float | None = None
    frame_count: int | None = None


@dataclass(frozen=True)
class VideoTask:
    source: Path
    output: Path
    info: VideoInfo
    skip_reason: str | None = None
    overwrite_existing: bool = False
    replacement_reason: str | None = None
    clip_start: float | None = None
    clip_duration: float | None = None
    source_duration: float | None = None
    display_name: str | None = None
    external_id: str | None = None

    @property
    def is_clip(self) -> bool:
        return self.clip_start is not None or self.clip_duration is not None

    @property
    def label(self) -> str:
        return self.display_name or self.source.name


@dataclass(frozen=True)
class FileTimestamps:
    """Filesystem timestamps captured before FFmpeg creates the output file."""

    accessed_ns: int
    modified_ns: int
    created_ns: int | None


@dataclass
class EncoderSlot:
    gpu: GpuCapability
    engine: int
    tasks: list[VideoTask] = field(default_factory=list)
    cpu_ids: tuple[int, ...] = ()
    slot_id: int = -1
    codec: str | None = None


@dataclass(frozen=True)
class EncodeSettings:
    codec: str
    maxrate: int | None
    bufsize: int | None
    fps_text: str | None
    fps_value: float | None
    resolution: tuple[int, int] | None
    cq: float
    preset: str
    lookahead: int
    multipass: str
    overwrite: bool
    copy_subtitles: bool
    prefer_smaller_output: bool = True
    non_strict_validation: bool = False
    parallel_single_video: bool = True
    parallel_threshold_minutes: int = DEFAULT_PARALLEL_MINUTES


class ProcessController:
    """Own all active FFmpeg processes so one cancellation stops the whole batch."""

    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._processes: dict[int, subprocess.Popen[str]] = {}
        self._process_tasks: dict[int, str] = {}
        self._cancelled_tasks: set[str] = set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def register(
        self,
        process: subprocess.Popen[str],
        task_key: str | None = None,
    ) -> None:
        with self._lock:
            self._processes[process.pid] = process
            if task_key is not None:
                self._process_tasks[process.pid] = task_key
            already_cancelled = self.cancel_event.is_set() or (
                task_key is not None and task_key in self._cancelled_tasks
            )
        if already_cancelled:
            self._force_stop(process)

    def unregister(self, process: subprocess.Popen[str]) -> None:
        with self._lock:
            self._processes.pop(process.pid, None)
            self._process_tasks.pop(process.pid, None)

    def task_cancelled(self, task_key: str) -> bool:
        with self._lock:
            return task_key in self._cancelled_tasks

    def cancel_task(self, task_key: str, grace_seconds: float = 1.0) -> None:
        """Cancel one queued or active task without stopping the rest of the batch."""

        with self._lock:
            self._cancelled_tasks.add(task_key)
            processes = [
                process
                for pid, process in self._processes.items()
                if self._process_tasks.get(pid) == task_key
            ]
        try:
            for process in processes:
                try:
                    self._request_stop(process)
                except Exception:
                    say(f"[进程] 请求停止 PID {process.pid} 失败，等待强制清扫")
            deadline = time.monotonic() + max(0.0, grace_seconds)
            while time.monotonic() < deadline and any(
                process.poll() is None for process in processes
            ):
                time.sleep(0.05)
        finally:
            # The force sweep must run even if a stop request raised, or the
            # task would keep encoding forever.
            for process in processes:
                if process.poll() is None:
                    self._force_stop(process)

    def active_count(self) -> int:
        with self._lock:
            return sum(process.poll() is None for process in self._processes.values())

    def cancel(self, grace_seconds: float = 1.0) -> None:
        self.cancel_event.set()
        try:
            with self._lock:
                processes = list(self._processes.values())
            for process in processes:
                try:
                    self._request_stop(process)
                except Exception:
                    say(f"[进程] 请求停止 PID {process.pid} 失败，等待强制清扫")
            deadline = time.monotonic() + max(0.0, grace_seconds)
            while time.monotonic() < deadline and any(
                process.poll() is None for process in processes
            ):
                time.sleep(0.05)
        finally:
            # Second sweep: force-stop anything still alive, including
            # processes registered while the grace window was running.  Must
            # run even when a stop request raised (a console-less Windows GUI
            # used to abort here and leave one encoder running forever).
            with self._lock:
                processes = list(self._processes.values())
            for process in processes:
                if process.poll() is None:
                    self._force_stop(process)

    def force_stop_all(self) -> None:
        """Force-stop every registered process (used after a full cancel)."""
        with self._lock:
            processes = list(self._processes.values())
        for process in processes:
            if process.poll() is None:
                self._force_stop(process)

    @staticmethod
    def _request_stop(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            # CTRL_BREAK via GenerateConsoleCtrlEvent never reaches the
            # CREATE_NO_WINDOW children this app spawns: it is silently
            # ignored when called from a console, and it raises SystemError
            # (WinError 6, invalid handle) when the caller has no console at
            # all - which aborted the whole cancel loop before.  A hard
            # terminate is the only reliable stop, and cancelled outputs are
            # removed afterwards, so a graceful flush buys nothing.
            try:
                process.terminate()
            except (OSError, ProcessLookupError):
                pass
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            try:
                process.terminate()
            except (OSError, ProcessLookupError):
                pass

    @staticmethod
    def _force_stop(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        say(f"[进程] 强制终止 PID {process.pid}")
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                    creationflags=windows_creation_flags(),
                )
                # taskkill may be unavailable or denied in restricted shells. Popen.kill
                # is the final guaranteed fallback for the actual FFmpeg process.
                if process.poll() is None:
                    process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass


def say(message: str) -> None:
    with PRINT_LOCK:
        if OUTPUT_CALLBACK is not None:
            OUTPUT_CALLBACK(message)
        elif sys.stdout is not None:
            print(message, flush=True)


def set_output_callback(callback) -> None:
    """Route status lines to a GUI-safe callback; pass None to restore stdout."""
    global OUTPUT_CALLBACK
    OUTPUT_CALLBACK = callback


def set_event_callback(callback) -> None:
    """Route structured lifecycle/progress events to the GUI."""
    global EVENT_CALLBACK
    EVENT_CALLBACK = callback


def set_unreadable_input_callback(callback) -> None:
    """Install the GUI-only synchronous decision bridge for bad source files."""
    global UNREADABLE_INPUT_CALLBACK
    UNREADABLE_INPUT_CALLBACK = callback


def emit_event(event_type: str, **payload: object) -> None:
    if EVENT_CALLBACK is None:
        return
    try:
        EVENT_CALLBACK(event_type, payload)
    except Exception:
        # A presentation callback must never break an encode.
        pass


def request_unreadable_input_decision(
    path: Path,
    error: str,
    controller: ProcessController | None = None,
) -> str:
    """Block planning until the GUI chooses pause or skip.

    The callback is deliberately separate from ordinary event delivery so test
    collectors and CLI runs can never block waiting for a response they cannot
    provide.
    """
    callback = UNREADABLE_INPUT_CALLBACK
    if callback is None:
        raise TranscodeError(error)
    decision = str(callback(path, error, controller) or "pause").casefold()
    return "skip" if decision == "skip" else "pause"


def warn(message: str) -> None:
    say(f"[警告] {message}")


def normalize_codec(codec: str) -> str:
    value = codec.strip().lower()
    return CODEC_ALIASES.get(value, value)


def parse_support(value: object, field_name: str) -> frozenset[str]:
    if isinstance(value, list):
        if not all(isinstance(item, str) for item in value):
            raise TranscodeError(f"{field_name} 列表中只能包含字符串")
        return frozenset(normalize_codec(item) for item in value)
    if isinstance(value, dict):
        return frozenset(
            normalize_codec(str(codec)) for codec, supported in value.items() if supported
        )
    raise TranscodeError(f"{field_name} 必须是编解码器列表或布尔值字典")


def load_gpu_config(path: Path) -> list[GpuCapability]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise TranscodeError(f"找不到 GPU 配置：{path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscodeError(f"无法读取 GPU 配置 {path}：{exc}") from exc

    entries = raw.get("gpus") if isinstance(raw, dict) else None
    if not isinstance(entries, list) or not entries:
        raise TranscodeError("GPU 配置必须包含非空的 gpus 数组")

    result: list[GpuCapability] = []
    seen_indices: set[int] = set()
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise TranscodeError(f"gpus 第 {number} 项不是对象")
        try:
            index = int(entry["index"])
            name = str(entry["name"])
            engines = int(entry["encoder_engines"])
            encode = parse_support(entry["encode"], f"gpus[{number}].encode")
            decode = parse_support(entry["decode"], f"gpus[{number}].decode")
            backend = entry.get("backend", "nvenc")
            if backend not in ("nvenc", "amf", "qsv"):
                raise ValueError(f"未知 GPU 后端：{backend}")
        except KeyError as exc:
            raise TranscodeError(f"gpus 第 {number} 项缺少字段：{exc.args[0]}") from exc
        except (TypeError, ValueError) as exc:
            raise TranscodeError(f"gpus 第 {number} 项字段类型错误：{exc}") from exc
        if index < 0 or index in seen_indices:
            raise TranscodeError(f"GPU index 必须为不重复的非负整数：{index}")
        if engines < 0:
            raise TranscodeError(f"GPU {index} 的 encoder_engines 不能为负数")
        if engines == 0 and encode:
            raise TranscodeError(f"GPU {index} 声明支持编码，但 encoder_engines 为 0")
        if not encode.issubset({"hevc", "av1"}):
            invalid = ", ".join(sorted(encode - {"hevc", "av1"}))
            raise TranscodeError(f"GPU {index} 配置了不支持的输出编码：{invalid}")
        seen_indices.add(index)
        result.append(
            GpuCapability(
                index=index,
                name=name,
                encoder_engines=engines,
                encode=encode,
                decode=decode,
                uuid=str(entry["uuid"]) if entry.get("uuid") else None,
                backend=backend,
            )
        )
    return result


def detect_nvidia_gpus(executable: str) -> dict[int, tuple[str, str]]:
    command = [
        executable,
        "--query-gpu=index,name,uuid",
        "--format=csv,noheader,nounits",
    ]
    try:
        completed = run_captured_text(command)
    except OSError as exc:
        raise TranscodeError(f"无法运行 nvidia-smi：{exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise TranscodeError(f"nvidia-smi 执行失败：{detail}")

    detected: dict[int, tuple[str, str]] = {}
    for row in csv.reader(completed.stdout.splitlines(), skipinitialspace=True):
        if len(row) < 3:
            continue
        try:
            detected[int(row[0].strip())] = (row[1].strip(), row[2].strip())
        except ValueError:
            continue
    if not detected:
        raise TranscodeError("nvidia-smi 没有返回任何 NVIDIA GPU")
    return detected


def validate_configured_gpus(
    configured: Sequence[GpuCapability],
    detected: dict[int, tuple[str, str]],
    selected_indices: set[int] | None,
) -> list[GpuCapability]:
    def normalized_name(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", value.casefold()).removeprefix("nvidia")

    usable: list[GpuCapability] = []
    for actual_index, (actual_name, actual_uuid) in sorted(detected.items()):
        if selected_indices is not None and actual_index not in selected_indices:
            continue
        uuid_matches = [
            gpu for gpu in configured
            if gpu.uuid and gpu.uuid.casefold() == actual_uuid.casefold()
        ]
        name_matches = [
            gpu for gpu in configured
            if normalized_name(gpu.name) == normalized_name(actual_name)
        ]
        matches = uuid_matches or name_matches
        if not matches:
            # Permit a unique shortened/custom name without confusing e.g. 4080 and 4080 SUPER.
            actual_normalized = normalized_name(actual_name)
            partial = [
                gpu for gpu in configured
                if normalized_name(gpu.name) in actual_normalized
                or actual_normalized in normalized_name(gpu.name)
            ]
            matches = partial if len(partial) == 1 else []
        if not matches and configured:
            actual_normalized = normalized_name(actual_name)
            actual_models = set(re.findall(r"\d{3,4}", actual_normalized))
            ranked: list[tuple[float, GpuCapability]] = []
            for gpu in configured:
                candidate = normalized_name(gpu.name)
                candidate_models = set(re.findall(r"\d{3,4}", candidate))
                model_bonus = 0.35 if actual_models and actual_models == candidate_models else 0.0
                score = SequenceMatcher(None, actual_normalized, candidate).ratio() + model_bonus
                ranked.append((score, gpu))
            ranked.sort(key=lambda item: item[0], reverse=True)
            if ranked and ranked[0][0] >= 0.72:
                matches = [ranked[0][1]]
                warn(
                    f"实际 GPU {actual_index}（{actual_name}）未精确收录，"
                    f"暂按最相近型号“{ranked[0][1].name}”尝试"
                )
        if not matches:
            warn(
                f"实际 GPU {actual_index}（{actual_name}）在能力字典中无相近型号，"
                "将先尝试 GPU；硬件解码失败时自动降级为 CPU 解码"
            )
            usable.append(
                GpuCapability(
                    index=actual_index,
                    name=actual_name,
                    encoder_engines=1,
                    encode=frozenset({"hevc", "av1"}),
                    decode=frozenset({
                        "h264", "hevc", "av1", "vp8", "vp9", "mpeg1", "mpeg2", "vc1"
                    }),
                    uuid=actual_uuid,
                )
            )
            continue
        if len(matches) > 1:
            raise TranscodeError(f"GPU 型号“{actual_name}”在能力字典中重复")
        capability = matches[0]
        usable.append(
            GpuCapability(
                index=actual_index,
                name=actual_name,
                encoder_engines=capability.encoder_engines,
                encode=capability.encode,
                decode=capability.decode,
                uuid=actual_uuid,
            )
        )
    if selected_indices is not None:
        missing = selected_indices - {gpu.index for gpu in usable}
        if missing:
            raise TranscodeError(f"指定的 GPU 不可用或不在配置中：{sorted(missing)}")
    if not usable:
        actual_names = ", ".join(f"{index}:{name}" for index, (name, _) in detected.items())
        raise TranscodeError(f"GPU 能力字典与当前检测结果没有可用交集；实际设备：{actual_names}")
    return usable


_BITRATE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)\s*(?:[bB](?:it)?(?:/s|ps)?)?\s*$")


def parse_bitrate(text: str) -> int:
    match = _BITRATE_RE.match(text)
    if not match:
        raise argparse.ArgumentTypeError(f"无效码率“{text}”，示例：8000k、8M、0.02G")
    number = float(match.group(1))
    multiplier = {"": 1, "k": 1_000, "m": 1_000_000, "g": 1_000_000_000}[match.group(2).lower()]
    value = int(round(number * multiplier))
    if value <= 0:
        raise argparse.ArgumentTypeError("码率必须大于 0")
    return value


def format_bitrate(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.3g}M"
    if value >= 1_000:
        return f"{value / 1_000:.3g}k"
    return str(value)


def parse_resolution(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", text)
    if not match:
        raise argparse.ArgumentTypeError("分辨率格式应为 宽x高，例如 1920x1080")
    width, height = int(match.group(1)), int(match.group(2))
    if width < 2 or height < 2 or width % 2 or height % 2:
        raise argparse.ArgumentTypeError("NVENC 4:2:0 输出要求宽高为不小于 2 的偶数")
    return width, height


def parse_fps(text: str) -> tuple[str, float]:
    value = text.strip()
    try:
        if "/" in value:
            numerator_text, denominator_text = value.split("/", 1)
            numerator, denominator = float(numerator_text), float(denominator_text)
            fps = numerator / denominator
        else:
            fps = float(value)
    except (ValueError, ZeroDivisionError) as exc:
        raise argparse.ArgumentTypeError("帧率应为数字或分数，例如 30、59.94、60000/1001") from exc
    if not math.isfinite(fps) or fps <= 0 or fps > 1000:
        raise argparse.ArgumentTypeError("帧率必须在 0 到 1000 之间")
    return value, fps


def ratio_to_float(value: str | None) -> float | None:
    if not value or value in {"0/0", "N/A"}:
        return None
    try:
        numerator, denominator = value.split("/", 1)
        result = float(numerator) / float(denominator)
    except (ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def probe_video(path: Path, ffprobe: str) -> VideoInfo:
    command = [
        ffprobe,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries",
        "stream=codec_name,width,height,avg_frame_rate,r_frame_rate,bit_rate,duration,nb_frames:format=bit_rate,duration,size",
        "-of", "json",
        str(path),
    ]
    try:
        completed = run_captured_text(command)
    except OSError as exc:
        raise TranscodeError(f"无法运行 ffprobe：{exc}") from exc
    if completed.returncode != 0:
        raise TranscodeError(f"ffprobe 无法读取 {path}：{completed.stderr.strip()}")
    try:
        probe_data = json.loads(completed.stdout)
        streams = probe_data.get("streams", [])
        stream = streams[0]
        codec = normalize_codec(stream["codec_name"])
        width, height = int(stream["width"]), int(stream["height"])
    except (json.JSONDecodeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise TranscodeError(f"{path} 中没有可用的主视频流") from exc
    fps = ratio_to_float(stream.get("avg_frame_rate")) or ratio_to_float(stream.get("r_frame_rate"))
    bitrate: int | None = None
    try:
        stream_bitrate = int(stream.get("bit_rate", 0))
        bitrate = stream_bitrate if stream_bitrate > 0 else None
    except (TypeError, ValueError):
        pass
    if bitrate is None:
        format_info = probe_data.get("format", {})
        try:
            container_bitrate = int(format_info.get("bit_rate", 0))
            bitrate = container_bitrate if container_bitrate > 0 else None
        except (TypeError, ValueError):
            pass
        if bitrate is None:
            try:
                duration = float(format_info["duration"])
                size = int(format_info["size"])
                if duration > 0 and size > 0:
                    bitrate = int(round(size * 8 / duration))
            except (KeyError, TypeError, ValueError, ZeroDivisionError):
                pass
    duration: float | None = None
    for raw_duration in (stream.get("duration"), probe_data.get("format", {}).get("duration")):
        try:
            parsed_duration = float(raw_duration)
            if math.isfinite(parsed_duration) and parsed_duration > 0:
                duration = parsed_duration
                break
        except (TypeError, ValueError):
            continue
    frame_count: int | None = None
    try:
        parsed_frames = int(stream.get("nb_frames", 0))
        frame_count = parsed_frames if parsed_frames > 0 else None
    except (TypeError, ValueError):
        pass
    if frame_count is None and duration and fps:
        frame_count = max(1, round(duration * fps))
    return VideoInfo(
        codec=codec,
        width=width,
        height=height,
        fps=fps,
        bitrate=bitrate,
        duration=duration,
        frame_count=frame_count,
    )


def expand_inputs(values: Sequence[str], recursive: bool) -> list[Path]:
    result: list[Path] = []
    seen: set[Path] = set()
    for raw in values:
        path = Path(raw).expanduser().resolve()
        candidates: Iterable[Path]
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.glob("*")
            candidates = (item for item in iterator if item.is_file() and item.suffix.lower() in VIDEO_EXTENSIONS)
        elif path.is_file():
            candidates = [path]
        else:
            raise TranscodeError(f"输入不存在：{path}")
        for candidate in sorted(candidates):
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                result.append(resolved)
    if not result:
        raise TranscodeError("没有找到视频输入")
    return result


def _version_tuple(value: object) -> tuple[int, int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(value or ""))
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())  # type: ignore[return-value]


def load_hlm_document(path: str | Path) -> dict:
    """Load and validate the normalized FlashCut-to-CodecFoundry contract."""

    manifest = Path(path).expanduser().resolve()
    try:
        document = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise TranscodeError(f"HLM 文件不存在：{manifest}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise TranscodeError(f"无法读取 HLM 文件 {manifest}：{exc}") from exc
    if not isinstance(document, dict) or document.get("format") != HLM_FORMAT:
        raise TranscodeError("HLM 格式标识无效")
    try:
        format_version = int(document.get("format_version", 0))
    except (TypeError, ValueError) as exc:
        raise TranscodeError("HLM format_version 必须是整数") from exc
    if format_version != SUPPORTED_HLM_VERSION:
        raise TranscodeError(
            f"不支持 HLM v{format_version}，当前 CodecFoundry 仅支持 v{SUPPORTED_HLM_VERSION}"
        )
    source = document.get("source")
    highlights = document.get("highlights")
    processing = document.get("processing")
    if not isinstance(source, dict) or not str(source.get("path") or "").strip():
        raise TranscodeError("HLM 缺少 source.path 原片路径")
    if not isinstance(highlights, list) or not all(isinstance(item, dict) for item in highlights):
        raise TranscodeError("HLM highlights 必须是完整的对象数组")
    if not isinstance(processing, dict):
        raise TranscodeError("HLM 缺少 CodecFoundry processing 信息")
    processor = processing.get("processor")
    if not isinstance(processor, dict) or processor.get("name") != "CodecFoundry":
        raise TranscodeError("HLM processing.processor 不是 CodecFoundry")
    minimum = _version_tuple(processor.get("minimum_version"))
    current = _version_tuple(CODECFOUNDRY_VERSION)
    if minimum is None:
        raise TranscodeError("HLM processing.processor.minimum_version 无效")
    if minimum and current and current < minimum:
        raise TranscodeError(
            f"此 HLM 要求 CodecFoundry >= {processor['minimum_version']}，当前为 {CODECFOUNDRY_VERSION}"
        )
    jobs = processing.get("jobs")
    if not isinstance(jobs, list) or not jobs or not all(isinstance(item, dict) for item in jobs):
        raise TranscodeError("HLM processing.jobs 必须是非空任务数组")
    if processing.get("source_mode") != "original":
        raise TranscodeError("HLM source_mode 必须为 original")
    highlight_ids = [str(item.get("id") or "") for item in highlights]
    if any(not item for item in highlight_ids) or len(set(highlight_ids)) != len(highlight_ids):
        raise TranscodeError("HLM highlights 的 id 必须存在且唯一")
    known_highlights = set(highlight_ids)
    seen_jobs: set[str] = set()
    for job in jobs:
        job_id = str(job.get("id") or "").strip()
        if not job_id or job_id in seen_jobs:
            raise TranscodeError(f"HLM 任务 id 缺失或重复：{job_id or '(空)'}")
        seen_jobs.add(job_id)
        linked = job.get("highlight_ids")
        if not isinstance(linked, list) or not linked:
            raise TranscodeError(f"HLM 任务 {job_id} 缺少 highlight_ids")
        missing = {str(item) for item in linked} - known_highlights
        if missing:
            raise TranscodeError(
                f"HLM 任务 {job_id} 引用了不存在的 HL：{', '.join(sorted(missing))}"
            )
        try:
            start = float(job["start"])
            end = float(job["end"])
            duration = float(job["duration"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TranscodeError(f"HLM 任务 {job_id} 的时间字段无效") from exc
        if (
            not all(math.isfinite(value) for value in (start, end, duration))
            or start < 0
            or end <= start
            or abs(duration - (end - start)) > 0.001
        ):
            raise TranscodeError(f"HLM 任务 {job_id} 的 start/end/duration 不一致")
        output_stem = str(job.get("output_stem") or "").strip(" .")
        if (
            not output_stem
            or Path(output_stem).name != output_stem
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', output_stem)
        ):
            raise TranscodeError(f"HLM 任务 {job_id} 的 output_stem 不是安全文件名")
    hlm_processing_defaults(document, manifest)
    return document


def hlm_source_path(document: dict, manifest_path: str | Path) -> Path:
    raw_path = Path(str(document["source"]["path"])).expanduser()
    if not raw_path.is_absolute():
        raw_path = Path(manifest_path).expanduser().resolve().parent / raw_path
    source = raw_path.resolve()
    if not source.is_file() or source.suffix.lower() not in VIDEO_EXTENSIONS:
        raise TranscodeError(f"HLM 原片不存在或不是支持的视频：{source}")
    try:
        expected_size = int(document["source"].get("size", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise TranscodeError("HLM source.size 必须是整数") from exc
    if expected_size and source.stat().st_size != expected_size:
        raise TranscodeError(
            f"HLM 原片尺寸不匹配：记录 {expected_size} 字节，实际 {source.stat().st_size} 字节"
        )
    return source


def hlm_processing_defaults(document: dict, manifest_path: str | Path) -> dict[str, object]:
    processing = document["processing"]
    encoding = processing.get("encoding") if isinstance(processing.get("encoding"), dict) else {}
    output = processing.get("output") if isinstance(processing.get("output"), dict) else {}
    raw_directory = str(output.get("directory") or "").strip()
    output_dir: Path | None = None
    if raw_directory:
        output_dir = Path(raw_directory).expanduser()
        if not output_dir.is_absolute():
            output_dir = Path(manifest_path).expanduser().resolve().parent / output_dir
        output_dir = output_dir.resolve()
    codec = normalize_codec(str(encoding.get("codec") or "hevc"))
    container = str(encoding.get("container") or "mp4").lower()
    if codec not in {"hevc", "av1"}:
        raise TranscodeError(f"HLM 指定了不支持的输出编码：{codec}")
    if container not in {"mp4", "mkv"}:
        raise TranscodeError(f"HLM 指定了不支持的输出容器：{container}")
    return {
        "codec": codec,
        "container": container,
        "copy_subtitles": bool(encoding.get("copy_subtitles", False)),
        "output_dir": output_dir,
        "overwrite": bool(output.get("overwrite", False)),
    }


def output_for(source: Path, output_dir: Path | None, codec: str, container: str) -> Path:
    del codec  # The codec is intentionally no longer part of the output filename.
    directory = output_dir if output_dir is not None else source.parent
    output = (directory / f"{source.stem}.{container}").resolve()
    if output == source.resolve():
        output = (directory / "compressed" / source.name).resolve()
    return output


def duration_match(
    source_duration: float | None,
    output_duration: float | None,
    source_fps: float | None = None,
) -> tuple[bool, str]:
    if source_duration is None or output_duration is None:
        return False, "无法取得源文件或输出文件时长"
    frame_tolerance = 2.0 / source_fps if source_fps and source_fps > 0 else 0.0
    tolerance = max(
        0.1,
        frame_tolerance,
        min(0.5, source_duration * 0.0001),
    )
    difference = abs(source_duration - output_duration)
    if difference > tolerance:
        return (
            False,
            f"时长不一致（源 {source_duration:.3f}s，输出 {output_duration:.3f}s，"
            f"差 {difference:.3f}s）",
        )
    return True, f"时长一致（差 {difference:.3f}s）"


def build_validation_decode_command(
    output: Path,
    ffmpeg: str,
    gpu_index: int,
    gpu: GpuCapability | None = None,
) -> list[str]:
    """Decode the full stream using the selected device, or the explicit CPU path."""
    if gpu is None:
        decode_args = ["-hwaccel", "cuda", "-hwaccel_device", str(gpu_index),
                       "-hwaccel_output_format", "cuda"]
    elif gpu.backend in ("amf", "qsv"):
        decode_args = d3d11_device_args(gpu) + [
            "-hwaccel", "d3d11va", "-hwaccel_device", "cf_d3d",
            "-hwaccel_output_format", "d3d11",
        ]
    else:
        decode_args = []
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", *decode_args,
        "-i",
        str(output),
        "-map",
        "0:v:0",
        "-f",
        "null",
        os.devnull,
    ]


def run_validation_decode(
    command: Sequence[str],
    controller: ProcessController | None,
    task_key: str | None = None,
) -> tuple[int | None, str]:
    process: subprocess.Popen[str] | None = None
    try:
        popen_options: dict[str, object] = {}
        if os.name == "nt":
            popen_options["creationflags"] = windows_creation_flags(
                new_process_group=True
            )
        else:
            popen_options["start_new_session"] = True
        process = subprocess.Popen(
            list(command),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_options,
        )
        _track_process(process.pid)
        say(f"[进程] 启动校验解码 PID {process.pid}")
        if controller is not None:
            if task_key is None:
                controller.register(process)
            else:
                controller.register(process, task_key)
        _, stderr_text = process.communicate()
        return process.returncode, stderr_text or ""
    except OSError as exc:
        return None, str(exc)
    finally:
        if process is not None and controller is not None:
            controller.unregister(process)


def validate_existing_output(
    output: Path,
    source_info: VideoInfo,
    ffprobe: str,
    ffmpeg: str,
    expected_codec: str,
    expected_resolution: tuple[int, int] | None = None,
    expected_fps: float | None = None,
    controller: ProcessController | None = None,
    source: Path | None = None,
    validation_gpus: Sequence[GpuCapability] = (),
    task_key: str | None = None,
) -> tuple[bool, str]:
    try:
        usable_file = output.is_file() and output.stat().st_size > 0
    except OSError as exc:
        return False, f"无法读取输出文件属性：{exc}"
    if not usable_file:
        return False, "输出为空或不是普通文件"
    try:
        output_info = probe_video(output, ffprobe)
    except TranscodeError as exc:
        return False, f"FFprobe 检查失败：{exc}"
    source_copy = False
    if (
        source is not None
        and expected_resolution is None
        and expected_fps is None
        and source.suffix.casefold() == output.suffix.casefold()
        and normalize_codec(output_info.codec) == normalize_codec(source_info.codec)
    ):
        try:
            source_copy = source.is_file() and source.stat().st_size == output.stat().st_size
        except OSError:
            source_copy = False
    if (
        normalize_codec(output_info.codec) != normalize_codec(expected_codec)
        and not source_copy
    ):
        return (
            False,
            f"编码格式不一致（期望 {expected_codec.upper()}，"
            f"现有 {output_info.codec.upper()}）",
        )
    target_width, target_height = expected_resolution or (
        source_info.width,
        source_info.height,
    )
    if (output_info.width, output_info.height) != (target_width, target_height):
        return (
            False,
            f"分辨率不一致（期望 {target_width}x{target_height}，"
            f"现有 {output_info.width}x{output_info.height}）",
        )
    target_fps = expected_fps or source_info.fps
    if target_fps and (
        output_info.fps is None
        or abs(output_info.fps - target_fps) > max(0.01, target_fps * 0.001)
    ):
        existing_fps = f"{output_info.fps:g}" if output_info.fps else "未知"
        return (
            False,
            f"帧率不一致（期望 {target_fps:g}，现有 {existing_fps}）",
        )
    same_duration, duration_detail = duration_match(
        source_info.duration, output_info.duration, source_info.fps
    )
    if not same_duration:
        return False, duration_detail

    attempts = []
    seen_gpu_indexes: set[int] = set()
    for gpu in validation_gpus:
        if gpu.index in seen_gpu_indexes or not (gpu.backend == "cpu" or gpu.can_decode(output_info.codec)):
            continue
        seen_gpu_indexes.add(gpu.index)
        attempts.append(gpu)
    if not attempts:
        return (
            False,
            f"没有可用于 {output_info.codec.upper()} 完整解码校验的设备",
        )
    last_error = ""
    for gpu in attempts:
        decode_label = gpu.validation_name
        command = (build_validation_decode_command(output, ffmpeg, gpu.index)
                   if gpu.backend == "nvenc"
                   else build_validation_decode_command(output, ffmpeg, gpu.index, gpu))
        if task_key is None:
            return_code, stderr_text = run_validation_decode(command, controller)
        else:
            return_code, stderr_text = run_validation_decode(
                command, controller, task_key
            )
        if return_code is None:
            return False, f"无法运行完整解码检查：{stderr_text}"
        if controller is not None and (
            controller.cancelled
            or (task_key is not None and controller.task_cancelled(task_key))
        ):
            return False, "有效性检查已取消"
        if return_code == 0:
            copy_detail = "；已保留原文件副本" if source_copy else ""
            return True, f"{decode_label} 可完整解码视频流；{duration_detail}{copy_detail}"
        last_error = error_tail(stderr_text) or "FFmpeg 解码失败"
        if len(attempts) > 1:
            warn(
                f"{output.name}：{decode_label} 完整解码校验失败，正在尝试其他设备"
            )
    devices = "所有可用设备" if any(gpu.backend == "cpu" for gpu in attempts) else "所有可用 GPU"
    return False, f"{devices}均无法完整解码视频流：{last_error}"


def describe_validation_difference(
    task: VideoTask, settings: EncodeSettings, ffprobe: str, reason: str
) -> str:
    """Show every metadata difference even when validation stopped at the first."""
    width, height = settings.resolution or (task.info.width, task.info.height)
    fps = settings.fps_value or task.info.fps
    lines = [f"校验失败原因：{reason}", "", "项目：期望 → 实际"]
    try:
        actual = probe_video(task.output, ffprobe)
    except (TranscodeError, OSError) as exc:
        lines.append(f"无法读取输出视频信息：{exc}")
    else:
        def frame_rate(value):
            return f"{value:g} fps" if value else "未知"

        def duration(value):
            return f"{value:.3f} 秒" if value is not None else "未知"

        lines.extend([
            f"编码格式：{settings.codec.upper()} → {actual.codec.upper()}",
            f"分辨率：{width}x{height} → {actual.width}x{actual.height}",
            f"帧率：{frame_rate(fps)} → {frame_rate(actual.fps)}",
            f"时长：{duration(task.info.duration)} → {duration(actual.duration)}",
        ])
    return "\n".join(lines)


def request_output_retention(
    task: VideoTask, settings: EncodeSettings, ffprobe: str,
    reason: str, controller: ProcessController,
) -> bool:
    """Wait for the GUI decision without preventing stop/pause/exit."""
    if EVENT_CALLBACK is None:
        return False
    response: queue.Queue[str] = queue.Queue(maxsize=1)
    task_key = str(task.output)
    emit_event(
        "validation_review", source=str(task.source), output=task_key,
        difference=describe_validation_difference(task, settings, ffprobe, reason),
        response_queue=response, controller=controller,
    )
    while not controller.cancelled and not controller.task_cancelled(task_key):
        if EVENT_CALLBACK is None:
            return False
        try:
            return response.get(timeout=0.25) == "keep"
        except queue.Empty:
            continue
    return False


def make_tasks(
    inputs: Sequence[Path],
    output_dir: Path | None,
    codec: str,
    container: str,
    ffprobe: str,
    ffmpeg: str,
    overwrite: bool,
    controller: ProcessController | None = None,
    expected_resolution: tuple[int, int] | None = None,
    expected_fps: float | None = None,
    validation_gpus: Sequence[GpuCapability] = (),
) -> list[VideoTask]:
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
    tasks: list[VideoTask] = []
    outputs: set[Path] = set()
    input_count = len(inputs)
    for source_index, source in enumerate(inputs):
        emit_event(
            "probe_progress",
            progress=source_index / input_count if input_count else 0.0,
            current=source_index + 1,
            total=input_count,
            filename=source.name,
            stage="正在探测源视频",
        )
        output = output_for(source, output_dir, codec, container)
        if output in outputs:
            raise TranscodeError(f"多个输入会生成同一个输出：{output}")
        outputs.add(output)
        try:
            info = probe_video(source, ffprobe)
        except TranscodeError as exc:
            detail = str(exc)
            decision = request_unreadable_input_decision(source, detail, controller)
            if decision == "pause":
                raise InputPlanningPaused(
                    f"已暂停：源视频无法读取：{source}"
                ) from exc
            skip_reason = f"源视频无法读取，已按用户选择跳过：{detail}"
            warn(f"[跳过] {source.name}：{skip_reason}")
            tasks.append(
                VideoTask(
                    source=source,
                    output=output,
                    info=VideoInfo("unknown", 0, 0, None),
                    skip_reason=skip_reason,
                )
            )
            emit_event(
                "probe_progress",
                progress=(source_index + 1) / input_count if input_count else 1.0,
                current=source_index + 1,
                total=input_count,
                filename=source.name,
                stage="源视频损坏 / 不可读，已跳过",
            )
            continue
        output.parent.mkdir(parents=True, exist_ok=True)
        skip_reason: str | None = None
        overwrite_existing = False
        replacement_reason: str | None = None
        if output.exists() and not overwrite:
            validation_gpu = next(
                (gpu for gpu in validation_gpus if gpu.backend == "cpu" or gpu.can_decode(codec)), None
            )
            validation_mode = (
                validation_gpu.validation_name
                if validation_gpu is not None
                else "无可用 GPU"
            )
            emit_event(
                "probe_progress",
                progress=(source_index + 0.5) / input_count if input_count else 0.0,
                current=source_index + 1,
                total=input_count,
                filename=source.name,
                stage=f"正在校验已有输出（{validation_mode} 解码）",
            )
            valid, validation_detail = validate_existing_output(
                output,
                info,
                ffprobe,
                ffmpeg,
                codec,
                expected_resolution,
                expected_fps,
                controller,
                source,
                validation_gpus,
            )
            if valid:
                skip_reason = f"已有输出有效；{validation_detail}"
            else:
                overwrite_existing = True
                replacement_reason = validation_detail
        tasks.append(
            VideoTask(
                source=source,
                output=output,
                info=info,
                skip_reason=skip_reason,
                overwrite_existing=overwrite_existing,
                replacement_reason=replacement_reason,
            )
        )
        emit_event(
            "probe_progress",
            progress=(source_index + 1) / input_count if input_count else 1.0,
            current=source_index + 1,
            total=input_count,
            filename=source.name,
            stage="探测完成",
        )
    return tasks


def make_hlm_tasks(
    document: dict,
    manifest_path: str | Path,
    output_dir: Path | None,
    codec: str,
    container: str,
    ffprobe: str,
    ffmpeg: str,
    overwrite: bool,
    controller: ProcessController | None = None,
    expected_resolution: tuple[int, int] | None = None,
    expected_fps: float | None = None,
    validation_gpus: Sequence[GpuCapability] = (),
    selected_job_ids: Sequence[str] = (),
) -> list[VideoTask]:
    """Create one precise source-video encode task for every selected HLM job."""

    source = hlm_source_path(document, manifest_path)
    source_info = probe_video(source, ffprobe)
    processing = document["processing"]
    all_jobs = processing["jobs"]
    selected = {str(item) for item in selected_job_ids}
    known_job_ids = {str(job.get("id") or "") for job in all_jobs}
    unknown = selected - known_job_ids
    if unknown:
        raise TranscodeError(f"HLM 中不存在任务：{', '.join(sorted(unknown))}")
    jobs = [job for job in all_jobs if not selected or str(job.get("id") or "") in selected]
    if not jobs:
        raise TranscodeError("没有选中的 HLM 任务")

    highlight_ids = {
        str(item.get("id")) for item in document["highlights"] if item.get("id")
    }
    directory = output_dir or source.parent
    directory.mkdir(parents=True, exist_ok=True)
    tasks: list[VideoTask] = []
    outputs: set[Path] = set()
    seen_job_ids: set[str] = set()
    for job_index, job in enumerate(jobs):
        job_id = str(job.get("id") or "").strip()
        if not job_id or job_id in seen_job_ids:
            raise TranscodeError(f"HLM 任务 id 缺失或重复：{job_id or '(空)'}")
        seen_job_ids.add(job_id)
        linked_ids = job.get("highlight_ids")
        if not isinstance(linked_ids, list) or not linked_ids:
            raise TranscodeError(f"HLM 任务 {job_id} 缺少 highlight_ids")
        missing_highlights = {str(item) for item in linked_ids} - highlight_ids
        if missing_highlights:
            raise TranscodeError(
                f"HLM 任务 {job_id} 引用了不存在的 HL：{', '.join(sorted(missing_highlights))}"
            )
        try:
            start = float(job["start"])
            end = float(job["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TranscodeError(f"HLM 任务 {job_id} 的 start/end 无效") from exc
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
            raise TranscodeError(f"HLM 任务 {job_id} 的时间窗无效：{start:g}-{end:g}")
        if source_info.duration is not None:
            if start >= source_info.duration:
                raise TranscodeError(f"HLM 任务 {job_id} 起点超出原片时长")
            if end > source_info.duration + 0.1:
                raise TranscodeError(f"HLM 任务 {job_id} 终点超出原片时长")
            end = min(end, source_info.duration)
        duration = end - start
        recorded_duration = float(job.get("duration", duration) or duration)
        if abs(recorded_duration - duration) > 0.001:
            raise TranscodeError(f"HLM 任务 {job_id} 的 duration 与 start/end 不一致")
        output_stem = str(job.get("output_stem") or "").strip(" .")
        if (
            not output_stem
            or Path(output_stem).name != output_stem
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', output_stem)
        ):
            raise TranscodeError(f"HLM 任务 {job_id} 的 output_stem 不是安全文件名")
        output = (directory / f"{output_stem}.{container}").resolve()
        if output == source:
            output = (directory / "compressed" / f"{output_stem}.{container}").resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        if output in outputs:
            raise TranscodeError(f"多个 HLM 任务会生成同一个输出：{output}")
        outputs.add(output)
        frame_count = (
            max(1, round(duration * source_info.fps))
            if source_info.fps and duration > 0
            else None
        )
        clip_info = replace(source_info, duration=duration, frame_count=frame_count)
        skip_reason: str | None = None
        overwrite_existing = False
        replacement_reason: str | None = None
        emit_event(
            "probe_progress",
            progress=job_index / len(jobs),
            current=job_index + 1,
            total=len(jobs),
            filename=output_stem,
            stage="正在建立 HLM 原片任务",
        )
        if output.exists() and not overwrite:
            valid, validation_detail = validate_existing_output(
                output,
                clip_info,
                ffprobe,
                ffmpeg,
                codec,
                expected_resolution,
                expected_fps,
                controller,
                None,
                validation_gpus,
            )
            if valid:
                skip_reason = f"已有输出有效；{validation_detail}"
            else:
                overwrite_existing = True
                replacement_reason = validation_detail
        tasks.append(
            VideoTask(
                source=source,
                output=output,
                info=clip_info,
                skip_reason=skip_reason,
                overwrite_existing=overwrite_existing,
                replacement_reason=replacement_reason,
                clip_start=start,
                clip_duration=duration,
                source_duration=source_info.duration,
                display_name=f"{output_stem} [{start:.3f}s-{end:.3f}s]",
                external_id=job_id,
            )
        )
        emit_event(
            "probe_progress",
            progress=(job_index + 1) / len(jobs),
            current=job_index + 1,
            total=len(jobs),
            filename=output_stem,
            stage="HLM 任务已就绪",
        )
    return tasks


CPU_ENCODERS = {"hevc": "libx265", "av1": "libsvtav1"}
BACKENDS = ("nvenc", "amf", "qsv")
GPU_DECODE_CODECS = frozenset({"h264", "hevc", "av1", "vp9", "mpeg2", "vc1"})


def encoder_name(gpu: GpuCapability, codec: str) -> str:
    return CPU_ENCODERS[codec] if gpu.backend == "cpu" else f"{codec}_{gpu.backend}"


def detect_windows_gpu_models() -> dict[str, str]:
    if os.name != "nt":
        return {}
    command = (
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
        "Get-CimInstance Win32_VideoController | ForEach-Object {"
        "'{0}|{1}' -f $_.PNPDeviceID,$_.Name}"
    )
    try:
        result = run_captured_text(["powershell", "-NoProfile", "-Command", command], timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        warn(f"无法检测 AMD / Intel GPU：{exc}")
        return {}
    models = {}
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            device, _, name = line.partition("|")
            for vendor, backend in (("VEN_1002", "amf"), ("VEN_8086", "qsv")):
                if vendor in device.upper() and name.strip():
                    # AMF and Quick Sync select the default adapter of their vendor.
                    models.setdefault(backend, name.strip())
    return models


def discover_encoding_devices(
    configured: Sequence[GpuCapability], nvidia_smi: str,
) -> list[GpuCapability]:
    devices = []
    try:
        detected = detect_nvidia_gpus(nvidia_smi)
    except TranscodeError:
        detected = {}
    if detected:
        devices.extend(validate_configured_gpus(
            [gpu for gpu in configured if gpu.backend == "nvenc"], detected, None,
        ))
    next_index = max(detected, default=-1) + 1
    for offset, (backend, model) in enumerate(detect_windows_gpu_models().items()):
        def normalized(name: str) -> str:
            return re.sub(r"[^a-z0-9]", "", name.casefold()).removeprefix("amd").removeprefix("intel")

        entries = [gpu for gpu in configured if gpu.backend == backend]
        actual = normalized(model)
        exact = [gpu for gpu in entries if normalized(gpu.name) == actual]
        partial = [gpu for gpu in entries if normalized(gpu.name) in actual]
        matches = exact or partial
        known = matches[0] if len(matches) == 1 else None
        devices.append(GpuCapability(
            next_index + offset, model, known.encoder_engines if known else 1,
            known.encode if known else frozenset(), known.decode if known else GPU_DECODE_CODECS,
            backend=backend,
        ))
    return devices


def load_encoding_gpu_config(path: Path) -> list[GpuCapability]:
    configured = load_gpu_config(path)
    if path == APP_GPU_CONFIG_PATH.resolve() and path != INSTALL_GPU_CONFIG_PATH.resolve():
        names = {(gpu.backend, gpu.name.casefold()) for gpu in configured}
        configured.extend(
            gpu for gpu in load_gpu_config(INSTALL_GPU_CONFIG_PATH)
            if gpu.backend != "nvenc" and (gpu.backend, gpu.name.casefold()) not in names
        )
    return configured


def probe_encoder(ffmpeg: str, gpu: GpuCapability, codec: str) -> bool:
    """Encode three frames on the actual backend before accepting it."""
    name = encoder_name(gpu, codec)
    command = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    command += encoding_device_args(gpu, False)
    command += ["-f", "lavfi", "-i", "color=c=black:s=512x512:r=30",
                "-frames:v", "3", "-an", "-c:v", name]
    if gpu.backend == "nvenc":
        command += ["-gpu", str(gpu.index)]
    if gpu.backend == "qsv":
        command += ["-vf", "format=nv12,hwupload=extra_hw_frames=32"]
    elif gpu.backend == "amf":
        command += ["-vf", "format=nv12", "-quality", "quality",
                    "-rc", "qvbr", "-qvbr_quality_level", "23"]
    command += ["-f", "null", os.devnull]
    try:
        result = run_captured_text(command, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        warn(f"{gpu.name} / {name} 试编码失败：{exc}")
        return False
    if result.returncode:
        warn(f"{gpu.name} / {name} 试编码失败：{error_tail(result.stderr, 4)}")
    return result.returncode == 0


def prepare_encoding_devices(
    ffmpeg: str, devices: Sequence[GpuCapability], codec: str, backend: str,
    allow_cpu: bool, controller: ProcessController,
) -> list[GpuCapability]:
    ready = []
    for gpu in devices:
        if controller.cancelled:
            raise TranscodeError("编码环境检查已取消")
        if backend != "auto" and gpu.backend != backend:
            continue
        supported = frozenset(
            candidate for candidate in (codec, "av1" if codec == "hevc" else "hevc")
            if not controller.cancelled and probe_encoder(ffmpeg, gpu, candidate)
        )
        if codec in supported:
            ready.append(replace(gpu, encode=supported))
    cpu_enabled = backend == "cpu" or allow_cpu
    if not controller.cancelled and cpu_enabled:
        available = available_ffmpeg_encoders(ffmpeg)
        supported = frozenset(
            name for name, encoder in CPU_ENCODERS.items()
            if encoder in available
        )
        if codec in supported:
            ready.append(GpuCapability(-1, "CPU", 1, supported, frozenset(),
                                       backend="cpu"))
    if controller.cancelled:
        raise TranscodeError("编码环境检查已取消")
    if not ready:
        if not cpu_enabled:
            raise NoHardwareEncoder(
                f"没有可用的 {codec.upper()} 硬件编码器。"
                "可以在设置中开启「允许纯 CPU 编解码」后重试（命令行参数：--allow-cpu）。"
            )
        raise TranscodeError(f"没有可用的 {codec.upper()} 编码后端，请检查 FFmpeg 编码器与显卡驱动")
    if backend != "cpu" and all(gpu.backend == "cpu" for gpu in ready):
        warn(f"没有通过 {codec.upper()} 试编码的硬件，改用 {CPU_ENCODERS[codec]} CPU 编码")
    return ready


def available_ffmpeg_encoders(ffmpeg: str) -> set[str]:
    try:
        result = run_captured_text([ffmpeg, "-hide_banner", "-encoders"], timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TranscodeError(f"无法读取 FFmpeg 编码器列表：{exc}") from exc
    return set(re.findall(r"^\s*V[.A-Z]{5}\s+(\S+)", result.stdout, re.MULTILINE))


def create_slots(
    gpus: Sequence[GpuCapability],
    codec: str,
    hyperthread_enabled: bool = False,
    hyperthread_mode: str = "multiplier",
    hyperthread_extra: int = 1,
) -> list[EncoderSlot]:
    eligible = [gpu for gpu in gpus if gpu.can_encode(codec)]
    eligible = [gpu for gpu in eligible if gpu.backend != "cpu"] or eligible
    if not eligible:
        details = "; ".join(
            f"GPU {gpu.index} {gpu.name}: {','.join(sorted(gpu.encode)) or '无'}" for gpu in gpus
        )
        raise TranscodeError(f"所选 {codec.upper()} 硬件编码不受任何可用 GPU 支持。配置情况：{details}")
    slots: list[EncoderSlot] = []
    for gpu in eligible:
        slot_count = gpu.encoder_engines
        if hyperthread_enabled and gpu.backend != "cpu":
            if hyperthread_mode == "multiplier":
                slot_count *= 2
            else:
                slot_count += max(1, min(4, int(hyperthread_extra)))
        slots.extend(
            EncoderSlot(
                gpu=gpu,
                engine=slot_index % gpu.encoder_engines,
                codec=codec,
            )
            for slot_index in range(slot_count)
        )
    return slots


def scheduling_workload(task: VideoTask, settings: EncodeSettings | None = None) -> float:
    """Estimate 1080p-equivalent frames for longest-processing-time scheduling."""
    if settings is not None:
        workload = task_equivalent_frames(task, settings)
    else:
        frames = task.info.frame_count
        if not frames and task.info.duration and task.info.fps:
            frames = max(1, round(task.info.duration * task.info.fps))
        workload = (frames or 0) * (
            task.info.width * task.info.height / REFERENCE_PIXELS
        )
    return max(1.0, float(workload))


def schedule_tasks(
    tasks: Sequence[VideoTask],
    slots: list[EncoderSlot],
    settings: EncodeSettings | None = None,
) -> list[EncoderSlot]:
    """Use LPT workload balancing, with a small hardware-decode preference."""
    loads = {id(slot): 0.0 for slot in slots}
    weighted_tasks = sorted(
        ((scheduling_workload(task, settings), position, task) for position, task in enumerate(tasks)),
        key=lambda item: (-item[0], item[1]),
    )
    for workload, _position, task in weighted_tasks:
        chosen = min(
            slots,
            key=lambda slot: (
                loads[id(slot)] + workload * (
                    1.0 if slot.gpu.can_decode(task.info.codec) else 1.05
                ),
                loads[id(slot)],
                len(slot.tasks),
                slot.gpu.index,
                slot.engine,
            ),
        )
        chosen.tasks.append(task)
        loads[id(chosen)] += workload
    active = [slot for slot in slots if slot.tasks]
    assign_slot_cores(active)
    return active


def assign_slot_cores(active: Sequence[EncoderSlot]) -> None:
    cpu_count = os.cpu_count() or 1
    # On Windows, SetProcessAffinityMask addresses one processor group (at most pointer width).
    addressable = min(cpu_count, ctypes.sizeof(ctypes.c_size_t) * 8) if os.name == "nt" else cpu_count
    cores = list(range(addressable))
    for position, slot in enumerate(active):
        slot.slot_id = position
        slot.cpu_ids = tuple(cores[position::len(active)]) or (cores[position % len(cores)],)


def task_output_geometry(task: VideoTask, settings: EncodeSettings) -> tuple[int, int, float | None]:
    width, height = settings.resolution or (task.info.width, task.info.height)
    fps = settings.fps_value or task.info.fps
    return width, height, fps


def task_total_frames(task: VideoTask, settings: EncodeSettings) -> int | None:
    _, _, fps = task_output_geometry(task, settings)
    if settings.fps_value and task.info.duration:
        return max(1, round(task.info.duration * settings.fps_value))
    if task.info.frame_count:
        return task.info.frame_count
    if task.info.duration and fps:
        return max(1, round(task.info.duration * fps))
    return None


def task_equivalent_frames(task: VideoTask, settings: EncodeSettings) -> float:
    width, height, _ = task_output_geometry(task, settings)
    frames = task_total_frames(task, settings) or 0
    return frames * (width * height / REFERENCE_PIXELS)


def parallel_queue_eta(queues: Sequence[tuple[float, float]]) -> float | None:
    """Return the slowest queue ETA; unknown speed on unfinished work means unknown."""
    etas: list[float] = []
    for remaining_work, average_rate in queues:
        if remaining_work <= 0:
            continue
        if average_rate <= 0:
            return None
        etas.append(remaining_work / average_rate)
    return max(etas, default=0.0)


def update_recent_work_rate(
    samples: deque[tuple[float, float]],
    now: float,
    processed_work: float,
    fallback_rate: float = 0.0,
    window_seconds: float = 10.0,
) -> float:
    """Append a work sample and return its sliding-window average rate."""
    samples.append((now, processed_work))
    cutoff = now - window_seconds
    while len(samples) > 2 and samples[1][0] <= cutoff:
        samples.popleft()
    elapsed = now - samples[0][0]
    processed_delta = processed_work - samples[0][1]
    if elapsed >= 0.25:
        if processed_delta > 0:
            return processed_delta / elapsed
        return max(0.0, fallback_rate)
    return max(0.0, fallback_rate)


def responsive_layout_mode(width: int, height: int) -> str:
    """Return the GUI breakpoint mode for a window size."""
    safe_height = max(1, height)
    ratio = max(1, width) / safe_height
    if ratio >= 1.7 and height > 800:
        return "wide"
    if ratio < 1.0:
        return "portrait"
    return "normal"


def effective_rate_limit(task: VideoTask, settings: EncodeSettings) -> tuple[int | None, int | None]:
    """Return an explicit user rate cap; omission means genuinely unlimited."""
    del task  # Source average bitrate is informative only; it is not a safe VBR peak cap.
    maxrate = settings.maxrate
    if maxrate is None:
        return None, None
    return maxrate, settings.bufsize or maxrate


def d3d11_device_args(gpu: GpuCapability) -> list[str]:
    vendor = {"amf": "0x1002", "qsv": "0x8086"}[gpu.backend]
    return ["-init_hw_device", f"d3d11va=cf_d3d:,vendor_id={vendor}"]


def encoding_device_args(gpu: GpuCapability, hardware_decode: bool) -> list[str]:
    if gpu.backend == "nvenc" and hardware_decode:
        return ["-hwaccel", "cuda", "-hwaccel_device", str(gpu.index),
                "-hwaccel_output_format", "cuda"]
    if gpu.backend == "qsv":
        args = d3d11_device_args(gpu) + ["-init_hw_device", "qsv=cf_qsv@cf_d3d",
                                         "-filter_hw_device", "cf_qsv"]
    elif gpu.backend == "amf" and hardware_decode:
        args = d3d11_device_args(gpu)
    else:
        return []
    if hardware_decode:
        args += ["-hwaccel", "d3d11va", "-hwaccel_device", "cf_d3d"]
    return args


def backend_quality_args(gpu: GpuCapability, settings: EncodeSettings) -> list[str]:
    quality = str(max(1, round(settings.cq)))
    speed = int(settings.preset.removeprefix("p"))
    if gpu.backend == "amf":
        preset = "speed" if speed <= 2 else "balanced" if speed < 6 else "quality"
        return ["-quality", preset, "-rc", "qvbr", "-qvbr_quality_level", quality]
    if gpu.backend == "qsv":
        preset = ("veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow")[speed - 1]
        args = ["-preset", preset, "-global_quality", quality]
        if settings.maxrate is not None:
            args += ["-look_ahead", "1"] if settings.codec == "hevc" else []
            args += ["-b:v", format_bitrate(max(1, settings.maxrate * 3 // 4))]
        return args
    if gpu.backend == "cpu":
        if settings.codec == "hevc":
            preset = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow")[speed - 1]
        else:
            preset = str(13 - speed)
        return ["-preset", preset, "-crf", quality]
    return [
        "-gpu", str(gpu.index), "-preset", settings.preset, "-tune", "hq",
        "-rc", "vbr", "-b:v", "0", "-cq", f"{settings.cq:g}",
        "-multipass", settings.multipass, "-rc-lookahead", str(settings.lookahead),
        "-temporal-aq", "1", "-bf", "4", "-b_ref_mode", "middle",
    ]


def build_ffmpeg_command(
    task: VideoTask,
    gpu: GpuCapability,
    settings: EncodeSettings,
    ffmpeg: str,
    hardware_decode: bool,
    force_overwrite: bool = False,
    video_only: bool = False,
) -> list[str]:
    command = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning"]
    command.append(
        "-y"
        if settings.overwrite or force_overwrite or task.overwrite_existing
        else "-n"
    )
    command += encoding_device_args(gpu, hardware_decode)
    if task.clip_start is not None:
        command += ["-ss", f"{task.clip_start:.6f}"]
    command += ["-i", str(task.source)]
    if task.clip_duration is not None:
        command += ["-t", f"{task.clip_duration:.6f}"]
    command += ["-map", "0:v:0"]
    if video_only:
        command += ["-map_metadata", "-1", "-map_chapters", "-1"]
    else:
        command += ["-map", "0:a?"]
        if settings.copy_subtitles:
            command += ["-map", "0:s?"]
        command += ["-map_metadata", "0", "-map_chapters", "0"]

    filters = []
    if settings.resolution:
        width, height = settings.resolution
        if hardware_decode and gpu.backend == "nvenc":
            filters.append(f"scale_cuda={width}:{height}")
        else:
            filters.append(f"scale={width}:{height}:flags=lanczos")
    if gpu.backend == "amf":
        filters.append("format=nv12")
    elif gpu.backend == "qsv":
        filters += ["format=nv12", "hwupload=extra_hw_frames=32"]
    if filters:
        command += ["-vf", ",".join(filters)]

    target_fps = settings.fps_value or task.info.fps
    if settings.fps_text:
        command += ["-r", settings.fps_text, "-fps_mode", "cfr"]
    else:
        command += ["-fps_mode", "passthrough"]

    command += ["-c:v", encoder_name(gpu, settings.codec), *backend_quality_args(gpu, settings)]
    if task.output.suffix.lower() == ".mp4" and settings.codec == "hevc":
        command += ["-tag:v", "hvc1"]
    maxrate, bufsize = effective_rate_limit(task, settings)
    if maxrate is not None:
        command += ["-maxrate", format_bitrate(maxrate), "-bufsize", format_bitrate(bufsize)]
    if target_fps:
        command += ["-g", str(max(1, round(target_fps * 2)))]
    if not video_only:
        command += ["-c:a", "copy"]
        if settings.copy_subtitles:
            command += ["-c:s", "mov_text" if task.output.suffix.lower() == ".mp4" else "copy"]
        if task.output.suffix.lower() == ".mp4":
            command += ["-movflags", "+faststart"]
    command += [
        "-max_muxing_queue_size", "4096",
        "-stats_period", "0.5",
        "-progress", "pipe:1",
        "-nostats",
        str(task.output),
    ]
    return command


def command_text(command: Sequence[str]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def timestamp_to_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        hours, minutes, seconds = value.split(":", 2)
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (TypeError, ValueError):
        return None


def set_process_affinity(process: subprocess.Popen[str], cpu_ids: Sequence[int]) -> str | None:
    if not cpu_ids:
        return None
    try:
        if os.name == "nt":
            process_set_information = 0x0200
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            kernel32.SetProcessAffinityMask.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(process_set_information, False, process.pid)
            if not handle:
                raise ctypes.WinError()
            try:
                mask = sum(1 << cpu for cpu in cpu_ids)
                if not kernel32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask)):
                    raise ctypes.WinError()
            finally:
                kernel32.CloseHandle(handle)
        elif hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(process.pid, set(cpu_ids))
        else:
            return "当前系统不提供进程 CPU 亲和性 API"
    except (OSError, AttributeError) as exc:
        return str(exc)
    return None


def run_ffmpeg(
    command: Sequence[str],
    label: str,
    cpu_ids: Sequence[int],
    affinity_enabled: bool,
    controller: ProcessController,
    progress_callback=None,
    task_key: str | None = None,
    *,
    group: ProcessController | None = None,
) -> tuple[int, str]:
    if controller.cancelled or (
        task_key is not None and controller.task_cancelled(task_key)
    ):
        return 130, "任务已取消"
    log_path: Path | None = None
    process: subprocess.Popen[str] | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".nvtranscode.log", delete=False
        ) as error_log:
            log_path = Path(error_log.name)
            popen_options: dict[str, object] = {}
            if os.name == "nt":
                popen_options["creationflags"] = windows_creation_flags(
                    new_process_group=True
                )
            else:
                popen_options["start_new_session"] = True
            process = subprocess.Popen(
                list(command),
                stdout=subprocess.PIPE,
                stderr=error_log,
                text=True,
                encoding="utf-8",
                errors="replace",
                **popen_options,
            )
            _track_process(process.pid)
            say(f"[进程] 启动 FFmpeg PID {process.pid}（{label}）")
            if task_key is None:
                controller.register(process)
            else:
                controller.register(process, task_key)
            if group is not None:
                group.register(process)
            if affinity_enabled:
                affinity_error = set_process_affinity(process, cpu_ids)
                if affinity_error:
                    warn(f"{label} 无法设置 CPU 亲和性：{affinity_error}")
            values: dict[str, str] = {}
            last_report = 0.0
            assert process.stdout is not None
            for raw_line in process.stdout:
                key, separator, value = raw_line.strip().partition("=")
                if separator:
                    values[key] = value
                if key == "progress" and value in {"continue", "end"}:
                    try:
                        frame = int(values.get("frame", "0"))
                    except ValueError:
                        frame = 0
                    try:
                        encoding_fps = float(values.get("fps", "0"))
                    except ValueError:
                        encoding_fps = 0.0
                    try:
                        speed = float(values.get("speed", "0x").rstrip("x"))
                    except ValueError:
                        speed = 0.0
                    metrics = {
                        "frame": frame,
                        "fps": encoding_fps,
                        "speed": speed,
                        "out_time": timestamp_to_seconds(values.get("out_time")),
                        "finished": value == "end",
                    }
                    # A single-video job can switch to parallel encoding after
                    # measuring its initial throughput. Reap this process first.
                    if progress_callback is not None and progress_callback(metrics) is True:
                        controller._request_stop(process)
                        break
                    if value == "continue" and time.monotonic() - last_report >= 5:
                        say(
                            f"[进度] {label}  时间 {values.get('out_time', '?')}  "
                            f"fps {values.get('fps', '?')}  speed {values.get('speed', '?')}"
                        )
                        last_report = time.monotonic()
            return_code = process.wait()
        try:
            stderr_text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stderr_text = ""
        if controller.cancelled or (
            task_key is not None and controller.task_cancelled(task_key)
        ):
            return 130, "任务已取消"
        return return_code, stderr_text
    except OSError as exc:
        return 127, str(exc)
    finally:
        if process is not None:
            controller.unregister(process)
            if group is not None:
                group.unregister(process)
        if log_path is not None:
            try:
                log_path.unlink(missing_ok=True)
            except OSError:
                pass


def error_tail(text: str, lines: int = 18) -> str:
    cleaned = [line for line in text.splitlines() if line.strip()]
    return "\n".join(cleaned[-lines:])


def format_file_size(value: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(value)
    for unit in units:
        if abs(size) < 1000 or unit == units[-1]:
            return f"{size:.2f} {unit}"
        size /= 1000
    return f"{size:.2f} TB"


def task_input_size(task: VideoTask) -> int:
    """Return exact size, or a duration-proportional estimate for an HLM clip."""

    try:
        size = task.source.stat().st_size
    except OSError:
        return 0
    if task.is_clip and task.clip_duration and task.source_duration:
        return max(1, round(size * min(1.0, task.clip_duration / task.source_duration)))
    return size


def write_compression_report(
    tasks: Sequence[VideoTask],
    results: Sequence[tuple[VideoTask, bool, str]],
    settings: EncodeSettings | None,
    explicit_output_dir: Path | None,
    started_at: datetime,
    finished_at: datetime,
) -> Path:
    text = build_compression_report(
        tasks, results, settings, started_at, finished_at
    )
    if explicit_output_dir is not None:
        report_dir = explicit_output_dir
    else:
        output_parents = {task.output.parent for task in tasks}
        report_dir = next(iter(output_parents)) if len(output_parents) == 1 else Path.cwd()
    report_path = report_dir / f"nvtranscode_report_{finished_at:%Y%m%d_%H%M%S}.txt"
    write_text_atomically(report_path, text)
    return report_path


def build_compression_report(
    tasks: Sequence[VideoTask],
    results: Sequence[tuple[VideoTask, bool, str]],
    settings: EncodeSettings | None,
    started_at: datetime,
    finished_at: datetime,
) -> str:
    """Build one self-contained report without touching the filesystem."""
    result_by_task = {task: (success, detail) for task, success, detail in results}
    successful_input = 0
    successful_output = 0
    if settings is not None:
        parameter_lines = [
            f"输出编码：{settings.codec.upper()}",
            f"CQ：{settings.cq:g}",
            f"最大码率：{format_bitrate(settings.maxrate) if settings.maxrate else '无限制'}",
        ]
    else:
        parameter_lines = ["输出参数：多种（本报告覆盖合并队列的多个请求）"]
    lines = [
        "视频压制报告",
        "=" * 72,
        f"开始时间：{started_at:%Y-%m-%d %H:%M:%S}",
        f"结束时间：{finished_at:%Y-%m-%d %H:%M:%S}",
        f"总耗时：{finished_at - started_at}",
        *parameter_lines,
        "",
        "逐文件尺寸变化",
        "-" * 72,
    ]
    for task in tasks:
        success, detail = result_by_task.get(task, (False, "未执行"))
        input_size = task_input_size(task)
        output_size = task.output.stat().st_size if success and task.output.exists() else 0
        lines.append(f"输入：{task.source}{' · ' + task.label if task.is_clip else ''}")
        lines.append(f"输出：{task.output}")
        if success:
            change = input_size - output_size
            percent = change / input_size * 100 if input_size else 0.0
            successful_input += input_size
            successful_output += output_size
            direction = "减少" if change >= 0 else "增加"
            lines.append(
                f"结果：成功｜{format_file_size(input_size)} -> {format_file_size(output_size)}｜"
                f"{direction} {format_file_size(abs(change))}（{abs(percent):.2f}%）"
                f"{'｜' + detail if detail else ''}"
            )
        else:
            if detail == "未执行":
                status = "未执行"
            elif detail.startswith("跳过："):
                status = "跳过"
            else:
                status = "取消" if "取消" in detail else "失败"
            lines.append(f"结果：{status}｜{detail}")
        lines.append("")

    saved = successful_input - successful_output
    saved_gb = saved / 1_000_000_000
    percent = saved / successful_input * 100 if successful_input else 0.0
    cancelled_count = sum(
        1 for _, success, detail in results if not success and "取消" in detail
    )
    skipped_count = sum(
        1 for _, success, detail in results
        if not success and detail.startswith("跳过：")
    )
    failed_count = sum(
        1 for _, success, detail in results
        if not success and "取消" not in detail and not detail.startswith("跳过：")
    )
    unexecuted_count = max(0, len(tasks) - len(results))
    lines += [
        "总体统计",
        "-" * 72,
        f"成功文件原始总尺寸：{format_file_size(successful_input)}",
        f"成功文件输出总尺寸：{format_file_size(successful_output)}",
        f"尺寸变化：{'压缩减少' if saved >= 0 else '编码增加'} {abs(saved_gb):.3f} GB（{abs(percent):.2f}%）",
        f"成功：{sum(1 for _, success, _ in results if success)}",
        f"失败：{failed_count}",
        f"取消：{cancelled_count}",
        f"跳过：{skipped_count}",
        f"未执行：{unexecuted_count}",
    ]

    return "\n".join(lines) + "\n"


def write_text_atomically(path: Path, text: str) -> None:
    """Durably replace a text file without exposing a partially written report."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8-sig",
            newline="",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(text)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def write_batch_compression_reports(
    tasks: Sequence[VideoTask],
    results: Sequence[tuple[VideoTask, bool, str]],
    settings: EncodeSettings | None,
    started_at: datetime,
    finished_at: datetime,
) -> tuple[list[Path], list[dict[str, str]]]:
    """Write the complete APPDATA report plus one report per output folder.

    Failures include the complete report text so the GUI can immediately offer
    Save As without attempting to reconstruct state after the batch is cleared.
    """
    timestamp = f"{finished_at:%Y%m%d_%H%M%S}"
    filename = f"nvtranscode_report_{timestamp}.txt"
    complete_dir = APP_DATA_DIR / "reports"
    sequence = 2
    while (complete_dir / filename).exists():
        filename = f"nvtranscode_report_{timestamp}_{sequence}.txt"
        sequence += 1
    destinations: list[tuple[str, Path, Sequence[VideoTask], Sequence[tuple[VideoTask, bool, str]]]] = [
        ("完整报告", complete_dir / filename, tasks, results)
    ]
    result_by_task = {item[0]: item for item in results}
    groups: dict[Path, list[VideoTask]] = {}
    for task in tasks:
        groups.setdefault(task.output.parent, []).append(task)
    for folder, folder_tasks in groups.items():
        folder_results = [
            result_by_task[task] for task in folder_tasks if task in result_by_task
        ]
        destinations.append(
            (f"文件夹报告（{folder}）", folder / filename, folder_tasks, folder_results)
        )

    saved: list[Path] = []
    failures: list[dict[str, str]] = []
    seen: set[Path] = set()
    for label, path, report_tasks, report_results in destinations:
        normalized = path.resolve(strict=False)
        if normalized in seen:
            continue
        seen.add(normalized)
        text = build_compression_report(
            report_tasks, report_results, settings, started_at, finished_at
        )
        try:
            write_text_atomically(path, text)
            saved.append(path)
            say(f"压缩报告（{label}）：{path}")
        except (OSError, TypeError) as exc:
            warning = f"{label}无法写入 {path}：{exc}"
            warn(warning)
            failures.append(
                {
                    "label": label,
                    "path": str(path),
                    "error": str(exc),
                    "content": text,
                    "suggested_name": filename,
                }
            )
    return saved, failures


def remove_partial_output(task: VideoTask) -> None:
    try:
        task.output.unlink(missing_ok=True)
    except OSError as exc:
        warn(f"无法删除已取消任务的残留输出 {task.output}：{exc}")


def capture_file_timestamps(path: Path) -> FileTimestamps:
    """Capture timestamps before transcoding so the source values cannot drift."""
    stat_result = path.stat()
    return FileTimestamps(
        accessed_ns=stat_result.st_atime_ns,
        modified_ns=stat_result.st_mtime_ns,
        created_ns=stat_result.st_ctime_ns if os.name == "nt" else None,
    )


def _set_windows_creation_time(path: Path, created_ns: int) -> None:
    """Set a file's Windows creation time without changing its other timestamps."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    set_file_time = kernel32.SetFileTime
    set_file_time.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    set_file_time.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    file_write_attributes = 0x0100
    open_existing = 3
    handle = create_file(
        str(path), file_write_attributes, 0, None, open_existing, 0, None
    )
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        windows_ticks = created_ns // 100 + 116_444_736_000_000_000
        creation_time = wintypes.FILETIME(
            windows_ticks & 0xFFFFFFFF,
            windows_ticks >> 32,
        )
        if not set_file_time(handle, ctypes.byref(creation_time), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close_handle(handle)


def apply_file_timestamps(path: Path, timestamps: FileTimestamps) -> None:
    """Restore source access/modified time and, on Windows, creation time."""
    os.utime(path, ns=(timestamps.accessed_ns, timestamps.modified_ns))
    if os.name == "nt" and timestamps.created_ns is not None:
        _set_windows_creation_time(path, timestamps.created_ns)


def _transient_file_access_error(exc: OSError) -> bool:
    """Whether another process or a short-lived permission race may clear."""
    return (
        getattr(exc, "winerror", None) in {5, 32, 33}
        or exc.errno in {errno.EACCES, errno.EBUSY, errno.EPERM}
    )


def _retry_delay(attempt: int) -> float:
    return (0.25, 0.75, 2.0)[min(attempt, 2)]


def preserve_source_when_output_is_larger(
    task: VideoTask,
    settings: EncodeSettings,
) -> tuple[str, str]:
    """Atomically replace a larger encode with the source when byte-copying is safe."""
    if task.is_clip:
        return "unchanged", ""
    try:
        input_size = task.source.stat().st_size
        encoded_size = task.output.stat().st_size
    except OSError:
        return "unchanged", ""
    if encoded_size <= input_size:
        return "unchanged", ""
    if task.source.suffix.casefold() != task.output.suffix.casefold():
        warn(
            f"{task.source.name}：编码输出比源文件大，但容器不同，"
            "为避免扩展名与实际容器不符，保留编码输出"
        )
        return "unchanged", ""
    if settings.resolution is not None or settings.fps_text is not None:
        warn(
            f"{task.source.name}：编码输出比源文件大，但任务要求转换"
            "分辨率或帧率，保留编码输出"
        )
        return "unchanged", ""

    temporary_path: Path | None = None
    copy_complete = False
    try:
        # Copy and replace are separate stages: a sharing violation during the
        # final rename does not justify re-reading a multi-gigabyte source.
        for attempt in range(4):
            try:
                if not copy_complete:
                    if temporary_path is not None:
                        temporary_path.unlink(missing_ok=True)
                    with tempfile.NamedTemporaryFile(
                        prefix=f".{task.output.name}.",
                        suffix=".source-copy",
                        dir=task.output.parent,
                        delete=False,
                    ) as temporary:
                        temporary_path = Path(temporary.name)
                    shutil.copy2(task.source, temporary_path)
                    if temporary_path.stat().st_size != input_size:
                        raise OSError(
                            errno.EIO,
                            f"源文件副本尺寸不一致（{temporary_path.stat().st_size} != {input_size}）",
                        )
                    copy_complete = True
                os.replace(temporary_path, task.output)
                temporary_path = None
                break
            except OSError as exc:
                if not _transient_file_access_error(exc) or attempt >= 3:
                    raise
                delay = _retry_delay(attempt)
                warn(
                    f"{task.source.name}：原文件回退遇到暂时占用/权限冲突，"
                    f"{delay:g} 秒后重试（{attempt + 1}/3）：{exc}"
                )
                time.sleep(delay)
    except OSError as exc:
        detail = (
            f"编码结果更大，回退复制原文件失败：{exc}；"
            "源文件未修改，现有编码输出已保留以避免数据丢失"
        )
        warn(f"{task.source.name}：{detail}")
        return "failed", detail
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                warn(f"无法清理原文件回退临时副本 {temporary_path}：{cleanup_exc}")

    detail = (
        "编码输出更大，已保留原文件（"
        f"{format_file_size(encoded_size)} -> {format_file_size(input_size)}）"
    )
    return "kept", detail


def mapped_cq(cq: float, source_codec: str, target_codec: str) -> float:
    """Map an NVENC CQ value to a roughly equivalent quality in another codec."""
    source = normalize_codec(source_codec)
    target = normalize_codec(target_codec)
    if source == target:
        return max(0.0, min(51.0, float(cq)))
    value = float(cq)
    if source == "hevc" and target == "av1":
        value *= HEVC_TO_AV1_CQ_RATIO
    elif source == "av1" and target == "hevc":
        value /= HEVC_TO_AV1_CQ_RATIO
    return max(0.0, min(51.0, value))


def _larger_output_can_try_alternative(task: VideoTask, settings: EncodeSettings) -> bool:
    """Return whether the larger-output fallback is semantically safe for this task."""
    if task.is_clip or settings.resolution is not None or settings.fps_text is not None:
        return False
    if task.source.suffix.casefold() != task.output.suffix.casefold():
        return False
    try:
        return task.output.stat().st_size > task.source.stat().st_size
    except OSError:
        return False


def try_alternative_codec_for_larger_output(
    slot: EncoderSlot,
    task: VideoTask,
    settings: EncodeSettings,
    ffmpeg: str,
    hardware_decode: bool,
    affinity_enabled: bool,
    controller: ProcessController,
    progress_handler: Callable[[dict[str, object]], None],
    task_key: str,
    label: str,
) -> tuple[EncodeSettings, str]:
    """Retry a bloated encode with the other codec, restoring the first on failure."""
    if not settings.prefer_smaller_output or not _larger_output_can_try_alternative(task, settings):
        return settings, ""
    alternative_codec = "av1" if settings.codec == "hevc" else "hevc"
    if not slot.gpu.can_encode(alternative_codec):
        warn(f"{label}：择优需要 {alternative_codec.upper()}，但当前 GPU 不支持，改为保留源文件")
        return settings, ""

    alternative_settings = replace(
        settings,
        codec=alternative_codec,
        cq=mapped_cq(settings.cq, settings.codec, alternative_codec),
    )
    saved_output: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{task.output.name}.",
            suffix=".first-encode",
            dir=task.output.parent,
            delete=False,
        ) as temporary:
            saved_output = Path(temporary.name)
        os.replace(task.output, saved_output)
        warn(
            f"{label}：编码结果大于源文件，择优改用 {alternative_codec.upper()} "
            f"CQ {alternative_settings.cq:g} 重试"
        )
        retry = build_ffmpeg_command(
            task,
            slot.gpu,
            alternative_settings,
            ffmpeg,
            hardware_decode,
            force_overwrite=True,
        )
        code, stderr_text = run_ffmpeg(
            retry,
            f"{label}/择优-{alternative_codec.upper()}",
            slot.cpu_ids,
            affinity_enabled,
            controller,
            progress_handler,
            task_key,
        )
        if code == 0 and task.output.is_file():
            saved_output.unlink(missing_ok=True)
            saved_output = None
            return alternative_settings, (
                f"择优已改用 {alternative_codec.upper()}（CQ {alternative_settings.cq:g}）"
            )
        detail = error_tail(stderr_text) or f"FFmpeg 退出码 {code}"
        warn(f"{label}：另一编码格式重试失败，恢复首次结果：{detail}")
    except OSError as exc:
        warn(f"{label}：无法执行另一编码格式择优，恢复首次结果：{exc}")
    finally:
        if saved_output is not None:
            for attempt in range(4):
                try:
                    task.output.unlink(missing_ok=True)
                    os.replace(saved_output, task.output)
                    saved_output = None
                    break
                except OSError as exc:
                    if not _transient_file_access_error(exc) or attempt >= 3:
                        warn(
                            f"{label}：恢复首次编码结果失败，安全副本保留在 "
                            f"{saved_output}：{exc}"
                        )
                        break
                    time.sleep(_retry_delay(attempt))
        if saved_output is not None:
            warn(f"{label}：未删除首次编码安全副本：{saved_output}")
    return settings, ""


def format_processing_time(seconds: float) -> str:
    hours, remainder = divmod(round(seconds * 10), 36000)
    minutes, tenths = divmod(remainder, 600)
    return f"耗时 {hours:02d}:{minutes:02d}:{tenths / 10:04.1f}"


def parallel_video_slots(
    tasks: Sequence[VideoTask], slots: Sequence[EncoderSlot], settings: EncodeSettings,
) -> tuple[EncoderSlot, ...]:
    if not settings.parallel_single_video or len(tasks) != 1:
        return ()
    task = tasks[0]
    if task.is_clip or not task.info.duration:
        return ()
    hardware = tuple(s for s in slots if s.gpu.backend != "cpu" and s.gpu.can_encode(settings.codec))
    physical = {(s.gpu.backend, s.gpu.index, s.engine) for s in hardware}
    if len(physical) < 2 or (task_total_frames(task, settings) or 0) < len(hardware):
        return ()
    return hardware


def segment_boundaries(duration: float, frames: int, count: int) -> list[float]:
    # Round cumulative positions, so fractional frame rates cannot accumulate
    # a rounding error and adjacent intervals share the exact same boundary.
    return [duration * round(frames * i / count) / frames for i in range(count + 1)]


def align_segment_cuts(source: Path, cuts: list[float], ffprobe: str) -> list[float]:
    """Seek to nearby source packets so concat does not lose fractional PTS offsets."""
    intervals = ",".join(f"{cut:.6f}%{cut + 0.5:.6f}" for cut in cuts[1:-1])
    result = run_captured_text([
        ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", intervals,
        "-show_entries", "packet=pts_time:format=start_time", "-of", "json", str(source),
    ], timeout=30)
    try:
        data = json.loads(result.stdout)
        origin = float(data.get("format", {}).get("start_time", 0))
        times = [float(p["pts_time"]) - origin for p in data["packets"] if "pts_time" in p]
    except (TypeError, KeyError, ValueError) as exc:
        raise TranscodeError("无法读取分段边界的源视频时间戳") from exc
    aligned = cuts.copy()
    for i, cut in enumerate(cuts[1:-1], 1):
        nearest = min(times, key=lambda pts: abs(pts - cut), default=cut)
        if abs(nearest - cut) <= 0.5 and aligned[i-1] < nearest < cuts[i+1]:
            aligned[i] = nearest
    return aligned


def segment_stream_info(path: Path, ffprobe: str) -> tuple[str, str, int]:
    result = run_captured_text([
        ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
        "stream=time_base,extradata_hash,nb_frames", "-show_data_hash", "sha256",
        "-of", "json", str(path),
    ], timeout=30)
    try:
        stream = json.loads(result.stdout)["streams"][0]
        return stream["time_base"], stream["extradata_hash"], int(stream["nb_frames"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise TranscodeError(f"无法核对分段视频流：{path.name}") from exc


def encode_parallel_video(
    task: VideoTask, settings: EncodeSettings, slots: Sequence[EncoderSlot],
    ffmpeg: str, ffprobe: str, affinity_enabled: bool, controller: ProcessController,
    progress_handler: Callable, label: str,
) -> None:
    """Encode video-only parts, then mux the original auxiliary streams once."""
    task_key = str(task.output)
    frames = task_total_frames(task, settings)
    assert frames and task.info.duration
    # With a requested frame rate, use exact output ticks for both seeking
    # and concat timestamps. Independent -t rounding can add a frame per part.
    timeline = frames / settings.fps_value if settings.fps_value else task.info.duration
    cuts = segment_boundaries(timeline, frames, len(slots))
    if not settings.fps_value:
        cuts = align_segment_cuts(task.source, cuts, ffprobe)
    temp_root = task.output.parent / "Temp"
    temp_root.mkdir(exist_ok=True)
    group = ProcessController()
    with tempfile.TemporaryDirectory(prefix="cf-parts-", dir=temp_root) as folder:
        root = Path(folder)
        # Avoid re-importing unfinished parts when the user scans the folder recursively.
        parts = [root / f"part{i}.cfpart" for i in range(len(slots))]

        def encode_part(i: int) -> None:
            slot = slots[i]
            duration = cuts[i + 1] - cuts[i]
            part = replace(task, output=parts[i], clip_start=cuts[i],
                           clip_duration=duration if not settings.fps_value and i + 1 < len(slots) else None)
            command = build_ffmpeg_command(
                part, slot.gpu, settings, ffmpeg, slot.gpu.can_decode(task.info.codec),
                video_only=True,
            )
            command[-1:-1] = ["-f", "mp4"]
            part_frames = round(frames * (i + 1) / len(slots)) - round(frames * i / len(slots))
            if settings.fps_value:
                command[-1:-1] = ["-frames:v", str(part_frames)]
            code, stderr = run_ffmpeg(
                command, f"{label} · 分段 {i+1}/{len(slots)}", slot.cpu_ids,
                affinity_enabled, controller,
                lambda metrics: progress_handler(metrics, slot, part_frames),
                task_key, group=group,
            )
            if code:
                raise TranscodeError(f"第 {i+1} 段失败：{error_tail(stderr) or code}")

        with ThreadPoolExecutor(max_workers=len(slots)) as pool:
            futures = [pool.submit(encode_part, i) for i in range(len(slots))]
            try:
                for future in as_completed(futures):
                    future.result()
            except Exception:
                # Stop only the sibling processes. The logical job can retry.
                if not controller.cancelled and not controller.task_cancelled(task_key):
                    group.cancel()
                raise
        streams = [segment_stream_info(path, ffprobe) for path in parts]
        if len({stream[:2] for stream in streams}) != 1:
            raise TranscodeError("各段的时间基或编码参数不一致")
        encoded_frames = sum(stream[2] for stream in streams)
        if encoded_frames != frames:
            raise TranscodeError(f"分段总帧数 {encoded_frames} 与预计 {frames} 不一致")
        manifest = root / "parts.ffconcat"
        manifest.write_text("ffconcat version 1.0\n" + "".join(
            f"file {path.name}\nduration {cuts[i+1] - cuts[i]:.9f}\n"
            for i, path in enumerate(parts)
        ), encoding="ascii")
        emit_event("status", text=f"正在合并 {len(parts)} 个视频分段 · {task.label}")
        command = [
            ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
            "-y" if settings.overwrite or task.overwrite_existing else "-n",
            "-f", "concat", "-i", str(manifest), "-i", str(task.source),
            "-map", "0:v:0", "-map", "1:a?", "-map_metadata", "1",
            "-map_chapters", "1", "-c", "copy",
        ]
        mp4 = task.output.suffix.lower() == ".mp4"
        if settings.copy_subtitles:
            command += ["-map", "1:s?", "-c:s", "mov_text" if mp4 else "copy"]
        if mp4:
            command += ["-movflags", "+faststart"]
            if settings.codec == "hevc":
                command += ["-tag:v", "hvc1"]
        command.append(str(task.output))
        code, stderr = run_ffmpeg(command, f"{label} · 合并", (), False, controller, task_key=task_key)
        if code:
            raise TranscodeError(f"合并失败：{error_tail(stderr) or code}")


@dataclass(frozen=True)
class QueueView:
    """Snapshot of queue totals reported with a single task's lifecycle events."""

    task_index: int
    queue_total: int
    queue_equivalent_frames: float
    completed_equivalent_frames: float
    segment_slots: tuple[EncoderSlot, ...] = ()
    switch_segments: Callable[[bool], bool] | None = None


def encode_task(
    slot: EncoderSlot,
    task: VideoTask,
    settings: EncodeSettings,
    view: QueueView,
    ffmpeg: str,
    affinity_enabled: bool,
    software_fallback: bool,
    controller: ProcessController,
    ffprobe: str = "ffprobe",
    validation_gpus: Sequence[GpuCapability] = (),
    finish_hook: Callable[[str | None], tuple[float, float]] | None = None,
) -> tuple[VideoTask, bool, str]:
    """Encode exactly one queued task and emit its full lifecycle events.

    ``view`` carries the queue totals valid at task start.  ``finish_hook``, when
    provided, is invoked with ``"success"``/``"failed"`` (accounting required) or
    ``None`` (no accounting) right before the final ``task_done`` event and must
    return the updated ``(completed_equivalent_frames, queue_equivalent_frames)``
    pair used in that event.  This is how the live scheduler keeps global queue
    totals accurate while the CLI wrapper keeps the original static accounting.
    """
    task_index = view.task_index
    queue_total = view.queue_total
    queue_equivalent_frames = view.queue_equivalent_frames
    completed_equivalent_frames = view.completed_equivalent_frames
    equivalent_frames = task_equivalent_frames(task, settings)

    def updated_totals(account: str | None) -> tuple[float, float]:
        if finish_hook is not None:
            return finish_hook(account)
        if account is None:
            return completed_equivalent_frames, queue_equivalent_frames
        return completed_equivalent_frames + equivalent_frames, queue_equivalent_frames

    task_key = str(task.output)
    if controller.cancelled or controller.task_cancelled(task_key):
        detail = "批处理已取消" if controller.cancelled else "任务已取消 / 停止"
        emit_event(
            "task_done",
            slot_id=slot.slot_id,
            task_index=task_index,
            status="cancelled",
            source=str(task.source),
            output=str(task.output),
        )
        return task, False, detail
    processing_started = time.perf_counter()
    hardware_decode = slot.gpu.can_decode(task.info.codec)
    device_label = "CPU" if slot.gpu.backend == "cpu" else f"GPU{slot.gpu.index}"
    label = f"{device_label}/E{slot.slot_id} {task.label}"
    try:
        source_timestamps = capture_file_timestamps(task.source)
    except OSError as exc:
        source_timestamps = None
        warn(f"{label}：无法读取源文件时间戳：{exc}")
    if not hardware_decode and slot.gpu.backend != "cpu":
        warn(
            f"{label}：GPU 不支持 {task.info.codec.upper()} 硬件解码；"
            f"将由 CPU 解码、{slot.gpu.backend_name} 编码"
        )
    say(
        f"[开始] {label} -> {task.output.name} | "
            f"{'GPU' if hardware_decode else 'CPU'} 解码 | {slot.gpu.backend_name} 编码 | CPU {','.join(map(str, slot.cpu_ids))}"
    )
    total_frames = task_total_frames(task, settings)
    width, height, target_fps = task_output_geometry(task, settings)
    emit_event(
        "task_start",
        slot_id=slot.slot_id,
        gpu_index=slot.gpu.index,
        engine=slot.engine,
        task_index=task_index,
        queue_total=queue_total,
        queue_equivalent_frames=queue_equivalent_frames,
        completed_equivalent_frames=completed_equivalent_frames,
        source=str(task.source),
        output=str(task.output),
        filename=task.label,
        total_frames=total_frames,
        equivalent_frames=equivalent_frames,
        width=width,
        height=height,
        target_fps=target_fps,
        duration=task.info.duration,
    )

    def progress_handler(
        metrics: dict[str, object], current_slot: EncoderSlot = slot,
        total_frames: int | None = total_frames,
    ) -> None:
        frame = int(metrics.get("frame") or 0)
        out_time = metrics.get("out_time")
        processed_frames = frame
        if processed_frames <= 0 and out_time and target_fps:
            processed_frames = round(float(out_time) * target_fps)
        progress = min(1.0, processed_frames / total_frames) if total_frames else 0.0
        measured_fps = float(metrics.get("fps") or 0)
        speed = float(metrics.get("speed") or 0)
        if measured_fps <= 0 and speed > 0 and target_fps:
            measured_fps = speed * target_fps
        eta_seconds = None
        if total_frames and measured_fps > 0:
            eta_seconds = max(0.0, total_frames - processed_frames) / measured_fps
        equivalent_fps = measured_fps * (width * height / REFERENCE_PIXELS)
        emit_event(
            "task_progress",
            slot_id=current_slot.slot_id,
            task_index=task_index,
            progress=progress,
            frame=processed_frames,
            total_frames=total_frames,
            encoding_fps=measured_fps,
            speed=speed,
            eta_seconds=eta_seconds,
            equivalent_fps=equivalent_fps,
            equivalent_frames=(total_frames or 0) * width * height / REFERENCE_PIXELS,
            completed_equivalent_frames=completed_equivalent_frames,
            queue_equivalent_frames=queue_equivalent_frames,
            finished=bool(metrics.get("finished")),
        )

    candidates = [slot.gpu]
    if slot.gpu.backend != "cpu":
        candidates.extend(
            gpu for gpu in validation_gpus
            if gpu.index != slot.gpu.index and gpu.can_encode(settings.codec)
            and (gpu.backend != "cpu" or software_fallback)
        )
    protected_output = task.output.exists() and not (settings.overwrite or task.overwrite_existing)
    attempts = [
        (gpu, decode)
        for gpu in candidates
        for decode in ((True, False) if gpu.can_decode(task.info.codec) and software_fallback
                       else (gpu.can_decode(task.info.codec),))
    ]
    # Sample the normal encode instead of delaying every short job with a
    # benchmark. Exclude decoder/encoder startup from the measured rate.
    first_sample: tuple[float, int] | None = None
    decided = False
    split = False

    def initial_progress(metrics: dict[str, object]) -> bool:
        nonlocal first_sample, decided, split
        progress_handler(metrics)
        frame = int(metrics.get("frame") or 0)
        if decided or not frame or metrics.get("finished") or not total_frames:
            return False
        now = time.monotonic()
        if first_sample is None:
            first_sample = now, frame
            return False
        elapsed = now - first_sample[0]
        delta = frame - first_sample[1]
        if elapsed < PARALLEL_SAMPLE_SECONDS or delta <= 0:
            return False
        decided = True
        estimate = total_frames * elapsed / delta
        if estimate > settings.parallel_threshold_minutes * 60 and (
            view.switch_segments is None or view.switch_segments(True)
        ):
            split = True
            say(f"[分段] {label}：单路预计 {estimate:.1f} 秒，按 {len(view.segment_slots)} 个编码槽均分")
        return split

    code, stderr_text = 130, ""
    for attempt, (gpu, decode) in enumerate(attempts):
        if controller.cancelled or controller.task_cancelled(task_key):
            break
        if attempt:
            if protected_output:
                break
            warn(f"{label}：切换到 {gpu.name} / {gpu.backend_name}，使用{'硬件' if decode else 'CPU'}解码重试")
            emit_event("task_retry", slot_id=slot.slot_id, filename=task.label,
                       backend=gpu.backend_name, device=gpu.name)
        command = build_ffmpeg_command(task, gpu, settings, ffmpeg, decode, force_overwrite=bool(attempt))
        sample = not attempt and view.segment_slots and not protected_output
        code, stderr_text = run_ffmpeg(
            command, label, slot.cpu_ids, affinity_enabled, controller,
            initial_progress if sample else progress_handler, task_key,
        )
        if split:
            split = False
            if controller.cancelled or controller.task_cancelled(task_key):
                break
            remove_partial_output(task)
            for i, part_slot in enumerate(view.segment_slots):
                emit_event("segment_start", slot_id=part_slot.slot_id, owner=slot.slot_id,
                           filename=f"{task.label} · 分段 {i+1}/{len(view.segment_slots)}",
                           equivalent_frames=equivalent_frames / len(view.segment_slots))
            try:
                encode_parallel_video(task, settings, view.segment_slots, ffmpeg, ffprobe,
                                      affinity_enabled, controller, progress_handler, label)
                code = 0
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                if controller.cancelled or controller.task_cancelled(task_key):
                    break
                warn(f"{label}：{exc}，改为单路整片编码")
                emit_event("segment_reset", slot_id=slot.slot_id, filename=task.label,
                           equivalent_frames=equivalent_frames)
                if view.switch_segments:
                    view.switch_segments(False)
                remove_partial_output(task)
                code, stderr_text = run_ffmpeg(
                    command, label, slot.cpu_ids, affinity_enabled, controller, progress_handler, task_key,
                )
        if code == 0:
            slot = replace(slot, gpu=gpu)
            hardware_decode = decode
            break
    if controller.cancelled or controller.task_cancelled(task_key):
        if not protected_output:
            remove_partial_output(task)
        detail = "批处理已取消" if controller.cancelled else "任务已取消 / 停止"
        say(f"[取消] {label}：{detail}")
        completed_now, queue_now = updated_totals(None)
        emit_event(
            "task_done",
            slot_id=slot.slot_id,
            task_index=task_index,
            status="cancelled",
            source=str(task.source),
            output=str(task.output),
            completed_equivalent_frames=completed_now,
            queue_equivalent_frames=queue_now,
        )
        return task, False, detail
    if code == 0:
        settings, alternative_detail = try_alternative_codec_for_larger_output(
            slot,
            task,
            settings,
            ffmpeg,
            hardware_decode,
            affinity_enabled,
            controller,
            progress_handler,
            task_key,
            label,
        )
        preservation_status, result_detail = preserve_source_when_output_is_larger(
            task, settings
        )
        if alternative_detail:
            result_detail = (
                f"{alternative_detail}；{result_detail}"
                if result_detail else alternative_detail
            )
        if preservation_status == "failed":
            say(f"[失败] {label}\n{result_detail}")
            completed_now, queue_now = updated_totals("failed")
            emit_event(
                "task_done",
                slot_id=slot.slot_id,
                task_index=task_index,
                status="failed",
                source=str(task.source),
                output=str(task.output),
                error=result_detail,
                completed_equivalent_frames=completed_now,
                queue_equivalent_frames=queue_now,
            )
            return task, False, result_detail
        # Include retries, merging and any source-copy fallback, but not verification.
        elapsed_seconds = time.perf_counter() - processing_started
        elapsed_text = format_processing_time(elapsed_seconds)
        say(f"[落盘] {label} · {elapsed_text} -> {task.output}")
        kept_source = preservation_status == "kept"
        emit_event(
            "task_verification_start",
            elapsed_seconds=elapsed_seconds,
            slot_id=slot.slot_id,
            task_index=task_index,
            source=str(task.source),
            output=str(task.output),
            filename=task.label,
        )
        say(f"[校验] {label}：正在完整解码最终视频流（编码后端：{slot.gpu.backend_name}）")
        verification_devices = (slot.gpu, *(
            gpu for gpu in validation_gpus if gpu.index != slot.gpu.index and gpu.backend != "cpu"
        ))
        valid_output, validation_detail = validate_existing_output(
            task.output,
            task.info,
            ffprobe,
            ffmpeg,
            settings.codec,
            settings.resolution,
            settings.fps_value,
            controller,
            None if task.is_clip else task.source,
            verification_devices,
            task_key,
        )
        retained_output = False
        if (
            not valid_output and settings.non_strict_validation
            and task.output.is_file()
            and not controller.cancelled and not controller.task_cancelled(task_key)
        ):
            retained_output = request_output_retention(
                task, settings, ffprobe, validation_detail, controller
            )
        if controller.cancelled or controller.task_cancelled(task_key):
            remove_partial_output(task)
            say(f"[取消] {label}：输出校验已取消")
            detail = "批处理已取消" if controller.cancelled else "任务已取消 / 停止"
            completed_now, queue_now = updated_totals(None)
            emit_event(
                "task_done",
                slot_id=slot.slot_id,
                task_index=task_index,
                status="cancelled",
                source=str(task.source),
                output=str(task.output),
                completed_equivalent_frames=completed_now,
                queue_equivalent_frames=queue_now,
            )
            return task, False, detail
        if not valid_output:
            if not retained_output:
                remove_partial_output(task)
            method = "CPU" if slot.gpu.backend == "cpu" else "GPU"
            detail = f"编码完成，但最终输出未通过 {method} 校验：{validation_detail}"
            detail += f"；{elapsed_text}"
            detail += "；用户选择保留输出（校验未通过）" if retained_output else "；已删除未通过校验的输出"
            say(f"[失败] {label}\n{detail}")
            completed_now, queue_now = updated_totals("failed")
            emit_event(
                "task_done",
                slot_id=slot.slot_id,
                task_index=task_index,
                status="failed",
                source=str(task.source),
                output=str(task.output),
                error=detail,
                retained_output=retained_output,
                elapsed_seconds=elapsed_seconds,
                completed_equivalent_frames=completed_now,
                queue_equivalent_frames=queue_now,
            )
            return task, False, detail
        result_detail = (
            f"{result_detail}；{validation_detail}"
            if result_detail
            else validation_detail
        )
        result_detail += f"；{elapsed_text}"
        if source_timestamps is not None:
            try:
                apply_file_timestamps(task.output, source_timestamps)
            except OSError as exc:
                warn(f"{label}：无法保留源文件的创建/修改时间：{exc}")
                timestamp_detail = f"无法保留源文件时间戳：{exc}"
                result_detail = (
                    f"{result_detail}；{timestamp_detail}"
                    if result_detail else timestamp_detail
                )
        if kept_source:
            say(f"[保留原文件] {label}：{result_detail} -> {task.output}")
        else:
            say(f"[完成] {label} -> {task.output}")
        completed_now, queue_now = updated_totals("success")
        emit_event(
            "task_done",
            slot_id=slot.slot_id,
            task_index=task_index,
            status="success",
            source=str(task.source),
            output=str(task.output),
            input_size=task.source.stat().st_size if task.source.exists() else None,
            output_size=task.output.stat().st_size if task.output.exists() else None,
            kept_source=kept_source,
            elapsed_seconds=elapsed_seconds,
            detail=result_detail,
            completed_equivalent_frames=completed_now,
            queue_equivalent_frames=queue_now,
        )
        return task, True, result_detail
    detail = error_tail(stderr_text) or f"FFmpeg 退出码 {code}"
    say(f"[失败] {label}\n{detail}")
    completed_now, queue_now = updated_totals("failed")
    emit_event(
        "task_done",
        slot_id=slot.slot_id,
        task_index=task_index,
        status="failed",
        source=str(task.source),
        output=str(task.output),
        error=detail,
        completed_equivalent_frames=completed_now,
        queue_equivalent_frames=queue_now,
    )
    return task, False, detail


def run_slot(
    slot: EncoderSlot,
    settings: EncodeSettings,
    ffmpeg: str,
    affinity_enabled: bool,
    software_fallback: bool,
    controller: ProcessController,
    ffprobe: str = "ffprobe",
    validation_gpus: Sequence[GpuCapability] = (),
    segment_slots: tuple[EncoderSlot, ...] = (),
) -> list[tuple[VideoTask, bool, str]]:
    """Run one CLI encoder slot's static task list from first to last."""
    results: list[tuple[VideoTask, bool, str]] = []
    queue_equivalent_frames = sum(task_equivalent_frames(task, settings) for task in slot.tasks)
    completed_equivalent_frames = 0.0
    for task_index, task in enumerate(slot.tasks):
        view = QueueView(
            task_index=task_index,
            queue_total=len(slot.tasks),
            queue_equivalent_frames=queue_equivalent_frames,
            completed_equivalent_frames=completed_equivalent_frames,
            segment_slots=segment_slots,
        )
        result = encode_task(
            slot,
            task,
            settings,
            view,
            ffmpeg,
            affinity_enabled,
            software_fallback,
            controller,
            ffprobe,
            validation_gpus,
        )
        results.append(result)
        if "取消" not in result[2]:
            completed_equivalent_frames += task_equivalent_frames(task, settings)
    return results


def doctor(ffmpeg: str, ffprobe: str, nvidia_smi: str, gpus: Sequence[GpuCapability]) -> None:
    for executable, label in ((ffmpeg, "ffmpeg"), (ffprobe, "ffprobe")):
        if shutil.which(executable) is None and not Path(executable).is_file():
            raise TranscodeError(f"找不到 {label}：{executable}")
    for gpu in discover_encoding_devices(gpus, nvidia_smi):
        tested = [codec for codec in CPU_ENCODERS if probe_encoder(ffmpeg, gpu, codec)]
        say(f"  GPU {gpu.index}: {gpu.name} / {gpu.backend_name} | 试编码={','.join(tested) or '无'} "
            f"| 并行槽={gpu.encoder_engines}")
    available = available_ffmpeg_encoders(ffmpeg)
    say("  CPU 编码器：" + (", ".join(name for name in CPU_ENCODERS.values() if name in available) or "无"))


class DetailedHelpFormatter(
    argparse.ArgumentDefaultsHelpFormatter,
    argparse.RawDescriptionHelpFormatter,
):
    """Keep examples readable while still displaying argument defaults."""


def build_parser() -> argparse.ArgumentParser:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="""使用 NVIDIA NVENC、AMD AMF、Intel Quick Sync 或 CPU 并行压制 HEVC/AV1 视频。

码率模式：NVENC CQ-VBR（类似 CRF）
  * 使用 -rc vbr -cq N -b:v 0，不设置目标平均码率，也不设置最低码率。
  * CQ 越低质量越高、文件通常越大；CQ 越高压缩越强。
  * 只有显式传入 --maxrate 才设置峰值限制；省略时不会传 maxrate/bufsize。
  * 源平均码率只用于显示，绝不会拿来限制 VBR 视频的瞬时峰值。

默认行为：输出 HEVC；保持源分辨率、帧率和时间戳；复制音频、字幕和元数据。""",
        epilog="""常用示例：
  # 默认 HEVC、CQ 23、保持分辨率和帧率
  python CodecFoundry.pyw --cli a.mp4 b.mkv

  # AV1，质量更高；显式限制峰值为 20M
  python CodecFoundry.pyw --cli videos --recursive --codec av1 --cq 19 --maxrate 20M

  # HEVC，输出 1080p/30fps，统一放入 compressed 目录
  python CodecFoundry.pyw --cli a.mp4 b.mp4 --resolution 1920x1080 --fps 30 \\
      --output-dir compressed

  # 只查看 GPU/CPU 调度及最终 FFmpeg 命令
  python CodecFoundry.pyw --cli videos --recursive --dry-run

码率说明：
  源码率仅供计划信息显示。VBR 的平均码率不能代表复杂场景的瞬时需求，因此不会自动
  变成 maxrate。显式设置 --maxrate 后，--bufsize 默认等于 maxrate，即约一秒 VBV
  窗口。过低的 maxrate 可能使编码器无法达到指定 CQ 质量。

中断说明：
  Ctrl+C 会设置全局取消状态并终止全部活动 FFmpeg 进程组，不会继续队列中的下一个视频。

输出与覆盖：
  输出保留输入文件名，不再添加 _hevc/_av1；扩展名由 --container 决定。若输出会与源
  文件成为同一路径，则自动写入源目录下的 compressed 子目录，绝不原地覆盖源文件。
  已有输出会先比较编码、分辨率、帧率和时长，再用可用设备完整解码视频流：
  检查通过才跳过；损坏、无法硬件解码或时长不一致时自动覆盖重做。每次编码结束后还会对
  最终输出执行同样的 GPU 校验，校验失败的文件不会报告成功。--overwrite 只跳过已有输出
  预检，不会跳过编码后的最终校验。校验绝不回退到 CPU 软件视频解码。
  若源文件含 MP4 不兼容的音频或位图字幕，可改用 --container mkv。

进度与报告：
  GUI 分别显示每个 E 槽的当前文件、队列和总进度/ETA。队列及总 ETA 按 1080p 等效帧
  估算：帧数 × 输出像素数 / 1920 / 1080。每个槽使用最近 10 秒的平均速率，总 ETA 取
  所有槽队列 ETA 的最大值，进度每 0.5 秒更新。任务按等效工作量而非文件数分配。
  批处理完成或取消后都会生成 UTF-8 TXT 报告，包含逐文件状态、尺寸变化和总计 GB。
  GUI 每秒检查一次窗口比例；超宽窗口在右侧显示完整任务状态列表。关闭窗口时会先停止
  任务、等待资源释放、保存 GUI 日志，再退出。""",
        formatter_class=DetailedHelpFormatter,
    )
    parser.add_argument("inputs", nargs="*", help="一个或多个视频文件/目录；目录默认只扫描一层")
    parser.add_argument("--hlm", type=Path, help="读取 FlashCut HLM，并直接从其中记录的原片建立 HL 队列")
    parser.add_argument(
        "--hlm-job", action="append", default=[],
        help="只运行指定 HLM 任务 id；可重复传入，默认运行全部任务",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {CODECFOUNDRY_VERSION}")
    parser.add_argument(
        "--codec", choices=("hevc", "nvhevc", "av1"), default="hevc",
        help="输出编码；nvhevc 是 hevc 的别名，可省略（默认 HEVC）",
    )
    parser.add_argument(
        "--cq", type=float, default=23.0,
        help="CQ-VBR 目标质量，0=NVENC 自动；数值越低质量越高、体积通常越大",
    )
    parser.add_argument(
        "--maxrate", type=parse_bitrate,
        help="峰值码率上限，如 12M；只有显式传入才启用，省略表示无限制",
    )
    parser.add_argument(
        "--bufsize", type=parse_bitrate,
        help="VBV 缓冲大小；有有效 maxrate 时默认等于 maxrate（约一秒窗口）",
    )
    parser.add_argument(
        "--fps", type=parse_fps,
        help="输出帧率，例如 30、59.94、60000/1001；不传则保持源帧率和时间戳",
    )
    parser.add_argument(
        "--resolution", type=parse_resolution,
        help="输出宽x高，例如 1920x1080；不传则保持，不自动维持宽高比",
    )
    parser.add_argument(
        "--preset", choices=tuple(f"p{i}" for i in range(1, 8)), default="p7",
        help="NVENC 速度/质量预设；p1 最快，p7 最慢且质量最高",
    )
    parser.add_argument("--lookahead", type=int, default=20, help="码率控制前瞻帧数，范围 0-32")
    parser.add_argument(
        "--multipass", choices=("disabled", "qres", "fullres"), default="fullres",
        help="NVENC 每帧分析：关闭、四分之一分辨率首遍、全分辨率双遍",
    )
    parser.add_argument(
        "--gpu-config", type=Path, default=ensure_app_gpu_config(),
        help="GPU 编码/解码能力与编码核心数量 JSON",
    )
    parser.add_argument("--gpu", type=int, action="append", help="仅使用此 GPU index；可重复传入")
    parser.add_argument(
        "--backend", choices=("auto", *BACKENDS, "cpu"), default="auto",
        help="自动使用可用硬件，或选择 NVENC / AMF / Quick Sync / CPU",
    )
    parser.add_argument("--disable-backend", choices=BACKENDS, action="append", default=[],
                        help="禁用一个硬件编码后端，可重复指定")
    parser.add_argument("--allow-cpu", action="store_true", help="允许回退到纯 CPU 编解码")
    parser.add_argument("--output-dir", type=Path, help="统一输出目录；不传则与各输入同目录")
    parser.add_argument(
        "--container", choices=("mkv", "mp4"), default="mp4",
        help="输出容器；MP4 更通用，MKV 更适合原样保留各种音频/字幕流",
    )
    parser.add_argument("--no-subtitles", action="store_true", help="不映射、不复制字幕流")
    parser.add_argument("--recursive", action="store_true", help="递归扫描输入目录中的视频")
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已有输出文件")
    parser.add_argument(
        "--no-cpu-affinity", action="store_true",
        help="关闭并行 FFmpeg 进程的互斥逻辑核心组分配",
    )
    parser.add_argument(
        "--no-software-fallback", action="store_true",
        help="禁止硬件解码失败后切换 CPU 解码，并禁用自动 CPU 编码回退",
    )
    parser.add_argument(
        "--no-best-output", action="store_true",
        help="编码结果大于源文件时关闭另一编码格式择优，直接复制源文件",
    )
    parser.add_argument(
        "--non-strict-validation", action="store_true",
        help="最终校验失败时由 GUI 弹窗选择是否保留输出；无 GUI 时仍按严格模式处理",
    )
    parser.add_argument(
        "--no-parallel-single-video", action="store_true",
        help="关闭单视频多引擎分段并行",
    )
    parser.add_argument(
        "--parallel-threshold-minutes", type=int, default=DEFAULT_PARALLEL_MINUTES,
        help="单路测速 5 秒后，预计整片编码超过此分钟数时分段（默认 3）",
    )
    parser.add_argument(
        "--encoder-hyperthread", action="store_true",
        help="编码核心超线程：为每个实际 NVENC 编码引擎安排多个并发任务",
    )
    parser.add_argument(
        "--hyperthread-mode", choices=("multiplier", "input"), default="multiplier",
        help="超线程模式：multiplier 固定 x2；input 使用额外槽数量",
    )
    parser.add_argument(
        "--hyperthread-extra", type=int, choices=range(1, 5), default=1,
        help="输入数量模式下，每张显卡额外增加的并发槽数量（1-4）",
    )
    parser.add_argument("--dry-run", action="store_true", help="探测并显示调度/命令，但不执行编码")
    parser.add_argument(
        "--debug-progress", action="store_true",
        help="GUI 调试：即使不足四个活动槽也强制显示 E0-E3 进度卡",
    )
    parser.add_argument("--doctor", action="store_true", help="检测 FFmpeg、编码设备与实际试编码能力")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg 可执行文件名或路径")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe 可执行文件名或路径")
    parser.add_argument("--nvidia-smi", default="nvidia-smi", help="nvidia-smi 可执行文件名或路径")
    return parser


@dataclass
class JobPlan:
    """A fully validated, probed batch ready for slot assignment."""

    tasks: list[VideoTask]
    skipped_tasks: list[VideoTask]
    all_tasks: list[VideoTask]
    settings: EncodeSettings
    usable_gpus: list[GpuCapability]
    output_dir: Path | None
    codec: str
    container: str


def task_plan_item(task: VideoTask, settings: EncodeSettings) -> dict[str, object]:
    width, height, output_fps = task_output_geometry(task, settings)
    return {
        "source": str(task.source),
        "output": str(task.output),
        "filename": task.label,
        "source_container": task.source.suffix.lstrip(".") or "未知",
        "source_width": task.info.width,
        "source_height": task.info.height,
        "source_fps": task.info.fps,
        "input_codec": task.info.codec,
        "input_size": task_input_size(task) or None,
        "total_frames": task_total_frames(task, settings),
        "equivalent_frames": task_equivalent_frames(task, settings),
        "width": width,
        "height": height,
        "fps": output_fps,
        "duration": task.info.duration,
        "external_id": task.external_id,
    }


def plan_cli_job(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    raw_argv: Sequence[str],
    controller: ProcessController | None = None,
) -> JobPlan:
    """Validate a parsed CLI request, probe inputs and build the real task list.

    The argument namespace is updated in place (HLM defaults, resolved FFmpeg
    paths), so both the CLI ``main`` and the GUI live scheduler reuse the exact
    same planning behaviour.  ``parser.error`` remains the validation exit path.
    """

    def option_present(name: str) -> bool:
        return any(argument == name or argument.startswith(f"{name}=") for argument in raw_argv)

    if args.hlm and args.inputs:
        parser.error("--hlm 不能与普通视频/目录输入混用")
    if args.hlm_job and not args.hlm:
        parser.error("--hlm-job 必须与 --hlm 一起使用")
    hlm_document: dict | None = None
    if args.hlm:
        args.hlm = args.hlm.expanduser().resolve()
        hlm_document = load_hlm_document(args.hlm)
        defaults = hlm_processing_defaults(hlm_document, args.hlm)
        if not option_present("--codec"):
            args.codec = defaults["codec"]
        if not option_present("--container"):
            args.container = defaults["container"]
        if not option_present("--output-dir"):
            args.output_dir = defaults["output_dir"]
        if not option_present("--overwrite"):
            args.overwrite = defaults["overwrite"]
        if not option_present("--no-subtitles"):
            args.no_subtitles = not defaults["copy_subtitles"]
    elif not args.inputs:
        parser.error("至少需要一个输入文件/目录或 --hlm（也可使用 --doctor）")
    if args.parallel_threshold_minutes < 1:
        parser.error("--parallel-threshold-minutes 必须为正整数")
    if not 0 <= args.cq <= 51:
        parser.error("--cq 必须在 0 到 51 之间")
    if not 0 <= args.lookahead <= 32:
        parser.error("--lookahead 必须在 0 到 32 之间")
    codec = "hevc" if args.codec == "nvhevc" else args.codec
    args.ffmpeg, args.ffprobe = resolve_ffmpeg_toolchain(
        args.ffmpeg,
        args.ffprobe,
        explicit_ffmpeg=option_present("--ffmpeg"),
        explicit_ffprobe=option_present("--ffprobe"),
    )
    gpus = load_encoding_gpu_config(args.gpu_config.resolve())
    enabled = set(BACKENDS) - set(args.disable_backend)
    devices = (
        [gpu for gpu in discover_encoding_devices(gpus, args.nvidia_smi) if gpu.backend in enabled]
        if enabled and args.backend != "cpu" else []
    )
    if args.gpu is not None:
        selected = set(args.gpu)
        devices = [gpu for gpu in devices if gpu.index in selected
                   and args.backend in {"auto", gpu.backend}]
        missing = selected - {gpu.index for gpu in devices}
        if missing:
            raise TranscodeError(f"指定的 GPU 不可用：{sorted(missing)}")
    usable_gpus = prepare_encoding_devices(
        args.ffmpeg, devices, codec, args.backend, args.allow_cpu and not args.no_software_fallback, controller,
    )
    verification_devices = [gpu for gpu in usable_gpus if gpu.backend != "cpu"] or usable_gpus

    output_dir = args.output_dir.expanduser().resolve() if args.output_dir else None
    fps_text, fps_value = args.fps if args.fps else (None, None)
    settings = EncodeSettings(
        codec=codec,
        maxrate=args.maxrate,
        bufsize=args.bufsize,
        fps_text=fps_text,
        fps_value=fps_value,
        resolution=args.resolution,
        cq=args.cq,
        preset=args.preset,
        lookahead=args.lookahead,
        multipass=args.multipass,
        overwrite=args.overwrite,
        copy_subtitles=not args.no_subtitles,
        prefer_smaller_output=not args.no_best_output,
        non_strict_validation=args.non_strict_validation,
        parallel_single_video=not args.no_parallel_single_video,
        parallel_threshold_minutes=args.parallel_threshold_minutes,
    )
    if hlm_document is not None:
        all_tasks = make_hlm_tasks(
            hlm_document,
            args.hlm,
            output_dir,
            codec,
            args.container,
            args.ffprobe,
            args.ffmpeg,
            args.overwrite,
            controller,
            settings.resolution,
            settings.fps_value,
            verification_devices,
            args.hlm_job,
        )
    else:
        inputs = expand_inputs(args.inputs, args.recursive)
        all_tasks = make_tasks(
            inputs,
            output_dir,
            codec,
            args.container,
            args.ffprobe,
            args.ffmpeg,
            args.overwrite,
            controller,
            settings.resolution,
            settings.fps_value,
            verification_devices,
        )
    skipped_tasks = [task for task in all_tasks if task.skip_reason]
    tasks = [task for task in all_tasks if not task.skip_reason]
    for task in skipped_tasks:
        suffix = (
            ""
            if str(task.skip_reason).startswith("源视频无法读取")
            else "；使用 --overwrite 可重新压制"
        )
        say(f"[跳过] {task.label}：{task.skip_reason}：{task.output}{suffix}")
    for task in all_tasks:
        if task.overwrite_existing:
            warn(
                f"[重做] {task.label}：已有输出未通过有效性检查，"
                f"将自动覆盖：{task.replacement_reason}"
            )
    return JobPlan(
        tasks=tasks,
        skipped_tasks=skipped_tasks,
        all_tasks=all_tasks,
        settings=settings,
        usable_gpus=usable_gpus,
        output_dir=output_dir,
        codec=codec,
        container=args.container,
    )


def main(
    argv: Sequence[str] | None = None,
    controller: ProcessController | None = None,
    *,
    standalone_launch: bool = False,
) -> int:
    parser = build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = parser.parse_args(raw_argv)

    controller = controller or ProcessController()
    workers: list[threading.Thread] = []
    previous_signal_handlers: dict[int, object] = {}

    if threading.current_thread() is threading.main_thread():
        def handle_cancel_signal(signum, _frame) -> None:
            first_request = not controller.cancelled
            controller.cancel_event.set()
            if first_request:
                say("\n[取消] 收到 Ctrl+C，正在停止全部 FFmpeg 进程和待处理任务……")
            # Keep the signal handler itself short and safe. A second key press skips
            # the graceful wait and immediately reaches the force-kill fallback.
            grace = 1.0 if first_request else 0.0
            threading.Thread(
                target=controller.cancel,
                kwargs={"grace_seconds": grace},
                daemon=True,
            ).start()

        signals = [signal.SIGINT]
        if os.name == "nt" and hasattr(signal, "SIGBREAK"):
            signals.append(signal.SIGBREAK)
        for handled_signal in signals:
            previous_signal_handlers[handled_signal] = signal.getsignal(handled_signal)
            signal.signal(handled_signal, handle_cancel_signal)
    try:
        if args.doctor:
            gpus = load_encoding_gpu_config(args.gpu_config.resolve())
            args.ffmpeg, args.ffprobe = resolve_ffmpeg_toolchain(
                args.ffmpeg,
                args.ffprobe,
                explicit_ffmpeg=any(
                    argument == "--ffmpeg" or argument.startswith("--ffmpeg=")
                    for argument in raw_argv
                ),
                explicit_ffprobe=any(
                    argument == "--ffprobe" or argument.startswith("--ffprobe=")
                    for argument in raw_argv
                ),
            )
            doctor(args.ffmpeg, args.ffprobe, args.nvidia_smi, gpus)
            return 0
        plan = plan_cli_job(parser, args, raw_argv, controller)
        tasks = plan.tasks
        skipped_tasks = plan.skipped_tasks
        all_tasks = plan.all_tasks
        settings = plan.settings
        usable_gpus = plan.usable_gpus
        codec = plan.codec
        output_dir = plan.output_dir
        slots = create_slots(
            usable_gpus,
            codec,
            args.encoder_hyperthread,
            args.hyperthread_mode,
            args.hyperthread_extra,
        )
        active_slots = schedule_tasks(tasks, slots, settings)
        segment_slots = parallel_video_slots(all_tasks, slots, settings)
        if segment_slots and active_slots:
            # Static scheduling normally numbers only the non-empty slots.
            leader = active_slots[0]
            segment_slots = (leader, *(s for s in segment_slots if s is not leader))
            assign_slot_cores(segment_slots)
        if standalone_launch and not args.dry_run:
            report_startup()

        ordered_tasks: list[dict[str, object]] = []
        max_queue = max((len(slot.tasks) for slot in active_slots), default=0)
        for queue_index in range(max_queue):
            for slot in sorted(active_slots, key=lambda item: item.slot_id):
                if queue_index < len(slot.tasks):
                    ordered_tasks.append(
                        {
                            **task_plan_item(slot.tasks[queue_index], settings),
                            "slot_id": slot.slot_id,
                        }
                    )

        plan_slots = []
        for slot in active_slots:
            plan_slots.append(
                {
                    "slot_id": slot.slot_id,
                    "gpu_index": slot.gpu.index,
                    "engine": slot.engine,
                    "cpu_ids": list(slot.cpu_ids),
                    "queue_equivalent_frames": sum(
                        task_equivalent_frames(task, settings) for task in slot.tasks
                    ),
                    "tasks": [task_plan_item(task, settings) for task in slot.tasks],
                }
            )
        emit_event(
            "plan",
            slots=plan_slots,
            ordered_tasks=ordered_tasks,
            display_slots=max(4 if args.debug_progress else 0, len(active_slots)),
            total_equivalent_frames=sum(
                task_equivalent_frames(task, settings) for task in tasks
            ),
            task_count=len(tasks),
            skipped_count=len(skipped_tasks),
            skipped_tasks=[task_plan_item(task, settings) for task in skipped_tasks],
        )
        emit_event("status", text=f"任务已安排，正在启动 {len(active_slots)} 个编码槽……")

        say(
            f"计划：编码 {len(tasks)} 个，跳过 {len(skipped_tasks)} 个，"
            f"{len(active_slots)}/{len(slots)} 个并行编码槽，"
            f"{codec.upper()} CQ-VBR CQ={args.cq:g}，目标/最低码率未设置"
        )
        for slot in active_slots:
            queue_work = sum(task_equivalent_frames(task, settings) for task in slot.tasks)
            say(
                f"  E{slot.slot_id} | {slot.gpu.name} / {slot.gpu.backend_name} {slot.engine + 1} | "
                f"CPU {','.join(map(str, slot.cpu_ids))} | {len(slot.tasks)} 个任务 | "
                f"1080p 等效 {queue_work:,.0f} 帧"
            )
            for task in slot.tasks:
                decode_mode = "GPU" if slot.gpu.can_decode(task.info.codec) else "CPU"
                maxrate, _ = effective_rate_limit(task, settings)
                source_rate = format_bitrate(task.info.bitrate) if task.info.bitrate else "未知"
                rate_limit = format_bitrate(maxrate) if maxrate else "无限制"
                say(
                    f"    {task.source.name} [{task.info.codec.upper()} -> {codec.upper()}，"
                    f"{decode_mode} 解码，源码率 {source_rate}，有效 maxrate {rate_limit}]"
                )
                if args.dry_run:
                    command = build_ffmpeg_command(
                        task, slot.gpu, settings, args.ffmpeg, slot.gpu.can_decode(task.info.codec)
                    )
                    say(f"    $ {command_text(command)}")
        if args.dry_run:
            return 0

        started_at = datetime.now()
        result_queue: queue.Queue[list[tuple[VideoTask, bool, str]]] = queue.Queue()
        def worker(slot: EncoderSlot) -> None:
            result_queue.put(
                run_slot(
                    slot,
                    settings,
                    args.ffmpeg,
                    not args.no_cpu_affinity,
                    not args.no_software_fallback,
                    controller,
                    args.ffprobe,
                    usable_gpus,
                    segment_slots,
                )
            )

        for slot in active_slots:
            thread = threading.Thread(target=worker, args=(slot,), daemon=True)
            workers.append(thread)
            thread.start()
        # Timed joins keep the main thread responsive to one Ctrl+C on Windows.
        while any(thread.is_alive() for thread in workers):
            for thread in workers:
                thread.join(timeout=0.2)

        results: list[tuple[VideoTask, bool, str]] = [
            (task, False, f"跳过：{task.skip_reason}") for task in skipped_tasks
        ]
        while not result_queue.empty():
            results.extend(result_queue.get())
        succeeded = [item for item in results if item[1]]
        cancelled = [item for item in results if not item[1] and "取消" in item[2]]
        skipped = [item for item in results if not item[1] and item[2].startswith("跳过：")]
        failed = [
            item for item in results
            if not item[1] and "取消" not in item[2] and not item[2].startswith("跳过：")
        ]
        report_paths, report_errors = write_batch_compression_reports(
            all_tasks,
            results,
            settings,
            started_at,
            datetime.now(),
        )
        report_path = report_paths[0] if report_paths else None
        for failed_report in report_errors:
            emit_event("report_save_failed", **failed_report)
        if report_path:
            emit_event("report", path=str(report_path), paths=[str(path) for path in report_paths])
        say(
            f"汇总：成功 {len(succeeded)}，失败 {len(failed)}，"
            f"取消 {len(cancelled)}，跳过 {len(skipped)}"
        )
        emit_event(
            "batch_done",
            success=len(succeeded),
            failed=len(failed),
            cancelled=len(cancelled),
            skipped=len(skipped),
            report_path=str(report_path) if report_path else None,
            report_paths=[str(path) for path in report_paths],
            report_errors=report_errors,
            failed_details=[f"{item[0].source.name}：{item[2]}" for item in failed],
        )
        if controller.cancelled:
            if report_path:
                say("批处理已全部取消，没有继续启动后续视频；压缩报告已写入。")
            else:
                say("批处理已全部取消，没有继续启动后续视频；压缩报告写入失败。")
            return 130
        return 1 if failed else 0
    except TranscodeError as exc:
        if OUTPUT_CALLBACK is not None or sys.stderr is None:
            say(f"错误：{exc}")
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        say("\n[取消] 收到 Ctrl+C，正在停止全部 FFmpeg 进程和待处理任务……")
        try:
            controller.cancel()
        except KeyboardInterrupt:
            controller.cancel(grace_seconds=0)
        deadline = time.monotonic() + 5
        for thread in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        say("[取消] 全部编码任务已停止。")
        return 130
    finally:
        for handled_signal, previous_handler in previous_signal_handlers.items():
            signal.signal(handled_signal, previous_handler)


from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QRect,
    Qt,
    QTimer,
    QUrl,
    Signal,
    QObject,
)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPalette
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


APP_NAME = "CodecFoundry"
APP_VERSION = CODECFOUNDRY_VERSION
APP_TITLE = f"{APP_NAME} v{APP_VERSION}"
APP_ICON_PATH = Path(__file__).resolve().parent / "zxtdu-a9102-001.dll"
AUTHOR_NAME = "Bilibili@O-TREE"
AUTHOR_URL = "https://space.bilibili.com/668497683/"
AUTHOR_GITHUB_URL = "https://github.com/YCTS-otree/"
_DATA_DIR_OVERRIDE = os.environ.get("CODECFOUNDRY_DATA_DIR")
_ROAMING_ROOT = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
APP_DATA_DIR = (
    Path(_DATA_DIR_OVERRIDE).expanduser()
    if _DATA_DIR_OVERRIDE
    else _ROAMING_ROOT / APP_NAME
)
APP_LOG_DIR = APP_DATA_DIR / "logs"
APP_LOG_PATH = APP_LOG_DIR / "CodecFoundry.log"
APP_SETTINGS_PATH = APP_DATA_DIR / "settings.json"
APP_GPU_CONFIG_PATH = APP_DATA_DIR / "gpus.json"
APP_PAUSED_BATCH_PATH = APP_DATA_DIR / "paused_batch.json"
PAUSED_BATCH_FORMAT_VERSION = 1
INSTALL_GPU_CONFIG_PATH = Path(__file__).resolve().parent / "gpus.json"


def write_paused_batch_state(document: dict[str, object]) -> None:
    """Atomically replace the one permitted resumable-batch snapshot."""
    payload = dict(document)
    payload["format_version"] = PAUSED_BATCH_FORMAT_VERSION
    payload["incomplete"] = True
    write_text_atomically(
        APP_PAUSED_BATCH_PATH,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


def load_paused_batch_state() -> dict[str, object] | None:
    """Return a validated incomplete snapshot, leaving corrupt files untouched."""
    try:
        document = json.loads(APP_PAUSED_BATCH_PATH.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        warn(f"暂停文件无法读取：{APP_PAUSED_BATCH_PATH}：{exc}")
        return None
    if not isinstance(document, dict) or document.get("incomplete") is not True:
        return None
    if document.get("format_version") != PAUSED_BATCH_FORMAT_VERSION:
        warn(f"暂停文件版本不受支持：{document.get('format_version')}")
        return None
    resume_argv = document.get("resume_argv")
    records = document.get("records")
    if (
        not isinstance(resume_argv, list)
        or not resume_argv
        or not all(isinstance(item, str) for item in resume_argv)
        or not isinstance(records, list)
        or not all(isinstance(item, dict) for item in records)
    ):
        warn("暂停文件缺少有效的恢复参数或任务列表")
        return None
    return document


def remove_paused_batch_state() -> None:
    APP_PAUSED_BATCH_PATH.unlink(missing_ok=True)


def ensure_app_gpu_config() -> Path:
    """Seed the writable per-user GPU database from the installed copy."""
    if APP_GPU_CONFIG_PATH.is_file():
        return APP_GPU_CONFIG_PATH
    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(INSTALL_GPU_CONFIG_PATH, APP_GPU_CONFIG_PATH)
        say(f"[GPU] 已将初始能力字典复制到：{APP_GPU_CONFIG_PATH}")
    except OSError as exc:
        raise TranscodeError(f"无法初始化 GPU 配置 {APP_GPU_CONFIG_PATH}：{exc}") from exc
    return APP_GPU_CONFIG_PATH

# ======================================================================
# FFmpeg / ffprobe runtime provisioning
#
# Resolution order: CodecFoundry's own install under %APPDATA%\CodecFoundry\ffmpeg,
# then a FlashCut / DJI DPVC install under %APPDATA%, then the system PATH, and
# finally a fresh download.  GitHub (GyanD/codexffmpeg) and the Gitee mirror are
# requested concurrently and the fastest complete download wins; gyan.dev is only
# a last resort.  Anything older than 5.1 cannot parse ``-fps_mode``.
# ======================================================================

MIN_FFMPEG_VERSION = (5, 1)
FFMPEG_INSTALL_DIR = APP_DATA_DIR / "ffmpeg"
FFMPEG_GITHUB_RELEASES_API = (
    "https://api.github.com/repos/GyanD/codexffmpeg/releases/latest"
)
FFMPEG_GITEE_RELEASES_API = (
    "https://gitee.com/api/v5/repos/otreee/ffmpeg_build/releases/latest"
)
FFMPEG_GYAN_FALLBACK_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.7z"
FFMPEG_GITHUB_PAGE = "https://github.com/GyanD/codexffmpeg/releases"
FFMPEG_GITEE_PAGE = "https://gitee.com/otreee/ffmpeg_build/releases"
FFMPEG_EXTERNAL_APP_DIRS = ("FlashCut", "DJI-DPVC", "DJI DPVC", "DJI_DPVC")
FFMPEG_DOWNLOAD_RETRIES = 2
FFMPEG_INSTALL_RETRY_SECONDS = 10 * 60

_ffmpeg_runtime_lock = threading.Lock()
_ffmpeg_runtime_cache: tuple[Path, Path] | None = None
_ffmpeg_installed_this_run = False


class _DownloadAborted(Exception):
    """A racing download lost to a faster source."""


def _ffmpeg_binary_names() -> tuple[str, str]:
    suffix = ".exe" if os.name == "nt" else ""
    return f"ffmpeg{suffix}", f"ffprobe{suffix}"


def _tool_version_tuple(executable: Path | str) -> tuple[int, int, int, int] | None:
    try:
        completed = run_captured_text([str(executable), "-version"])
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    lines = completed.stdout.splitlines()
    first_line = lines[0] if lines else ""
    version = _version_tuple(first_line)
    if version is not None:
        return version
    # gyan.dev git builds carry no dotted version:
    # "ffmpeg version git-2026-02-09-9bfa1635ae-essentials_build-..." -> use the date.
    match = re.search(r"\bgit-(\d{4})-(\d{2})-(\d{2})-", first_line)
    if match:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)), 0)
    return None


def _tool_supports_fps_mode(executable: Path | str) -> bool:
    """Capability fallback: parseable version missing → ask the binary itself."""
    try:
        completed = run_captured_text([str(executable), "-hide_banner", "-h", "full"])
    except OSError:
        return False
    return completed.returncode == 0 and "-fps_mode" in completed.stdout


def ffmpeg_version_ok(executable: Path | str) -> bool:
    """Return True when the executable runs and is new enough for -fps_mode."""
    version = _tool_version_tuple(executable)
    if version is not None:
        if version[0] >= 1900:
            # git-build date tuple (e.g. git-2026-02-09): 5.1 shipped 2022-07.
            return version >= (2022, 7, 1, 0)
        return version >= MIN_FFMPEG_VERSION
    # No parseable version string: fall back to the actual capability check so
    # an already-installed valid build never triggers a pointless download.
    return _tool_supports_fps_mode(executable)


def _emit_ffmpeg_setup(
    stage: str,
    name: str = "",
    detail: str = "",
    done: int = 0,
    total: int = 0,
    speed: float = 0.0,
    eta: float | None = None,
) -> None:
    payload: dict[str, object] = {"stage": stage, "name": name, "detail": detail}
    if stage == "download":
        payload["done"] = done
        payload["total"] = total
        payload["progress"] = (done / total) if total > 0 else None
        payload["speed"] = speed
        payload["eta"] = eta
        emit_event("ffmpeg_setup", **payload)
        percent = f" {done / total * 100:.0f}%" if total > 0 else ""
        eta_text = f" · 剩余 {int(eta)}s" if eta else ""
        say(
            f"[FFmpeg] 正在下载 {name} …{percent}"
            f" · {format_file_size(speed)}/s{eta_text}"
        )
    else:
        emit_event("ffmpeg_setup", **payload)
        if detail:
            say(f"[FFmpeg] {detail}")


def _download_archive(
    url: str,
    save_path: Path,
    retries: int = FFMPEG_DOWNLOAD_RETRIES,
    progress_callback=None,
    abort_event: threading.Event | None = None,
    label: str | None = None,
    referer: str | None = None,
) -> bool:
    """Download one archive to ``save_path`` via a ``.part`` temp file.

    Interrupted downloads leave only ``*.part`` files, which are deleted before
    the next attempt; ``abort_event`` lets a racing download cancel its peers.
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
    }
    if referer:
        headers["Referer"] = referer
    display_name = label or save_path.name
    part_path = save_path.with_name(save_path.name + ".part")
    for attempt in range(1, retries + 1):
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass
        downloaded = 0
        started = time.monotonic()
        last_tick = started
        last_bytes = 0
        speed = 0.0
        try:
            request = Request(url, headers=headers)
            with urlopen(request, timeout=60) as response, open(part_path, "wb") as output:
                total_size = int(response.headers.get("Content-Length") or 0)
                while True:
                    chunk = response.read(128 * 1024)
                    if not chunk:
                        break
                    if abort_event is not None and abort_event.is_set():
                        raise _DownloadAborted()
                    output.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_tick >= 0.25:
                        speed = (downloaded - last_bytes) / max(0.001, now - last_tick)
                        last_bytes = downloaded
                        last_tick = now
                        eta = (
                            (total_size - downloaded) / speed
                            if total_size > 0 and speed > 0
                            else None
                        )
                        if progress_callback:
                            progress_callback(
                                "download", display_name, downloaded, total_size, speed, eta
                            )
            os.replace(part_path, save_path)
            if progress_callback:
                progress_callback("download", display_name, downloaded, total_size, speed, None)
            return True
        except _DownloadAborted:
            warn(f"[FFmpeg] 已放弃较慢的下载源：{display_name}")
            return False
        except Exception as exc:
            warn(f"[FFmpeg] 下载失败（第 {attempt}/{retries} 次）：{url}：{exc}")
            try:
                part_path.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt >= retries:
                return False
            time.sleep(min(2 ** attempt, 10))
    return False


def _find_file_in_tree(search_root: Path, file_name: str) -> Path | None:
    try:
        for root, _directories, files in os.walk(search_root):
            if file_name in files:
                return Path(root) / file_name
    except OSError:
        return None
    return None


def _find_external_ffmpeg() -> tuple[Path, Path] | None:
    """Reuse FlashCut / DJI DPVC's FFmpeg under %APPDATA%, then the system PATH."""
    ffmpeg_name, ffprobe_name = _ffmpeg_binary_names()
    appdata_root = Path(
        os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")
    )
    for dir_name in FFMPEG_EXTERNAL_APP_DIRS:
        root = appdata_root / dir_name
        if not root.is_dir():
            continue
        ffmpeg = _find_file_in_tree(root, ffmpeg_name)
        ffprobe = _find_file_in_tree(root, ffprobe_name)
        if (
            ffmpeg is not None
            and ffprobe is not None
            and ffmpeg_version_ok(ffmpeg)
            and ffmpeg_version_ok(ffprobe)
        ):
            say(f"[FFmpeg] 复用 {dir_name} 自带的 FFmpeg：{ffmpeg.parent}")
            return ffmpeg, ffprobe
        warn(f"[FFmpeg] {dir_name} 目录存在，但其中的 FFmpeg 缺失或版本过旧，已跳过")
    path_ffmpeg = shutil.which("ffmpeg")
    path_ffprobe = shutil.which("ffprobe")
    if (
        path_ffmpeg
        and path_ffprobe
        and ffmpeg_version_ok(path_ffmpeg)
        and ffmpeg_version_ok(path_ffprobe)
    ):
        say(f"[FFmpeg] 使用系统 PATH 中的 FFmpeg：{Path(path_ffmpeg).parent}")
        return Path(path_ffmpeg), Path(path_ffprobe)
    return None


@dataclass
class FfmpegSource:
    key: str
    label: str
    archives: list[tuple[str, str]]  # (file name, url)


def _parse_github_ffmpeg_assets() -> list[tuple[str, str]] | None:
    """Auto-parse the latest GyanD/codexffmpeg release assets from GitHub."""
    data = _fetch_update_json(
        FFMPEG_GITHUB_RELEASES_API,
        UPDATE_RELEASE_TIMEOUT,
        accept_header="application/vnd.github+json",
    )
    if not data:
        return None
    assets = data.get("assets")
    if not isinstance(assets, list):
        return None
    primary: tuple[str, str] | None = None
    fallback: tuple[str, str] | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name or not url:
            continue
        lower = name.lower()
        if not lower.endswith((".zip", ".7z")):
            continue
        if fallback is None:
            fallback = (name, url)
        if "full_build" in lower:
            primary = (name, url)
            break
    chosen = primary or fallback
    return [chosen] if chosen else None


def _parse_gitee_ffmpeg_assets() -> list[tuple[str, str]] | None:
    """Auto-parse the latest otreee/ffmpeg_build release assets from Gitee.

    Only ffmpeg/ffprobe archives are kept; anything else (e.g. ffplay.zip) is
    ignored — CodecFoundry needs exactly these two binaries.
    """
    data = _fetch_update_json(FFMPEG_GITEE_RELEASES_API, UPDATE_RELEASE_TIMEOUT)
    if not data:
        return None
    assets = data.get("assets")
    if not isinstance(assets, list):
        return None
    result: list[tuple[str, str]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        lower = name.lower()
        if (
            name
            and url
            and lower.endswith((".zip", ".7z"))
            and (lower.startswith("ffmpeg") or lower.startswith("ffprobe"))
        ):
            result.append((name, url))
    return result or None


def _extract_with_native_tool(
    tool: str, archive_path: Path, extract_dir: Path, abort_event: threading.Event | None
) -> bool:
    """Run a native (multithreaded) extractor with abort support and no console."""
    tool_name = Path(tool).name.lower()
    if "tar" in tool_name:
        command = [tool, "-xf", str(archive_path), "-C", str(extract_dir)]
    else:
        command = [tool, "x", str(archive_path), f"-o{extract_dir}", "-y"]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=windows_creation_flags(),
        )
    except OSError as exc:
        warn(f"[FFmpeg] 无法启动 {tool}：{exc}")
        return False
    while process.poll() is None:
        if abort_event is not None and abort_event.is_set():
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=5,
                        creationflags=windows_creation_flags(),
                    )
                process.kill()
            except (OSError, subprocess.TimeoutExpired):
                pass
            return False
        time.sleep(0.1)
    return process.returncode == 0


def _extract_archive(
    archive_path: Path,
    extract_dir: Path,
    abort_event: threading.Event | None = None,
) -> bool:
    extract_dir.mkdir(parents=True, exist_ok=True)
    # Prefer a native extractor for BOTH formats: 7-Zip / bsdtar are
    # multithreaded and dramatically faster than the pure-Python paths.
    seven_zip = shutil.which("7z") or shutil.which("7za")
    if seven_zip:
        if _extract_with_native_tool(seven_zip, archive_path, extract_dir, abort_event):
            return True
        warn(f"[FFmpeg] 7z 解压 {archive_path.name} 失败，尝试其他方式")
    if archive_path.suffix.lower() == ".7z":
        tar_tool = shutil.which("tar")
        if tar_tool:
            if _extract_with_native_tool(tar_tool, archive_path, extract_dir, abort_event):
                return True
            warn("[FFmpeg] tar 解压失败，尝试 py7zr")
        try:
            import py7zr  # type: ignore
        except ImportError:
            warn("[FFmpeg] 无法解压 .7z：需要 7-Zip、系统 tar 或 py7zr")
            return False
        try:
            with py7zr.SevenZipFile(archive_path, mode="r") as archive:
                archive.extractall(extract_dir)
            return True
        except Exception as exc:
            warn(f"[FFmpeg] py7zr 解压失败：{exc}")
            return False
    # Plain zip without a native tool: manual member loop with big buffers,
    # abort-aware and much faster than extractall's small-copy default.
    try:
        with ZipFile(archive_path) as zip_file:
            for member in zip_file.infolist():
                if abort_event is not None and abort_event.is_set():
                    return False
                target = extract_dir / member.filename
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zip_file.open(member) as source, open(target, "wb") as output:
                    while True:
                        chunk = source.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        if abort_event is not None and abort_event.is_set():
                            return False
        return True
    except (OSError, BadZipFile) as exc:
        warn(f"[FFmpeg] 解压 {archive_path.name} 失败：{exc}")
        return False


def _archive_readable(archive_path: Path) -> bool:
    """A listing succeeds on intact archives; corrupt/partial ones fail."""
    if not archive_path.is_file() or archive_path.stat().st_size <= 0:
        return False
    try:
        if archive_path.suffix.lower() == ".7z":
            seven_zip = shutil.which("7z") or shutil.which("7za")
            if seven_zip:
                completed = run_captured_text([seven_zip, "l", str(archive_path)])
                return completed.returncode == 0
            try:
                import py7zr  # type: ignore
            except ImportError:
                return False
            with py7zr.SevenZipFile(archive_path, mode="r") as archive:
                archive.getnames()
            return True
        with ZipFile(archive_path) as zip_file:
            zip_file.infolist()
        return True
    except Exception:
        return False


def _cleanup_stale_downloads(install_dir: Path) -> None:
    """Remove partial downloads; keep finished archives so extraction resumes."""
    for pattern in ("*.part", "*.zip", "*.7z"):
        for stale in install_dir.glob(pattern):
            try:
                stale.unlink()
            except OSError:
                pass
    for work_dir in install_dir.glob(".dl-*"):
        if not work_dir.is_dir():
            continue
        for partial in work_dir.glob("*.part"):
            try:
                partial.unlink()
            except OSError:
                pass
        shutil.rmtree(work_dir / "extracted", ignore_errors=True)


def _ffmpeg_progress(
    callback,
    stage: str,
    name: str = "",
    detail: str = "",
    done: int = 0,
    total: int = 0,
    speed: float = 0.0,
    eta: float | None = None,
) -> None:
    """Route progress to a GUI callback when present, else to log/events."""
    if callback is not None:
        callback(stage, name, done, total, speed, eta)
        if detail and stage != "download":
            say(f"[FFmpeg] {detail}")
    else:
        _emit_ffmpeg_setup(
            stage, name=name, detail=detail, done=done, total=total, speed=speed, eta=eta
        )


def _install_from_source(
    install_dir: Path,
    source: FfmpegSource,
    progress_callback,
    abort_event: threading.Event | None,
    ffmpeg_name: str,
    ffprobe_name: str,
) -> bool:
    """Download (parallel, resumable) and extract one source's archives.

    Already-downloaded archives are reused when their file listing reads
    cleanly; after a successful install the whole work directory (archives
    included) is deleted.
    """
    work_dir = install_dir / f".dl-{source.key}"
    work_dir.mkdir(parents=True, exist_ok=True)
    extracted_root = work_dir / "extracted"
    shutil.rmtree(extracted_root, ignore_errors=True)

    download_results: dict[str, bool] = {}

    def download_one(name: str, url: str) -> None:
        if abort_event is not None and abort_event.is_set():
            download_results[name] = False
            return
        archive_path = work_dir / name
        if _archive_readable(archive_path):
            say(f"[FFmpeg] 复用已下载的 {name}，直接继续解压")
            download_results[name] = True
            return
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass
        referer = "https://gitee.com/" if "gitee.com" in url else None
        download_results[name] = _download_archive(
            url,
            archive_path,
            FFMPEG_DOWNLOAD_RETRIES,
            progress_callback,
            abort_event,
            label=f"[{source.label}] {name}",
            referer=referer,
        )

    download_threads = [
        threading.Thread(target=download_one, args=(name, url), daemon=True)
        for name, url in source.archives
    ]
    for thread in download_threads:
        thread.start()
    for thread in download_threads:
        thread.join()
    if abort_event is not None and abort_event.is_set():
        return False
    if not all(download_results.get(name) for name, _ in source.archives):
        return False

    for name, _url in source.archives:
        if abort_event is not None and abort_event.is_set():
            return False
        archive_path = work_dir / name
        _ffmpeg_progress(
            progress_callback, "extract", name=name, detail=f"正在解压 {name}"
        )
        if not _extract_archive(archive_path, extracted_root, abort_event):
            return False

    found: dict[str, Path] = {}
    for binary in (ffmpeg_name, ffprobe_name):
        path = _find_file_in_tree(extracted_root, binary)
        if path is None:
            warn(f"[FFmpeg] {source.label} 压缩包中没有找到 {binary}")
            continue
        found[binary] = path
    if len(found) != 2:
        warn(f"[FFmpeg] {source.label} 缺少 ffmpeg/ffprobe，来源不可用")
        return False
    for binary, path in found.items():
        target = install_dir / binary
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        shutil.move(str(path), str(target))
        if not ffmpeg_version_ok(target):
            warn(f"[FFmpeg] {binary} 安装后版本检查失败，已删除")
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        say(f"[FFmpeg] 已安装 {binary}（来源：{source.label}）")
    # Success: the install packages are no longer needed.
    shutil.rmtree(work_dir, ignore_errors=True)
    return True


def _probe_download_speed(
    url: str, timeout: float = 5.0, cancel_event: threading.Event | None = None
) -> float | None:
    """Measure a source's early-transfer speed; None when unreachable.

    The whole probe is capped at ``timeout`` seconds (default 5s) regardless of
    how slowly the server streams, so source selection never delays the start
    of the actual download for long.
    """
    if cancel_event is not None and cancel_event.is_set():
        return None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
    }
    if "gitee.com" in url:
        headers["Referer"] = "https://gitee.com/"
    started = time.monotonic()
    deadline = started + max(1.0, timeout)
    try:
        request = Request(url, headers=headers)
        with urlopen(request, timeout=timeout) as response:
            total = 0
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
    except Exception as exc:
        warn(f"[FFmpeg] 测速失败：{url}（{exc}）")
        return None
    elapsed = time.monotonic() - started
    if elapsed <= 0 or total <= 0:
        return None
    return total / elapsed


def _probe_sources(
    sources: Sequence[FfmpegSource],
    progress_callback,
    cancel_event: threading.Event | None = None,
) -> list[tuple[float, FfmpegSource]]:
    """Probe every source concurrently (30s cap); fastest reachable first."""
    speeds: dict[str, float | None] = {}

    def probe_one(source: FfmpegSource) -> None:
        if cancel_event is not None and cancel_event.is_set():
            speeds[source.key] = None
            return
        _ffmpeg_progress(
            progress_callback, "probe", detail=f"正在测速：{source.label}"
        )
        first_url = source.archives[0][1] if source.archives else ""
        speeds[source.key] = (
            _probe_download_speed(first_url, cancel_event=cancel_event)
            if first_url
            else None
        )

    threads = [
        threading.Thread(target=probe_one, args=(source,), daemon=True)
        for source in sources
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    ranked = []
    for source in sources:
        speed = speeds.get(source.key)
        if speed is not None:
            say(f"[FFmpeg] {source.label} 测速 {format_file_size(speed)}/s")
            ranked.append((speed, source))
    ranked.sort(key=lambda item: -item[0])
    return ranked


def _install_ffmpeg_binaries(
    install_dir: Path, progress_callback=None, cancel_event: threading.Event | None = None
) -> bool:
    global _ffmpeg_installed_this_run
    _cleanup_stale_downloads(install_dir)
    marker = install_dir / ".install_failed"
    if marker.is_file():
        try:
            age = time.time() - marker.stat().st_mtime
        except OSError:
            age = FFMPEG_INSTALL_RETRY_SECONDS
        if age < FFMPEG_INSTALL_RETRY_SECONDS:
            warn(
                "[FFmpeg] 自动安装最近失败过，本次跳过重复下载；"
                f"可删除 {marker.name} 后重试"
            )
            return False
    ffmpeg_name, ffprobe_name = _ffmpeg_binary_names()
    github_assets = _parse_github_ffmpeg_assets()
    gitee_assets = _parse_gitee_ffmpeg_assets()
    sources: list[FfmpegSource] = []
    if github_assets:
        sources.append(
            FfmpegSource("github", "GitHub（GyanD/codexffmpeg）", github_assets)
        )
    if gitee_assets:
        sources.append(
            FfmpegSource("gitee", "Gitee 镜像（otreee/ffmpeg_build）", gitee_assets)
        )
    # Speed-test before downloading anything: only the fastest source is used.
    if sources:
        _ffmpeg_progress(
            progress_callback,
            "start",
            detail="正在对 GitHub 与 Gitee 下载源测速，选择最快路径……",
        )
        ranked = _probe_sources(sources, progress_callback, cancel_event)
        for _speed, source in ranked:
            if cancel_event is not None and cancel_event.is_set():
                return False
            _ffmpeg_progress(
                progress_callback, "start", detail=f"已选择最快下载源：{source.label}"
            )
            if _install_from_source(
                install_dir, source, progress_callback, cancel_event, ffmpeg_name, ffprobe_name
            ):
                _ffmpeg_installed_this_run = True
                return True
        warn("[FFmpeg] 首选下载源失败，尝试 gyan.dev 兜底……")
    else:
        warn("[FFmpeg] 未能获取 GitHub / Gitee 下载信息，直接使用 gyan.dev 兜底")
    gyan_source = FfmpegSource(
        "gyan",
        "gyan.dev",
        [("ffmpeg-release-full.7z", FFMPEG_GYAN_FALLBACK_URL)],
    )
    if _probe_download_speed(FFMPEG_GYAN_FALLBACK_URL) is not None and _install_from_source(
        install_dir, gyan_source, progress_callback, cancel_event, ffmpeg_name, ffprobe_name
    ):
        _ffmpeg_installed_this_run = True
        return True
    try:
        marker.touch()
    except OSError:
        pass
    return False


def ensure_ffmpeg_runtime(
    progress_callback=None, cancel_event: threading.Event | None = None
) -> tuple[Path, Path]:
    """Return CodecFoundry-usable FFmpeg/ffprobe, installing them when needed.

    Order: own install → FlashCut / DJI DPVC under %APPDATA% → system PATH →
    fresh download.  Raises TranscodeError only when nothing usable exists or
    the caller cancelled the installation.
    """
    global _ffmpeg_runtime_cache
    with _ffmpeg_runtime_lock:
        if _ffmpeg_runtime_cache is not None:
            return _ffmpeg_runtime_cache
        ffmpeg_name, ffprobe_name = _ffmpeg_binary_names()
        install_dir = FFMPEG_INSTALL_DIR
        try:
            install_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise TranscodeError(f"无法创建 FFmpeg 安装目录 {install_dir}：{exc}") from exc
        own_ffmpeg = install_dir / ffmpeg_name
        own_ffprobe = install_dir / ffprobe_name
        if ffmpeg_version_ok(own_ffmpeg) and ffmpeg_version_ok(own_ffprobe):
            _ffmpeg_runtime_cache = (own_ffmpeg, own_ffprobe)
            return _ffmpeg_runtime_cache
        external = _find_external_ffmpeg()
        if external is not None:
            _ffmpeg_runtime_cache = external
            return _ffmpeg_runtime_cache
        _ffmpeg_progress(
            progress_callback,
            "start",
            detail="本地 FFmpeg 缺失或版本过旧（需要 >= 5.1 以支持 -fps_mode），正在自动安装",
        )
        installed = _install_ffmpeg_binaries(install_dir, progress_callback, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise TranscodeError("FFmpeg 安装已取消")
        if installed and ffmpeg_version_ok(own_ffmpeg) and ffmpeg_version_ok(own_ffprobe):
            _ffmpeg_progress(progress_callback, "done", detail="应用自带 FFmpeg 已就绪")
            _ffmpeg_runtime_cache = (own_ffmpeg, own_ffprobe)
            return _ffmpeg_runtime_cache
        emit_event(
            "ffmpeg_failed",
            detail="FFmpeg 自动安装失败（需要 >= 5.1）",
            github_page=FFMPEG_GITHUB_PAGE,
            gitee_page=FFMPEG_GITEE_PAGE,
            install_dir=str(install_dir),
        )
        raise TranscodeError(
            "FFmpeg 自动安装失败（需要 >= 5.1 以支持 -fps_mode）。\n"
            f"自动安装目录：{install_dir}\n"
            "请检查网络后重试，或手动下载 ffmpeg.exe / ffprobe.exe 放入该目录。"
        )


def ffmpeg_installed_this_run() -> bool:
    """Whether the running process performed a fresh FFmpeg installation."""
    return _ffmpeg_installed_this_run


def copy_ffmpeg_to_system(install_dir: Path) -> bool:
    """Optional global install: UAC-elevated copy of both binaries to C:\\Windows."""
    ffmpeg_name, ffprobe_name = _ffmpeg_binary_names()
    command = (
        f'xcopy "{install_dir / ffmpeg_name}" "C:\\Windows\\" /Y & '
        f'xcopy "{install_dir / ffprobe_name}" "C:\\Windows\\" /Y'
    )
    powershell_command = (
        "Start-Process cmd -Verb RunAs "
        f"-ArgumentList '/c {command}' -Wait"
    )
    try:
        result = subprocess.run(
            ["powershell", "-Command", powershell_command],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=300,
            creationflags=windows_creation_flags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        warn(f"[FFmpeg] 全局安装失败：{exc}")
        return False
    return result.returncode == 0


def resolve_ffmpeg_toolchain(
    default_ffmpeg: str,
    default_ffprobe: str,
    explicit_ffmpeg: bool = False,
    explicit_ffprobe: bool = False,
) -> tuple[str, str]:
    """Pick FFmpeg/ffprobe paths: explicit CLI paths win, otherwise resolved ones."""
    if explicit_ffmpeg and explicit_ffprobe:
        return str(default_ffmpeg), str(default_ffprobe)
    ffmpeg_exe, ffprobe_exe = ensure_ffmpeg_runtime()
    return (
        str(default_ffmpeg) if explicit_ffmpeg else str(ffmpeg_exe),
        str(default_ffprobe) if explicit_ffprobe else str(ffprobe_exe),
    )


# ======================================================================
# Update checking: update.json first, GitHub/Gitee Releases as fallback
# ======================================================================

UPDATE_INFO_URLS = [
    # GitHub first: when the global network is reachable it wins the preference.
    "https://raw.githubusercontent.com/YCTS-otree/CodecFoundry/master/update.json",
    "https://gitee.com/otreee/CodecFoundry/raw/master/update.json",
]
GPU_INFO_URLS = [url.rsplit("/", 1)[0] + "/gpus.json" for url in UPDATE_INFO_URLS]
RELEASE_INFO_URLS = [
    "https://api.github.com/repos/YCTS-otree/CodecFoundry/releases/latest",
    "https://gitee.com/api/v5/repos/otreee/CodecFoundry/releases/latest",
]
UPDATE_HTTP_TIMEOUT = 3.0
UPDATE_RELEASE_TIMEOUT = 6.0
UPDATE_USER_AGENT = f"CodecFoundry-Updater/{CODECFOUNDRY_VERSION}"
FALLBACK_RELEASE_NOTES = "修复BUG"

_update_sources_reachable = False


def _fetch_update_json(url: str, timeout: float, accept_header: str | None = None) -> dict | None:
    global _update_sources_reachable
    headers = {"User-Agent": UPDATE_USER_AGENT, "Cache-Control": "no-cache"}
    if accept_header:
        headers["Accept"] = accept_header
    try:
        request = Request(url, headers=headers)
        with urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8", errors="replace")
        _update_sources_reachable = True
        if not payload.strip():
            return None
        data = json.loads(payload)
        return data if isinstance(data, dict) else None
    except (URLError, HTTPError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        say(f"[更新] 拉取/解析更新信息失败：{url}（{exc}）")
        return None
    except Exception as exc:
        say(f"[更新] 读取更新信息失败：{url}（{exc}）")
        return None


def _fetch_urls_race(
    urls: Sequence[str], timeout: float, accept_header: str | None = None
) -> dict[str, dict | None]:
    """Fetch several URLs concurrently; unreachable ones are simply abandoned."""
    results: dict[str, dict | None] = {}

    def fetch_one(url: str) -> None:
        accept = (
            "application/vnd.github+json"
            if "api.github.com" in url
            else accept_header
        )
        results[url] = _fetch_update_json(url, timeout, accept)

    threads = [
        threading.Thread(target=fetch_one, args=(url,), daemon=True) for url in urls
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def _normalize_download_pages(data: dict) -> list[str]:
    if isinstance(data.get("download_pages"), list):
        return [str(item).strip() for item in data["download_pages"] if str(item).strip()]
    download_page = data.get("download_page")
    if isinstance(download_page, list):
        return [str(item).strip() for item in download_page if str(item).strip()]
    if isinstance(download_page, str) and download_page.strip():
        return [download_page.strip()]
    return []


def _version_key(version_text: object) -> tuple[int, ...]:
    version_text = str(version_text or "").strip().lstrip("vV")
    if not version_text:
        return tuple()
    parts = version_text.replace("-", ".").replace("_", ".").split(".")
    result: list[int] = []
    for part in parts:
        digits = "".join(ch for ch in part if ch.isdigit())
        result.append(int(digits) if digits else 0)
    return tuple(result)


def _is_newer_version(latest: object, current: object) -> bool:
    latest_key = _version_key(latest)
    current_key = _version_key(current)
    if latest_key and current_key:
        return latest_key > current_key
    return str(latest).strip() != str(current).strip()


def _gpu_database_version(data: dict) -> tuple[int, ...]:
    return _version_key(
        data.get("version") or data.get("data_version") or data.get("schema_version")
    )


def update_gpu_database() -> bool:
    """Fetch the preferred GPU database and atomically install a newer revision."""
    destination = ensure_app_gpu_config()
    try:
        current = json.loads(destination.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        current = {}
    results = _fetch_urls_race(GPU_INFO_URLS, UPDATE_HTTP_TIMEOUT)
    remote: dict | None = None
    source = ""
    for url in GPU_INFO_URLS:
        candidate = results.get(url)
        if isinstance(candidate, dict) and isinstance(candidate.get("gpus"), list):
            remote, source = candidate, url
            break
    if remote is None:
        return False
    remote_version = _gpu_database_version(remote)
    current_version = _gpu_database_version(current) if isinstance(current, dict) else tuple()
    if remote_version and current_version and remote_version <= current_version:
        return False
    if not remote_version and current_version:
        return False
    temporary = destination.with_suffix(".json.tmp")
    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(remote, ensure_ascii=False, indent=4) + "\n", encoding="utf-8"
        )
        load_gpu_config(temporary)
        temporary.replace(destination)
    except (OSError, TranscodeError) as exc:
        warn(f"GPU 能力字典更新失败：{exc}")
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    say(f"[GPU] 能力字典已从 {source} 更新到版本 {'.'.join(map(str, remote_version)) or '未知'}")
    return True


def _get_update_json_info() -> dict | None:
    results = _fetch_urls_race(UPDATE_INFO_URLS, UPDATE_HTTP_TIMEOUT)
    for update_url in UPDATE_INFO_URLS:  # ordered: GitHub preferred
        data = results.get(update_url)
        if not data:
            continue
        latest = str(data.get("latest", "")).strip()
        download_pages = _normalize_download_pages(data)
        if latest and download_pages:
            notes = data.get("notes")
            return {
                "latest": latest,
                "published": str(data.get("published", "")).strip(),
                "notes": notes if isinstance(notes, list) else [],
                "download_pages": download_pages,
                "source": update_url,
            }
        say(f"[更新] update.json 字段不完整，忽略：{update_url}")
    return None


def _get_latest_release_info() -> dict | None:
    results = _fetch_urls_race(
        RELEASE_INFO_URLS, UPDATE_RELEASE_TIMEOUT, accept_header="application/vnd.github+json"
    )
    for release_url in RELEASE_INFO_URLS:  # ordered: GitHub preferred
        data = results.get(release_url)
        if not data:
            continue
        tag = str(data.get("tag_name") or "").strip().lstrip("vV")
        html_url = str(data.get("html_url") or "").strip()
        if not tag or not html_url:
            continue
        body = data.get("body")
        if isinstance(body, str) and body.strip():
            notes: list[str] = [body.strip()]
        else:
            notes = [FALLBACK_RELEASE_NOTES]
        return {
            "latest": tag,
            "published": str(data.get("published_at") or data.get("created_at") or "").strip(),
            "notes": notes,
            "download_pages": [html_url],
            "source": release_url,
            "from_release": True,
        }
    return None


def check_for_updates(current_version: str | None = None) -> dict | None:
    """Return update info when a newer version exists, else None.

    update.json 是正常路径（GitHub 与 Gitee 并发请求，GitHub 优先）；不存在、
    请求失败、内容为空或解析失败时，回退到最新 Release tag 检查。
    """
    global _update_sources_reachable
    _update_sources_reachable = False
    current_version = current_version or CODECFOUNDRY_VERSION
    gpu_thread = threading.Thread(
        target=update_gpu_database,
        daemon=True,
        name="CodecFoundryGpuDatabaseUpdater",
    )
    gpu_thread.start()
    info = _get_update_json_info()
    if info is None:
        info = _get_latest_release_info()
    gpu_thread.join()
    if not info or not _is_newer_version(info["latest"], current_version):
        return None
    return info


def update_sources_reachable() -> bool:
    """Whether at least one update source responded during the last check."""
    return _update_sources_reachable


def update_notes_text(info: dict) -> str:
    notes = info.get("notes")
    if isinstance(notes, list) and notes:
        lines = [str(line).strip() for line in notes if str(line).strip()]
        if lines:
            return "\n".join(f"{index}. {line}" for index, line in enumerate(lines, 1))
    if isinstance(notes, str) and notes.strip():
        return notes.strip()
    return FALLBACK_RELEASE_NOTES


# ======================================================================
# Live scheduler: persistent intake queue shared by the GUI, FC IPC and
# single-instance forwarding.  New requests are appended to the real
# waiting queue and dispatched to free NVENC slots in user-visible order.
# ======================================================================


@dataclass
class PendingTaskItem:
    task: VideoTask
    settings: EncodeSettings
    preferred_slot: int
    ffmpeg: str
    ffprobe: str
    affinity_enabled: bool
    software_fallback: bool
    validation_gpus: tuple[GpuCapability, ...]
    segment_count: int = 1

    @property
    def slot_work(self) -> float:
        return task_equivalent_frames(self.task, self.settings) / self.segment_count


@dataclass
class SchedulerRequest:
    argv: list[str]
    fresh: bool


def wait_for_gui_unreadable_input_decision(
    path: Path,
    error: str,
    controller: ProcessController | None,
) -> str:
    """Ask the Qt thread and keep the planning worker safely blocked meanwhile."""
    response: queue.Queue[str] = queue.Queue(maxsize=1)
    emit_event(
        "unreadable_input",
        path=str(path),
        filename=path.name,
        error=error,
        response_queue=response,
    )
    while True:
        if controller is not None and controller.cancelled:
            return "pause"
        if EVENT_CALLBACK is None:
            return "pause"
        try:
            return response.get(timeout=0.25)
        except queue.Empty:
            continue


def plan_task_assignment(
    tasks: Sequence[VideoTask],
    slots: Sequence[EncoderSlot],
    settings: EncodeSettings,
    initial_loads: dict[int, float] | None = None,
) -> list[tuple[VideoTask, EncoderSlot]]:
    """Greedy assignment onto already-loaded slots; returns (task, slot) pairs.

    Tasks keep their intake order so the waiting queue executes top-to-bottom;
    each task goes to the least-loaded eligible slot.
    """
    loads = {
        slot.slot_id: (float(initial_loads.get(slot.slot_id, 0.0)) if initial_loads else 0.0)
        for slot in slots
    }
    queued = {slot.slot_id: 0 for slot in slots}
    pairs: list[tuple[VideoTask, EncoderSlot]] = []
    for task in tasks:
        workload = scheduling_workload(task, settings)
        chosen = min(
            slots,
            key=lambda slot: (
                loads[slot.slot_id]
                + workload * (1.0 if slot.gpu.can_decode(task.info.codec) else 1.05),
                loads[slot.slot_id],
                queued[slot.slot_id],
                slot.gpu.index,
                slot.engine,
            ),
        )
        loads[chosen.slot_id] += workload
        queued[chosen.slot_id] += 1
        pairs.append((task, chosen))
    return pairs


class LiveScheduler:
    """Dispatch waiting tasks to NVENC slots while accepting new requests.

    Waiting tasks form one ordered list: it is the visible queue order in the
    GUI sidebar and the order in which free slots take their next task, so a
    drag-reorder changes real scheduling, not just display.  Each finished
    chunk (until the queue drains) produces one compression report.
    """

    def __init__(self, controller: ProcessController) -> None:
        self.controller = controller
        self.lock = threading.Lock()
        self.waiting: list[PendingTaskItem] = []
        self.waiting_keys: set[str] = set()
        self.busy: dict[int, PendingTaskItem] = {}
        self.busy_threads: set[threading.Thread] = set()
        self.slots: list[EncoderSlot] = []
        self.slots_by_codec: dict[str, list[EncoderSlot]] = {}
        self._next_slot_id = 0
        self.completed_work = 0.0
        self.remaining_work = 0.0
        self.completed_count = 0
        self.slot_completed: dict[int, tuple[int, float]] = {}
        self.debug_progress = False
        self._plan_emitted = False
        self.shutdown = False
        self.pause_requested = False
        self.chunk_results: list[tuple[VideoTask, bool, str]] = []
        self.chunk_tasks: list[VideoTask] = []
        self.chunk_skipped: list[VideoTask] = []
        self.chunk_settings: list[EncodeSettings] = []
        self.chunk_started: datetime | None = None
        self.wakeup = threading.Event()

    # -- scheduling core -------------------------------------------------

    def _ensure_slots_locked(
        self,
        gpus: Sequence[GpuCapability],
        codec: str,
        hyperthread_enabled: bool = False,
        hyperthread_mode: str = "multiplier",
        hyperthread_extra: int = 1,
    ) -> bool:
        existing = self.slots_by_codec.setdefault(codec, [])
        known_devices = {(slot.gpu.backend, slot.gpu.index) for slot in existing}
        new_slots = create_slots(
            gpus,
            codec,
            hyperthread_enabled,
            hyperthread_mode,
            hyperthread_extra,
        )
        new_slots = [slot for slot in new_slots if (slot.gpu.backend, slot.gpu.index) not in known_devices]
        if not new_slots:
            return False
        for slot in new_slots:
            slot.slot_id = self._next_slot_id
            self._next_slot_id += 1
        existing.extend(new_slots)
        self.slots.extend(new_slots)
        self._reassign_cpu_ids_locked()
        return True

    def _reassign_cpu_ids_locked(self) -> None:
        cpu_count = os.cpu_count() or 1
        addressable = (
            min(cpu_count, ctypes.sizeof(ctypes.c_size_t) * 8)
            if os.name == "nt"
            else cpu_count
        )
        cores = list(range(addressable))
        for position, slot in enumerate(self.slots):
            slot.cpu_ids = tuple(cores[position::len(self.slots)]) or (
                cores[position % len(cores)],
            )

    def _slot_meta(self) -> list[dict[str, object]]:
        return [
            {
                "slot_id": slot.slot_id,
                "gpu_index": slot.gpu.index,
                "backend": slot.gpu.backend_name,
                "engine": slot.engine,
                "cpu_ids": list(slot.cpu_ids),
                "codec": slot.codec,
                "tasks": [],
            }
            for slot in self.slots
        ]

    def _pending_item_plan(self, item: PendingTaskItem) -> dict[str, object]:
        return {**task_plan_item(item.task, item.settings), "slot_id": item.preferred_slot}

    def _append_request_locked(
        self, plan: JobPlan, args: argparse.Namespace, fresh: bool
    ) -> None:
        # A fresh, idle batch gets a fresh slot topology. This makes settings
        # saved during a previous encode take effect on the next compression.
        if fresh and not self.waiting and not self.busy and self.chunk_started is None:
            self.slots.clear()
            self.slots_by_codec.clear()
            self._next_slot_id = 0
            self.slot_completed.clear()
            self.completed_work = 0.0
            self.remaining_work = 0.0
            self.completed_count = 0
        created_slots = self._ensure_slots_locked(
            plan.usable_gpus,
            plan.codec,
            bool(getattr(args, "encoder_hyperthread", False)),
            str(getattr(args, "hyperthread_mode", "multiplier")),
            int(getattr(args, "hyperthread_extra", 1)),
        )
        codec_slots = [slot for slot in self.slots_by_codec[plan.codec]
                       if self._slot_matches_devices(slot, plan.usable_gpus, plan.codec)]
        loads: dict[int, float] = {slot.slot_id: 0.0 for slot in codec_slots}
        for item in self.waiting:
            if item.settings.codec == plan.codec and item.preferred_slot in loads:
                loads[item.preferred_slot] += task_equivalent_frames(item.task, item.settings)
        for slot_id, item in self.busy.items():
            if item.settings.codec == plan.codec and slot_id in loads:
                loads[slot_id] += item.slot_work
        pairs = plan_task_assignment(plan.tasks, codec_slots, plan.settings, loads)
        busy_keys = {str(item.task.output) for item in self.busy.values()}
        new_items: list[PendingTaskItem] = []
        duplicates = 0
        for task, slot in pairs:
            task_key = str(task.output)
            if task_key in self.waiting_keys or task_key in busy_keys:
                duplicates += 1
                continue
            item = PendingTaskItem(
                task=task,
                settings=plan.settings,
                preferred_slot=slot.slot_id,
                ffmpeg=args.ffmpeg,
                ffprobe=args.ffprobe,
                affinity_enabled=not args.no_cpu_affinity,
                software_fallback=not args.no_software_fallback,
                validation_gpus=tuple(plan.usable_gpus),
            )
            self.waiting.append(item)
            self.waiting_keys.add(task_key)
            self.remaining_work += task_equivalent_frames(task, plan.settings)
            new_items.append(item)
        if duplicates:
            warn(f"[队列] {duplicates} 个任务与现有队列的输出路径重复，已忽略")
        self.debug_progress = self.debug_progress or bool(args.debug_progress)
        self.chunk_tasks.extend(plan.all_tasks)
        self.chunk_skipped.extend(plan.skipped_tasks)
        self.chunk_settings.append(plan.settings)
        if self.chunk_started is None:
            self.chunk_started = datetime.now()
        if created_slots:
            emit_event("slots_changed", slots=self._slot_meta())
        skipped_plan = [task_plan_item(task, plan.settings) for task in plan.skipped_tasks]
        added_work = sum(
            task_equivalent_frames(task, plan.settings) for task in plan.tasks
        )
        if fresh or not self._plan_emitted:
            self._plan_emitted = True
            emit_event(
                "plan",
                slots=self._slot_meta(),
                ordered_tasks=[self._pending_item_plan(item) for item in self.waiting],
                display_slots=max(4 if self.debug_progress else 0, len(self.slots)),
                total_equivalent_frames=self.remaining_work,
                task_count=len(self.chunk_tasks) - len(self.chunk_skipped),
                skipped_count=len(self.chunk_skipped),
                skipped_tasks=skipped_plan,
            )
        else:
            emit_event(
                "tasks_added",
                ordered_tasks=[self._pending_item_plan(item) for item in new_items],
                skipped_tasks=skipped_plan,
                skipped_count=len(plan.skipped_tasks),
                total_equivalent_frames=added_work,
            )

        self._emit_slot_queues_locked()

    def _emit_slot_queues_locked(self) -> None:
        """Publish per-engine totals, including actual dispatch reassignment."""
        summaries = []
        for slot in self.slots:
            count, work = self.slot_completed.get(slot.slot_id, (0, 0.0))
            pending = [item for item in self.waiting if item.preferred_slot == slot.slot_id]
            if slot.slot_id in self.busy:
                pending.append(self.busy[slot.slot_id])
            summaries.append({
                "slot_id": slot.slot_id,
                "completed_count": count,
                "completed_equivalent": work,
                "queue_total": count + len(pending),
                "queue_equivalent": work + sum(item.slot_work for item in pending),
            })
        emit_event("slot_queues", slots=summaries)

    def process_request(self, request: SchedulerRequest) -> None:
        parser = build_parser()
        argv = list(request.argv)
        # The detached GUI console sets sys.stderr to None; argparse writes usage
        # there on parse errors.  Give it a discard buffer for this call only.
        saved_stderr = sys.stderr
        if saved_stderr is None:
            sys.stderr = io.StringIO()
        try:
            args = parser.parse_args(argv)
            plan = plan_cli_job(parser, args, argv, self.controller)
        finally:
            sys.stderr = saved_stderr
        with self.lock:
            if self.shutdown:
                return
            self._append_request_locked(plan, args, request.fresh)
        self.wakeup.set()

    @staticmethod
    def _slot_matches_devices(slot: EncoderSlot, devices: Sequence[GpuCapability], codec: str) -> bool:
        if slot.gpu.backend == "cpu" and any(gpu.backend != "cpu" and gpu.can_encode(codec) for gpu in devices):
            return False
        return any(gpu.index == slot.gpu.index and gpu.backend == slot.gpu.backend
                   and gpu.can_encode(codec) for gpu in devices)

    def _take_next_locked(self, slot: EncoderSlot) -> PendingTaskItem | None:
        for index, item in enumerate(self.waiting):
            if slot.codec == item.settings.codec and (
                not item.validation_gpus or self._slot_matches_devices(
                    slot, item.validation_gpus, item.settings.codec
                )
            ):
                self.waiting.pop(index)
                self.waiting_keys.discard(str(item.task.output))
                return item
        return None

    def dispatch(self) -> None:
        with self.lock:
            if self.shutdown:
                return
            dispatched = False
            for slot in list(self.slots):
                if slot.slot_id in self.busy:
                    continue
                item = self._take_next_locked(slot)
                if item is None:
                    continue
                item.preferred_slot = slot.slot_id
                self.busy[slot.slot_id] = item
                dispatched = True
                worker = threading.Thread(
                    target=self._worker_thread,
                    args=(slot, item),
                    daemon=True,
                    name=f"CodecFoundrySlot{slot.slot_id}",
                )
                self.busy_threads.add(worker)
                worker.start()
            if dispatched:
                self._emit_slot_queues_locked()

    def _account_finished(
        self, item: PendingTaskItem, status: str | None
    ) -> tuple[float, float]:
        with self.lock:
            if status in {"success", "failed"}:
                equivalent = task_equivalent_frames(item.task, item.settings)
                self.completed_work += equivalent
                self.completed_count += 1
                self.remaining_work = max(0.0, self.remaining_work - equivalent)
            return self.completed_work, self.remaining_work

    def _worker_thread(self, slot: EncoderSlot, item: PendingTaskItem) -> None:
        slot_id = slot.slot_id

        def switch_segments(enabled: bool) -> bool:
            with self.lock:
                # New submissions may have arrived during throughput sampling.
                if enabled and (self.shutdown or self.waiting or len(self.busy) != 1
                                or len(self.chunk_tasks) != 1):
                    return False
                item.segment_count = len(segments) if enabled else 1
                for peer in segments[1:]:
                    if enabled:
                        self.busy[peer.slot_id] = item
                    else:
                        self.busy.pop(peer.slot_id, None)
                self._emit_slot_queues_locked()
                return True

        with self.lock:
            peers = [
                s for s in self.slots_by_codec.get(item.settings.codec, ())
                if s is not slot and self._slot_matches_devices(s, item.validation_gpus, item.settings.codec)
            ]
            segments = parallel_video_slots(self.chunk_tasks, [slot, *peers], item.settings)
            view = QueueView(
                task_index=self.completed_count,
                queue_total=len(self.waiting) + len(self.busy),
                queue_equivalent_frames=self.remaining_work,
                completed_equivalent_frames=self.completed_work,
                segment_slots=segments,
                switch_segments=switch_segments,
            )
        try:
            result = encode_task(
                slot,
                item.task,
                item.settings,
                view,
                item.ffmpeg,
                item.affinity_enabled,
                item.software_fallback,
                self.controller,
                item.ffprobe,
                item.validation_gpus,
                finish_hook=lambda status: self._account_finished(item, status),
            )
        except BaseException as exc:
            say(f"[调度] 任务执行异常：{type(exc).__name__}: {exc}")
            result = (item.task, False, f"调度异常：{type(exc).__name__}: {exc}")
            self._account_finished(item, "failed")
        with self.lock:
            for occupied in segments if item.segment_count > 1 else (slot,):
                self.busy.pop(occupied.slot_id, None)
                if result[1] or ("取消" not in result[2] and not result[2].startswith("跳过：")):
                    count, work = self.slot_completed.get(occupied.slot_id, (0, 0.0))
                    self.slot_completed[occupied.slot_id] = (count + 1, work + item.slot_work)
            self.chunk_results.append(result)
            self.busy_threads.discard(threading.current_thread())
            self._emit_slot_queues_locked()
        self.wakeup.set()

    # -- user-visible queue order ----------------------------------------

    def reorder_waiting(self, ordered_keys: Sequence[str]) -> None:
        """Apply a sidebar drag-reorder to the real waiting queue."""
        with self.lock:
            by_key = {str(item.task.output): item for item in self.waiting}
            reordered: list[PendingTaskItem] = []
            seen: set[str] = set()
            for raw_key in ordered_keys:
                key = str(raw_key)
                item = by_key.get(key)
                if item is not None and key not in seen:
                    reordered.append(item)
                    seen.add(key)
            for item in self.waiting:
                key = str(item.task.output)
                if key not in seen:
                    reordered.append(item)
                    seen.add(key)
            self.waiting = reordered

    # -- lifecycle --------------------------------------------------------

    def has_work(self) -> bool:
        with self.lock:
            return bool(self.waiting or self.busy)

    def request_shutdown(self) -> None:
        with self.lock:
            self.shutdown = True
        self.wakeup.set()

    def request_pause(self) -> None:
        """Stop dispatch and exit without finalizing the resumable batch."""
        with self.lock:
            self.pause_requested = True
            self.shutdown = True
        self.wakeup.set()

    def _chunk_idle(self) -> bool:
        with self.lock:
            return bool(self.chunk_started) and not self.waiting and not self.busy

    def _emit_request_failed_if_idle(self, message: str) -> None:
        """A rejected request must not leave the GUI with a dead start button."""
        with self.lock:
            idle = not self.waiting and not self.busy and self.chunk_started is None
        if idle:
            emit_event("request_failed", text=message)

    def _finalize_chunk(self) -> dict[str, object]:
        with self.lock:
            tasks = list(self.chunk_tasks)
            skipped = list(self.chunk_skipped)
            results = list(self.chunk_results)
            settings_list = list(self.chunk_settings)
            started = self.chunk_started
            self.chunk_tasks = []
            self.chunk_skipped = []
            self.chunk_results = []
            self.chunk_settings = []
            self.chunk_started = None
        results = results + [
            (task, False, f"跳过：{task.skip_reason}") for task in skipped
        ]
        succeeded = [item for item in results if item[1]]
        cancelled = [item for item in results if not item[1] and "取消" in item[2]]
        skipped_items = [
            item for item in results if not item[1] and item[2].startswith("跳过：")
        ]
        failed = [
            item
            for item in results
            if not item[1] and "取消" not in item[2] and not item[2].startswith("跳过：")
        ]
        settings = settings_list[0] if len(set(settings_list)) == 1 else None
        report_paths: list[Path] = []
        report_errors: list[dict[str, str]] = []
        if tasks:
            report_paths, report_errors = write_batch_compression_reports(
                tasks,
                results,
                settings,
                started or datetime.now(),
                datetime.now(),
            )
            for failed_report in report_errors:
                emit_event("report_save_failed", **failed_report)
        report_path = report_paths[0] if report_paths else None
        say(
            f"汇总：成功 {len(succeeded)}，失败 {len(failed)}，"
            f"取消 {len(cancelled)}，跳过 {len(skipped_items)}"
        )
        return {
            "success": len(succeeded),
            "failed": len(failed),
            "cancelled": len(cancelled),
            "skipped": len(skipped_items),
            "report_path": str(report_path) if report_path else None,
            "report_paths": [str(path) for path in report_paths],
            "report_errors": report_errors,
            "failed_details": [f"{item[0].source.name}：{item[2]}" for item in failed],
        }

    def scheduler_loop(self, intake: queue.Queue) -> int:
        """Run until shutdown: merge requests, dispatch and finalize chunks."""
        exit_code = 0
        while True:
            request: SchedulerRequest | None = None
            try:
                request = intake.get(timeout=0.25)
            except queue.Empty:
                request = None
            with self.lock:
                stop_now = self.shutdown and not self.busy
            if request is not None:
                try:
                    self.process_request(request)
                except SystemExit as exc:
                    message = f"请求参数无效：{exc.code or exc}"
                    say(message)
                    emit_event("status", text=message)
                    self._emit_request_failed_if_idle(message)
                except InputPlanningPaused as exc:
                    message = str(exc)
                    say(f"[暂停] {message}")
                    emit_event("request_paused", text=message)
                except TranscodeError as exc:
                    message = str(exc)
                    say(f"错误：{message}")
                    emit_event("status", text=f"错误：{message}")
                    self._emit_request_failed_if_idle(message)
                    if isinstance(exc, NoHardwareEncoder):
                        emit_event("no_hardware_encoder", text=message.split("（命令行参数：", 1)[0])
            self.dispatch()
            if stop_now:
                if self.pause_requested:
                    with self.lock:
                        self.waiting.clear()
                        self.waiting_keys.clear()
                        self.remaining_work = 0.0
                    emit_event("session_paused")
                    exit_code = 131
                    break
                with self.lock:
                    for item in list(self.waiting):
                        emit_event(
                            "task_done",
                            slot_id=item.preferred_slot,
                            task_index=self.completed_count,
                            status="cancelled",
                            source=str(item.task.source),
                            output=str(item.task.output),
                        )
                        self.chunk_results.append((item.task, False, "批处理已取消"))
                    self.waiting.clear()
                    self.waiting_keys.clear()
                    self.remaining_work = 0.0
                    self._emit_slot_queues_locked()
                summary = self._finalize_chunk()
                emit_event("batch_done", **summary)
                exit_code = 130 if self.controller.cancelled else 0
                break
            if self._chunk_idle():
                summary = self._finalize_chunk()
                if summary.get("report_path"):
                    emit_event(
                        "report",
                        path=summary["report_path"],
                        paths=summary.get("report_paths", []),
                    )
                emit_event("batch_done", **summary)
                emit_event("session_idle", **summary)
        return exit_code


DEFAULT_PREFERENCES: dict[str, object] = {
    "config_version": PREFERENCES_FORMAT_VERSION,
    "codec": "HEVC（默认）",
    "cq_hevc": "23",
    "cq_av1": "28.405",
    "maxrate": "",
    "bufsize": "",
    "resolution": "",
    "fps": "",
    "preset": "p7",
    "multipass": "fullres",
    "lookahead": "30",
    "container": "mp4",
    "output_dir": "",
    "recursive": False,
    "overwrite": False,
    "copy_subtitles": True,
    "cpu_affinity": True,
    "debug_progress": False,
    "logging_enabled": False,
    "log_max_entries": 8,
    "log_max_size_mb": 8,
    "check_update_on_startup": True,
    "single_instance": True,
    "drag_animation": True,
    "encoder_hyperthread": False,
    "parallel_single_video": True,
    "parallel_threshold_minutes": DEFAULT_PARALLEL_MINUTES,
    "encoder_hyperthread_mode": "multiplier",
    "encoder_hyperthread_extra": 1,
    "prefer_smaller_output": True,
    "non_strict_validation": True,
    "enabled_hw_backends": BACKENDS,
    "allow_cpu_encoding": False,
    "window_width": 1180,
    "window_height": 900,
    "window_maximized": False,
}
COLOR_BG = "#1e1e1e"
COLOR_PANEL = "#252526"
COLOR_ENTRY = "#2e2e2e"
COLOR_TOOLBAR = "#3c3c3c"
COLOR_TEXT = "#f2f2f2"
COLOR_MUTED = "#a8a8a8"
COLOR_BLUE = "#0e639c"
COLOR_BLUE_HOVER = "#1177bb"
COLOR_ORANGE = "#cc6633"
COLOR_PURPLE = "#68217a"
COLOR_RED = "#c42b1c"
COLOR_WAITING = "#7089a8"
COLOR_DONE = "#42a85a"
COLOR_RUNNING = "#ef4444"
COLOR_FAILED = "#e58a45"


def load_application_icon() -> QIcon | None:
    """Load the optional source-tree ICO without overriding an EXE resource icon."""
    if not APP_ICON_PATH.is_file():
        return None
    icon = QIcon(str(APP_ICON_PATH))
    return None if icon.isNull() else icon


APP_STYLESHEET = f"""
QWidget {{
    color: {COLOR_TEXT};
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
    font-size: 10pt;
}}
QMainWindow, QDialog, QWidget#windowSurface, QWidget#body, QWidget#contentHost {{
    background: {COLOR_BG};
}}
QWidget#titleBar {{
    background: {COLOR_TOOLBAR};
    border-bottom: 1px solid #505050;
}}
QLabel#appMark {{
    background: {COLOR_BLUE};
    color: white;
    border-radius: 4px;
    font-weight: 700;
    padding: 2px 5px;
}}
QLabel#windowTitle {{ color: #d8d8d8; font-size: 9pt; }}
QToolButton#menuButton, QPushButton#windowButton {{
    background: transparent;
    color: #d0d0d0;
    border: none;
    padding: 0 12px;
}}
QToolButton#menuButton:hover, QPushButton#windowButton:hover {{ background: #505050; }}
QPushButton#closeButton {{ background: transparent; border: none; color: #d0d0d0; }}
QPushButton#closeButton:hover {{ background: #e81123; color: white; }}
QMenu {{
    background: {COLOR_TOOLBAR};
    color: #e6e6e6;
    border: 1px solid #555555;
    padding: 5px 0;
}}
QMenu::item {{ padding: 7px 34px 7px 22px; }}
QMenu::item:selected {{ background: #094771; }}
QMenu::separator {{ height: 1px; background: #555555; margin: 5px 9px; }}
QLabel#brand {{ color: #d8d8d8; font-size: 24pt; font-weight: 700; }}
QLabel#tagline {{ color: #a0a0a0; font-size: 11pt; padding: 1px 6px 7px 6px; }}
QFrame#headerDivider {{ background: #4a4a4a; border: none; }}
QLabel#sectionTitle {{ color: white; font-size: 11pt; font-weight: 600; }}
QFrame#panel, QWidget#panel {{
    background: {COLOR_PANEL};
    border: 1px solid #343434;
    border-radius: 5px;
}}
QLineEdit, QComboBox, QSpinBox, QListWidget, QPlainTextEdit {{
    background: {COLOR_ENTRY};
    color: {COLOR_TEXT};
    border: 1px solid #484848;
    border-radius: 3px;
    selection-background-color: {COLOR_BLUE};
    padding: 5px 7px;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QListWidget:focus, QPlainTextEdit:focus {{
    border-color: {COLOR_BLUE_HOVER};
}}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{
    background: {COLOR_ENTRY};
    color: {COLOR_TEXT};
    selection-background-color: {COLOR_BLUE};
}}
QCheckBox {{ color: #d0d0d0; spacing: 7px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; }}
QCheckBox::indicator:unchecked {{ background: {COLOR_ENTRY}; border: 1px solid #666666; }}
QCheckBox::indicator:checked {{ background: {COLOR_BLUE}; border: 1px solid {COLOR_BLUE_HOVER}; }}
QPushButton#primaryButton, QPushButton#smallButton {{
    background: {COLOR_BLUE};
    color: white;
    border: none;
    border-radius: 3px;
    padding: 7px 14px;
}}
QPushButton#primaryButton:hover, QPushButton#smallButton:hover {{ background: {COLOR_BLUE_HOVER}; }}
QPushButton#helpButton {{
    background: {COLOR_BLUE};
    color: white;
    border: none;
    border-radius: 14px;
    padding: 0;
    font-size: 11pt;
    font-weight: 700;
}}
QPushButton#helpButton:hover {{ background: {COLOR_BLUE_HOVER}; }}
QPushButton#dangerButton {{
    background: {COLOR_RED};
    color: white;
    border: none;
    border-radius: 3px;
    padding: 7px 14px;
}}
QPushButton#dangerButton:hover {{ background: #e81123; }}
QPushButton#taskCancelButton, QPushButton#taskStopButton,
QPushButton#taskRestartButton, QPushButton#taskOpenButton {{
    color: white;
    border: none;
    border-radius: 3px;
    padding: 5px 12px;
    min-width: 72px;
}}
QPushButton#taskCancelButton {{ background: {COLOR_ORANGE}; }}
QPushButton#taskCancelButton:hover {{ background: #e1773e; }}
QPushButton#taskStopButton {{ background: {COLOR_RED}; }}
QPushButton#taskStopButton:hover {{ background: #e81123; }}
QPushButton#taskRestartButton, QPushButton#taskOpenButton {{ background: {COLOR_BLUE}; }}
QPushButton#taskRestartButton:hover, QPushButton#taskOpenButton:hover {{ background: {COLOR_BLUE_HOVER}; }}
QPushButton:disabled {{ background: #3b3b3b; color: #777777; }}
QPushButton#primaryButton:disabled, QPushButton#dangerButton:disabled,
QPushButton#smallButton:disabled, QPushButton#taskCancelButton:disabled,
QPushButton#taskStopButton:disabled, QPushButton#taskRestartButton:disabled,
QPushButton#taskOpenButton:disabled, QPushButton#windowButton:disabled {{
    background: #3b3b3b;
    color: #777777;
}}
QProgressBar {{
    background: #181818;
    border: 1px solid #343434;
    border-radius: 3px;
    min-height: 12px;
    max-height: 12px;
}}
QProgressBar#overallProgress {{ min-height: 15px; max-height: 15px; }}
QProgressBar#orangeProgress::chunk {{ background: {COLOR_ORANGE}; border-radius: 2px; }}
QProgressBar#blueProgress::chunk {{ background: {COLOR_BLUE}; border-radius: 2px; }}
QProgressBar#overallProgress::chunk {{ background: {COLOR_ORANGE}; border-radius: 2px; }}
QFrame#engineViewport {{
    background: #171717;
    border: 1px solid #3f3f3f;
    border-radius: 4px;
}}
QFrame#engineViewport QScrollArea, QFrame#engineViewport QWidget#engineHost {{
    background: #171717;
}}
QScrollArea {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: #202020; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #565656; min-height: 28px; border-radius: 4px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QSplitter::handle {{ background: #353535; }}
QLabel#statusBar {{ background: {COLOR_PURPLE}; color: white; padding: 0 9px; font-size: 8pt; }}
QLabel#hint {{ color: {COLOR_MUTED}; font-size: 9pt; }}
QLabel#cardTitle {{ font-weight: 600; }}
QFrame#taskCard[dragging="true"] {{ border: 1px solid {COLOR_BLUE_HOVER}; }}
QFrame#dropIndicator {{ background: {COLOR_BLUE_HOVER}; border: none; }}
"""


class BackendBridge(QObject):
    log_message = Signal(str)
    backend_event = Signal(str, object)
    finished = Signal(int)
    update_result = Signal(str, object)


class AppLogManager:
    """Live rotating application log stored under the user's Roaming profile."""

    def __init__(self, enabled: bool, max_entries: int, max_size_mb: int) -> None:
        self.logger = logging.getLogger(f"CodecFoundry.{id(self)}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.handler: RotatingFileHandler | None = None
        self.enabled = False
        self.last_error: str | None = None
        self.configure(enabled, max_entries, max_size_mb)

    def configure(self, enabled: bool, max_entries: int, max_size_mb: int) -> None:
        self.close()
        self.enabled = bool(enabled)
        self.last_error = None
        if not self.enabled:
            return
        try:
            APP_LOG_DIR.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                APP_LOG_PATH,
                maxBytes=max(1, int(max_size_mb)) * 1024 * 1024,
                backupCount=max(1, int(max_entries)),
                encoding="utf-8",
                delay=True,
            )
            handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
            self.logger.addHandler(handler)
            self.handler = handler
        except OSError as exc:
            self.enabled = False
            self.last_error = str(exc)

    def write(self, message: str) -> None:
        if self.enabled and self.handler is not None:
            self.logger.info(str(message).rstrip())

    def close(self) -> None:
        if self.handler is None:
            return
        self.logger.removeHandler(self.handler)
        self.handler.close()
        self.handler = None


class DropInputList(QListWidget):
    """Input list that accepts local video files and directories."""

    paths_dropped = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(
            url.isLocalFile() for url in event.mimeData().urls()
        ):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self.paths_dropped.emit(paths)
            event.acceptProposedAction()
            return
        event.ignore()


SINGLE_INSTANCE_SERVER_NAME = (
    "CodecFoundry-" + hashlib.md5(str(APP_DATA_DIR).encode("utf-8")).hexdigest()[:12]
)
TASK_LONG_PRESS_MS = 380
# Shell CLSID for "This PC": the default start folder of the file dialogs.
THIS_PC_SHELL_PATH = "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}"


def _forward_to_running_instance(argv: Sequence[str], timeout_ms: int = 1500) -> bool:
    """Send argv to an already running CodecFoundry; True when acknowledged."""
    payload = json.dumps(
        {"argv": [str(item) for item in argv if str(item) != "--cli"], "pid": os.getpid()},
        ensure_ascii=False,
    ).encode("utf-8")
    socket = QLocalSocket()
    socket.connectToServer(SINGLE_INSTANCE_SERVER_NAME)
    if not socket.waitForConnected(timeout_ms):
        return False
    socket.write(payload)
    socket.flush()
    deadline = time.monotonic() + timeout_ms / 1000.0
    if not socket.waitForBytesWritten(timeout_ms):
        # Some environments fail the wait spuriously even though the kernel
        # accepted the bytes; confirm against the real buffer state instead.
        while time.monotonic() < deadline and socket.bytesToWrite() > 0:
            socket.waitForBytesWritten(100)
        if socket.bytesToWrite() > 0:
            socket.disconnectFromServer()
            return False
    acknowledged = False
    while time.monotonic() < deadline:
        socket.waitForReadyRead(100)
        if bytes(socket.readAll()).strip() == b"ok":
            acknowledged = True
            break
        if socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
            break
    socket.disconnectFromServer()
    return acknowledged


def acquire_single_instance(app_argv: Sequence[str]) -> tuple[QLocalServer | None, bool]:
    """Become the single instance, or forward argv to the running one.

    Returns ``(server, forwarded)``.  When ``forwarded`` is True the caller must
    exit immediately; otherwise ``server`` is the live QLocalServer (None only
    when the instance slot could not be claimed in this attempt).
    """
    server: QLocalServer | None = None
    for attempt in range(2):
        if attempt:
            time.sleep(0.25)
        if _forward_to_running_instance(app_argv, timeout_ms=1500 if attempt == 0 else 4000):
            return None, True
        if attempt == 0:
            candidate = QLocalServer()
            if candidate.listen(SINGLE_INSTANCE_SERVER_NAME):
                server = candidate
                break
    return server, False


def _cli_request_can_forward(argv: Sequence[str]) -> bool:
    """Only real job requests (HLM/video inputs) are forwarded to a GUI instance."""
    if any(flag in argv for flag in ("--version", "--help", "-h", "--doctor", "--dry-run")):
        return False
    local_options = {"--backend", "--disable-backend", "--allow-cpu",
                     "--no-parallel-single-video", "--parallel-threshold-minutes"}
    if any(arg.partition("=")[0] in local_options for arg in argv):
        return False
    return "--hlm" in argv or any(not str(item).startswith("-") for item in argv)


class TaskCardFrame(QFrame):
    """Queue card: a long press starts a Y-only drag with a highlighted border
    and a grab cursor.  While dragging, the card follows the cursor on the Y
    axis only; the host window reflows the other cards live (auto-avoid) and
    inserts the card at the release position.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._task_key: str | None = None
        self._draggable = False
        self._drag_active = False
        self._host_window = None
        self._scroll_area: QScrollArea | None = None
        self._press_global: QPoint | None = None
        self._press_timer = QTimer(self)
        self._press_timer.setSingleShot(True)
        self._press_timer.setInterval(TASK_LONG_PRESS_MS)
        self._press_timer.timeout.connect(self._begin_long_press)
        self._grab_offset_y = 0
        self._autoscroll_delta = 0
        self._autoscroll_timer = QTimer(self)
        self._autoscroll_timer.setInterval(40)
        self._autoscroll_timer.timeout.connect(self._auto_scroll)

    def set_task_key(self, task_key: str) -> None:
        self._task_key = task_key

    def set_draggable(self, draggable: bool) -> None:
        self._draggable = bool(draggable)

    def set_host_window(self, window) -> None:
        self._host_window = window

    def set_scroll_area(self, scroll_area: QScrollArea) -> None:
        self._scroll_area = scroll_area

    # -- long press -------------------------------------------------------

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._draggable and not self._drag_active:
            self._press_global = event.globalPosition().toPoint()
            self._press_timer.start()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_active:
            self._drag_move(event)
            return
        if self._press_timer.isActive() and self._press_global is not None:
            distance = (
                event.globalPosition().toPoint() - self._press_global
            ).manhattanLength()
            if distance >= QApplication.startDragDistance():
                self._press_timer.stop()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_active:
            self._end_drag()
            return
        self._press_timer.stop()
        super().mouseReleaseEvent(event)

    def _begin_long_press(self) -> None:
        if (
            not self._draggable
            or self._drag_active
            or self._task_key is None
            or self._host_window is None
        ):
            return
        if not self._host_window.begin_card_drag(self._task_key):
            return
        self._drag_active = True
        self._press_timer.stop()
        frame_top = self.mapToGlobal(QPoint(0, 0)).y()
        self._grab_offset_y = (
            self._press_global.y() - frame_top if self._press_global is not None else 0
        )
        self._press_global = None
        self.grabMouse()
        self.raise_()
        # Drag feedback: highlight the border and show a grab cursor.
        self.setStyleSheet(
            f"QFrame#panel {{ border: 1px solid {COLOR_BLUE_HOVER}; }}"
        )
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self._autoscroll_timer.start()
        self._host_window.on_card_drag_started(self._task_key)

    # -- manual Y-only drag ------------------------------------------------

    def _drag_move(self, event) -> None:
        global_position = event.globalPosition().toPoint()
        parent = self.parentWidget()
        if parent is None:
            return
        parent_top = parent.mapToGlobal(QPoint(0, 0)).y()
        new_y = global_position.y() - self._grab_offset_y - parent_top
        new_y = max(0, min(new_y, max(0, parent.height() - self.height())))
        self.move(self.x(), new_y)  # X stays fixed: Y-axis movement only
        self._check_autoscroll(global_position.y())
        self._host_window.on_card_drag_moved(self._task_key, global_position.y())

    def _check_autoscroll(self, global_y: int) -> None:
        if self._scroll_area is None:
            self._autoscroll_delta = 0
            return
        viewport = self._scroll_area.viewport()
        top = viewport.mapToGlobal(QPoint(0, 0)).y()
        bottom = top + viewport.height()
        if global_y < top + 28:
            self._autoscroll_delta = -10
        elif global_y > bottom - 28:
            self._autoscroll_delta = 10
        else:
            self._autoscroll_delta = 0

    def _auto_scroll(self) -> None:
        if self._autoscroll_delta == 0 or self._scroll_area is None:
            return
        scrollbar = self._scroll_area.verticalScrollBar()
        scrollbar.setValue(scrollbar.value() + self._autoscroll_delta)

    def _end_drag(self) -> None:
        if not self._drag_active:
            return
        self._drag_active = False
        self._autoscroll_timer.stop()
        self._autoscroll_delta = 0
        self.releaseMouse()
        self.setStyleSheet("")
        self.unsetCursor()
        if self._host_window is not None and self._task_key is not None:
            self._host_window.on_card_drag_finished(self._task_key)


class TaskHostWidget(QWidget):
    """Sidebar container for queue cards.

    The sidebar layout is disabled and card positions are managed manually,
    so this host also drives a reflow whenever the splitter changes its
    width: cards must resize to the new width or they get clipped.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.on_resize: Callable[[], None] | None = None
        self._resize_reflow_pending = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.on_resize is None or self._resize_reflow_pending:
            return
        # Coalesce the burst of resize events a splitter drag produces into
        # one reflow per event-loop pass.
        self._resize_reflow_pending = True
        QTimer.singleShot(0, self._run_resize_reflow)

    def _run_resize_reflow(self) -> None:
        self._resize_reflow_pending = False
        if self.on_resize is not None:
            self.on_resize()


class TitleBar(QWidget):
    """Frameless title/menu bar inspired by CPVC's compact dark toolbar."""

    def __init__(self, window: "CodecFoundryWindow") -> None:
        super().__init__(window)
        self.host_window = window
        self._drag_origin: QPoint | None = None
        self._press_global: QPoint | None = None
        self._drag_moved = False
        self._native_system_move = False
        self.setObjectName("titleBar")
        self.setFixedHeight(40)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 0, 0, 0)
        layout.setSpacing(0)

        mark = QLabel("CF")
        mark.setObjectName("appMark")
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setFixedSize(29, 25)
        layout.addWidget(mark)
        layout.addSpacing(5)

        self._add_menu_button(layout, "文件", self._file_menu())
        self._add_action_button(layout, "设置", self.host_window.show_settings)
        self._add_menu_button(layout, "帮助", self._help_menu())

        title = QLabel(APP_TITLE)
        title.setObjectName("windowTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(title, 1)

        self.minimize_button = self._window_button("—", "最小化", "windowButton")
        self.maximize_button = self._window_button("□", "最大化 / 还原", "windowButton")
        self.close_button = self._window_button("×", "安全退出", "closeButton")
        self.minimize_button.clicked.connect(window.showMinimized)
        self.maximize_button.clicked.connect(window.toggle_maximized)
        self.close_button.clicked.connect(window.close)
        layout.addWidget(self.minimize_button)
        layout.addWidget(self.maximize_button)
        layout.addWidget(self.close_button)

    def _window_button(self, text: str, tooltip: str, name: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(name)
        button.setToolTip(tooltip)
        button.setFixedSize(52, 39)
        button.setFont(QFont("Microsoft YaHei UI", 12))
        return button

    def _add_menu_button(self, layout: QHBoxLayout, text: str, menu: QMenu) -> None:
        button = QToolButton()
        button.setObjectName("menuButton")
        button.setText(text)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setMenu(menu)
        button.setFixedHeight(39)
        layout.addWidget(button)

    def _add_action_button(self, layout: QHBoxLayout, text: str, callback) -> None:
        button = QToolButton()
        button.setObjectName("menuButton")
        button.setText(text)
        button.setFixedHeight(39)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        layout.addWidget(button)

    def _file_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("添加视频…", self.host_window.add_files)
        menu.addAction("添加目录…", self.host_window.add_directory)
        menu.addAction("选择输出目录…", self.host_window.choose_output)
        menu.addSeparator()
        menu.addAction("退出", self.host_window.close)
        return menu

    def _help_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("检查更新…", self.host_window.check_for_updates_manual)
        menu.addAction("详细帮助", self.host_window.show_help)
        menu.addAction("关于 CodecFoundry", self.host_window.show_about)
        return menu

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            global_position = event.globalPosition().toPoint()
            self._press_global = global_position
            self._drag_origin = global_position - self.host_window.frameGeometry().topLeft()
            self._drag_moved = False
            self._native_system_move = False
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            global_position = event.globalPosition().toPoint()
            if self._press_global is not None and (
                global_position - self._press_global
            ).manhattanLength() < QApplication.startDragDistance():
                event.accept()
                return
            self._drag_moved = True
            window_handle = self.host_window.windowHandle()
            if window_handle is not None:
                try:
                    if window_handle.startSystemMove():
                        # Windows now owns the move loop and provides native Aero
                        # Snap, including maximize-on-release at the screen top.
                        self._native_system_move = True
                        self._drag_origin = None
                        event.accept()
                        return
                except RuntimeError:
                    # Some non-native/offscreen platforms do not implement it.
                    pass
            if self.host_window.isMaximized():
                self.host_window.set_maximized(False)
                self._drag_origin = QPoint(self.host_window.width() // 2, 20)
            self.host_window.move(global_position - self._drag_origin)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        should_snap = (
            event.button() == Qt.MouseButton.LeftButton
            and self._drag_moved
            and not self._native_system_move
            and self._is_at_screen_top(event.globalPosition().toPoint())
        )
        self._drag_origin = None
        self._press_global = None
        self._drag_moved = False
        self._native_system_move = False
        if should_snap and not self.host_window.isMaximized():
            self.host_window.set_maximized(True)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @staticmethod
    def _is_at_screen_top(global_position: QPoint) -> bool:
        screen = QApplication.screenAt(global_position) or QApplication.primaryScreen()
        if screen is None:
            return False
        return abs(global_position.y() - screen.availableGeometry().top()) <= 10

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.host_window.toggle_maximized()
            event.accept()


class SettingsDialog(QDialog):
    """Independent application-settings window."""

    def __init__(self, host: "CodecFoundryWindow") -> None:
        super().__init__(host)
        self.host = host
        self.setWindowTitle(f"{APP_NAME} 设置")
        if not host.windowIcon().isNull():
            self.setWindowIcon(host.windowIcon())
        self.setWindowFlag(Qt.WindowType.Tool, True)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(12)

        title = QLabel("个性化设置")
        title.setObjectName("sectionTitle")
        description = QLabel(
            "设置会自动保存到 Roaming 配置目录，并在下次启动时恢复。"
        )
        description.setObjectName("hint")
        layout.addWidget(title)
        layout.addWidget(description)

        general_panel = QFrame()
        general_panel.setObjectName("panel")
        general_layout = QVBoxLayout(general_panel)
        general_layout.setContentsMargins(14, 12, 14, 12)
        self.debug_check = QCheckBox("调试模式：显示 E0-E3")
        self.debug_check.setChecked(host.debug_progress_enabled)
        self.update_check = QCheckBox("启动时自动检查更新")
        self.update_check.setChecked(host.check_update_on_startup)
        self.single_instance_check = QCheckBox("单实例运行（新启动转发到本窗口）")
        self.single_instance_check.setChecked(host.single_instance_enabled)
        self.drag_animation_check = QCheckBox("任务卡拖拽动效（长按缩小）")
        self.drag_animation_check.setChecked(host.drag_animation_enabled)
        general_layout.addWidget(self.debug_check)
        general_layout.addWidget(self.update_check)
        general_layout.addWidget(self.single_instance_check)
        general_layout.addWidget(self.drag_animation_check)
        self.non_strict_check = QCheckBox("非严格模式：最终校验失败时询问是否保留输出")
        self.non_strict_check.setChecked(host.non_strict_validation)
        self.non_strict_check.setToolTip("显示期望值、实际值及校验失败原因；保留文件仍标记校验未通过。应用于之后启动的任务。")
        general_layout.addWidget(self.non_strict_check)
        backend_row = QHBoxLayout()
        self.hardware_checks: dict[str, QCheckBox] = {}
        for backend, label in (
            ("nvenc", "NVIDIA NVENC 加速"), ("amf", "AMD AMF 加速"),
            ("qsv", "Intel Quick Sync 加速"),
        ):
            check = QCheckBox(label)
            check.setChecked(backend in host.enabled_hw_backends)
            self.hardware_checks[backend] = check
            backend_row.addWidget(check)
        backend_row.addStretch(1)
        general_layout.addLayout(backend_row)
        self.allow_cpu_check = QCheckBox("允许纯 CPU 编解码")
        self.allow_cpu_check.setChecked(host.allow_cpu_encoding)
        self.allow_cpu_check.setToolTip("没有可用硬件编码器时允许使用 CPU。关闭硬件编码并开启此项可只使用 CPU。")
        general_layout.addWidget(self.allow_cpu_check)
        layout.addWidget(general_panel)

        encoder_panel = QFrame()
        encoder_panel.setObjectName("panel")
        encoder_layout = QGridLayout(encoder_panel)
        encoder_layout.setContentsMargins(14, 12, 14, 12)
        encoder_layout.setHorizontalSpacing(10)
        encoder_layout.setVerticalSpacing(8)
        self.best_output_check = QCheckBox("择优机制")
        self.best_output_check.setChecked(host.prefer_smaller_output)
        best_help_button = QPushButton("?")
        best_help_button.setObjectName("helpButton")
        best_help_button.setFixedSize(28, 28)
        best_help_button.setToolTip("查看择优机制说明")
        best_help_button.clicked.connect(self._show_best_output_help)
        encoder_layout.addWidget(self.best_output_check, 0, 0, 1, 3)
        encoder_layout.addWidget(best_help_button, 0, 3, Qt.AlignmentFlag.AlignRight)

        self.hyperthread_check = QCheckBox("编码核心超线程")
        self.hyperthread_check.setChecked(host.encoder_hyperthread_enabled)
        help_button = QPushButton("?")
        help_button.setObjectName("helpButton")
        help_button.setFixedSize(28, 28)
        help_button.setToolTip("查看编码核心超线程使用建议")
        help_button.clicked.connect(self._show_hyperthread_help)
        self.hyperthread_mode_label = QLabel("超线程：")
        self.hyperthread_mode_combo = QComboBox()
        self.hyperthread_mode_combo.addItem("倍率模式", "multiplier")
        self.hyperthread_mode_combo.addItem("输入数量", "input")
        mode_index = self.hyperthread_mode_combo.findData(host.encoder_hyperthread_mode)
        self.hyperthread_mode_combo.setCurrentIndex(max(0, mode_index))
        self.hyperthread_multiplier_label = QLabel("x2")
        self.hyperthread_multiplier_label.setObjectName("hint")
        self.hyperthread_extra_spin = QSpinBox()
        self.hyperthread_extra_spin.setRange(1, 4)
        self.hyperthread_extra_spin.setPrefix("+")
        self.hyperthread_extra_spin.setSuffix(" 个")
        self.hyperthread_extra_spin.setValue(host.encoder_hyperthread_extra)
        encoder_layout.addWidget(self.hyperthread_check, 1, 0, 1, 3)
        encoder_layout.addWidget(help_button, 1, 3, Qt.AlignmentFlag.AlignRight)
        encoder_layout.addWidget(self.hyperthread_mode_label, 2, 0)
        encoder_layout.addWidget(self.hyperthread_mode_combo, 2, 1)
        encoder_layout.addWidget(self.hyperthread_multiplier_label, 2, 2)
        encoder_layout.addWidget(self.hyperthread_extra_spin, 2, 2)
        encoder_layout.setColumnStretch(3, 1)
        self.hyperthread_check.toggled.connect(self._sync_hyperthread_controls)
        self.hyperthread_mode_combo.currentIndexChanged.connect(
            self._sync_hyperthread_controls
        )
        self._sync_hyperthread_controls()
        self.parallel_single_check = QCheckBox("单视频分段并行")
        self.parallel_single_check.setChecked(host.parallel_single_video)
        self.parallel_single_check.setToolTip(
            "至少需要两个物理编码引擎。按可用并发槽均分视频，例如两个引擎开启 ×2 后分为四段。"
        )
        self.parallel_minutes_spin = QSpinBox()
        self.parallel_minutes_spin.setRange(1, 9999)
        self.parallel_minutes_spin.setSuffix(" 分钟")
        self.parallel_minutes_spin.setValue(host.parallel_threshold_minutes)
        self.parallel_minutes_spin.setEnabled(self.parallel_single_check.isChecked())
        self.parallel_single_check.toggled.connect(self.parallel_minutes_spin.setEnabled)
        parallel_row = QHBoxLayout()
        parallel_row.addWidget(self.parallel_single_check)
        parallel_row.addStretch(1)
        parallel_row.addWidget(QLabel("测速 5 秒，预计耗时超过"))
        parallel_row.addWidget(self.parallel_minutes_spin)
        encoder_layout.addLayout(parallel_row, 3, 0, 1, 4)
        layout.addWidget(encoder_panel)

        log_panel = QFrame()
        log_panel.setObjectName("panel")
        log_layout = QGridLayout(log_panel)
        log_layout.setContentsMargins(14, 12, 14, 12)
        log_layout.setHorizontalSpacing(12)
        log_layout.setVerticalSpacing(10)
        self.logging_check = QCheckBox("开启软件主日志")
        self.logging_check.setChecked(host.logging_enabled)
        self.max_entries_spin = QSpinBox()
        self.max_entries_spin.setRange(1, 100)
        self.max_entries_spin.setValue(host.log_max_entries)
        self.max_entries_spin.setSuffix(" 个")
        self.max_size_spin = QSpinBox()
        self.max_size_spin.setRange(1, 1024)
        self.max_size_spin.setValue(host.log_max_size_mb)
        self.max_size_spin.setSuffix(" MB")
        log_layout.addWidget(self.logging_check, 0, 0, 1, 2)
        log_layout.addWidget(QLabel("最大历史日志条目"), 1, 0)
        log_layout.addWidget(self.max_entries_spin, 1, 1)
        log_layout.addWidget(QLabel("单个日志文件最大尺寸"), 2, 0)
        log_layout.addWidget(self.max_size_spin, 2, 1)
        log_layout.setColumnStretch(0, 1)
        self.logging_check.toggled.connect(self._sync_log_controls)
        self._sync_log_controls(self.logging_check.isChecked())
        layout.addWidget(log_panel)

        storage_label = QLabel(f"配置目录：{APP_DATA_DIR}\n主日志：{APP_LOG_PATH}")
        storage_label.setObjectName("hint")
        storage_label.setWordWrap(True)
        storage_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(storage_label)

        actions = QHBoxLayout()
        open_logs = QPushButton("打开日志文件夹")
        open_logs.setObjectName("primaryButton")
        open_logs.clicked.connect(host.open_log_folder)
        defaults = QPushButton("恢复此页默认")
        defaults.setObjectName("smallButton")
        defaults.clicked.connect(self._restore_defaults)
        cancel = QPushButton("取消")
        cancel.setObjectName("smallButton")
        cancel.clicked.connect(self.reject)
        save = QPushButton("保存设置")
        save.setObjectName("primaryButton")
        save.clicked.connect(self._save)
        actions.addWidget(open_logs)
        actions.addWidget(defaults)
        actions.addStretch(1)
        actions.addWidget(cancel)
        actions.addWidget(save)
        layout.addLayout(actions)

    def _sync_log_controls(self, enabled: bool) -> None:
        self.max_entries_spin.setEnabled(enabled)
        self.max_size_spin.setEnabled(enabled)

    def _sync_hyperthread_controls(self, _value: object = None) -> None:
        enabled = self.hyperthread_check.isChecked()
        input_mode = self.hyperthread_mode_combo.currentData() == "input"
        self.hyperthread_mode_label.setEnabled(enabled)
        self.hyperthread_mode_combo.setEnabled(enabled)
        self.hyperthread_multiplier_label.setVisible(not input_mode)
        self.hyperthread_multiplier_label.setEnabled(enabled)
        self.hyperthread_extra_spin.setVisible(input_mode)
        self.hyperthread_extra_spin.setEnabled(enabled)

    def _show_hyperthread_help(self) -> None:
        QMessageBox.information(
            self,
            "编码核心超线程帮助",
            "如果您的显卡的 Video Encode 稳定地低于 70%，可以试试超线程来吃满。\n\n"
            "如果稳定低于 50%，可以试试“倍率模式 x2”。\n\n"
            "如果在 70% 左右，可以试试“输入数量”，输入您的显卡编码引擎的数量的 1.5 倍。\n\n"
            "不要在占用已经很高的情况下超线程或者过度超线程，那样不会更快，"
            "只会因为反复切换数据导致更慢。",
        )

    def _show_best_output_help(self) -> None:
        QMessageBox.information(
            self,
            "择优机制帮助",
            "开启后，如果首次编码结果大于源文件，会用另一种编码格式和映射后的同质量 CQ "
            "再编码一次；第二次仍不够小时才复制源文件。\n\n"
            "关闭后保持原有行为：编码结果大于源文件时直接复制源文件。",
        )

    def _restore_defaults(self) -> None:
        self.non_strict_check.setChecked(bool(DEFAULT_PREFERENCES["non_strict_validation"]))
        for check in self.hardware_checks.values():
            check.setChecked(True)
        self.allow_cpu_check.setChecked(False)
        self.best_output_check.setChecked(bool(DEFAULT_PREFERENCES["prefer_smaller_output"]))
        self.debug_check.setChecked(bool(DEFAULT_PREFERENCES["debug_progress"]))
        self.update_check.setChecked(bool(DEFAULT_PREFERENCES["check_update_on_startup"]))
        self.single_instance_check.setChecked(bool(DEFAULT_PREFERENCES["single_instance"]))
        self.drag_animation_check.setChecked(bool(DEFAULT_PREFERENCES["drag_animation"]))
        self.parallel_single_check.setChecked(bool(DEFAULT_PREFERENCES["parallel_single_video"]))
        self.parallel_minutes_spin.setValue(DEFAULT_PARALLEL_MINUTES)
        self.hyperthread_check.setChecked(bool(DEFAULT_PREFERENCES["encoder_hyperthread"]))
        mode = str(DEFAULT_PREFERENCES["encoder_hyperthread_mode"])
        self.hyperthread_mode_combo.setCurrentIndex(
            max(0, self.hyperthread_mode_combo.findData(mode))
        )
        self.hyperthread_extra_spin.setValue(
            int(DEFAULT_PREFERENCES["encoder_hyperthread_extra"])
        )
        self.logging_check.setChecked(bool(DEFAULT_PREFERENCES["logging_enabled"]))
        self.max_entries_spin.setValue(int(DEFAULT_PREFERENCES["log_max_entries"]))
        self.max_size_spin.setValue(int(DEFAULT_PREFERENCES["log_max_size_mb"]))

    def _save(self) -> None:
        self.host.apply_settings_dialog(self)
        self.accept()


class UpdateDialog(QDialog):
    """Prompt for a newer release found via update.json or the Releases fallback."""

    def __init__(self, host: "CodecFoundryWindow", info: dict) -> None:
        super().__init__(host)
        self.setWindowTitle("发现新版本")
        if not host.windowIcon().isNull():
            self.setWindowIcon(host.windowIcon())
        self.setWindowFlag(Qt.WindowType.Tool, True)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setMinimumWidth(560)

        latest = str(info.get("latest") or "").strip()
        published = str(info.get("published") or "").strip()
        pages = [str(item) for item in (info.get("download_pages") or []) if str(item).strip()]
        notes = update_notes_text(info)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(10)
        title = QLabel("检测到新版本")
        title.setObjectName("sectionTitle")
        summary = QLabel(
            f"最新版本：{latest or '未知'}\n"
            f"当前版本：{APP_VERSION}\n"
            f"发布日期：{published or '未知'}"
        )
        summary.setStyleSheet("color: #bfbfbf;")
        layout.addWidget(title)
        layout.addWidget(summary)

        notes_title = QLabel("更新内容")
        notes_title.setObjectName("sectionTitle")
        notes_label = QLabel(notes)
        notes_label.setWordWrap(True)
        notes_label.setStyleSheet("color: #d0d0d0;")
        notes_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        source_hint = QLabel("提示：国内网络建议优先使用 Gitee 源下载更新，速度更快更稳定。")
        source_hint.setObjectName("hint")
        source_hint.setWordWrap(True)
        layout.addWidget(notes_title)
        layout.addWidget(notes_label, 1)
        layout.addWidget(source_hint)

        actions = QHBoxLayout()
        later = QPushButton("稍后")
        later.setObjectName("smallButton")
        later.clicked.connect(self.reject)
        actions.addStretch(1)
        actions.addWidget(later)
        self._page_buttons: list[tuple[QPushButton, str]] = []
        if len(pages) >= 2:
            pairs = [("gitee 下载源", pages[0]), ("github 下载源", pages[1])]
        elif pages:
            label = "打开最新 Release 页面" if info.get("from_release") else "打开下载页"
            pairs = [(label, pages[0])]
        else:
            pairs = []
        for label, page in pairs:
            button = QPushButton(label)
            button.setObjectName("primaryButton")
            button.clicked.connect(
                lambda _checked=False, url=page: QDesktopServices.openUrl(QUrl(url))
            )
            actions.addWidget(button)
            self._page_buttons.append((button, page))
        layout.addLayout(actions)

        if not pairs:
            # No download page at all: fall back to the repository releases page.
            fallback = QPushButton("打开 Release 页面")
            fallback.setObjectName("primaryButton")
            fallback.clicked.connect(
                lambda _checked=False: QDesktopServices.openUrl(
                    QUrl("https://github.com/YCTS-otree/CodecFoundry/releases/latest")
                )
            )
            actions.addWidget(fallback)


class _FfmpegSetupBridge(QObject):
    progress = Signal(object)
    done = Signal(object)


class FfmpegSetupWindow(QDialog):
    """Startup FFmpeg provisioning window.

    - One progress bar per downloaded archive (Gitee's two files get two
      stacked bars), each showing its own progress/speed/ETA.
    - Supports minimize-to-tray while the install keeps running, plus an
      explicit "后台加载" button in the bottom-right.
    - Closing the window during an install cancels the download threads so the
      process can exit without background leftovers.
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} · FFmpeg 初始化")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setMinimumWidth(560)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.bridge = _FfmpegSetupBridge(self)
        self.bridge.progress.connect(self._on_progress)
        self.bridge.done.connect(self._on_done)
        self._install_done = False
        self._failed = False
        self._install_running = False
        self._cancel_requested = False
        self._cancel_event: threading.Event | None = None
        self._bars: dict[str, dict[str, QWidget]] = {}
        self._tray: QSystemTrayIcon | None = None
        self._build_tray()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        self.title_label = QLabel("正在准备 FFmpeg …")
        self.title_label.setObjectName("sectionTitle")
        layout.addWidget(self.title_label)

        self.bar_host = QVBoxLayout()
        self.bar_host.setSpacing(10)
        layout.addLayout(self.bar_host)

        self.stage_label = QLabel("正在检查本地 FFmpeg 版本（需要 >= 5.1）…")
        self.stage_label.setWordWrap(True)
        self.stage_label.setStyleSheet("color: #d0d0d0;")
        layout.addWidget(self.stage_label)
        self.detail_label = QLabel("")
        self.detail_label.setWordWrap(True)
        self.detail_label.setObjectName("hint")
        layout.addWidget(self.detail_label)

        self.manual_frame = QFrame()
        self.manual_frame.setObjectName("panel")
        manual_layout = QVBoxLayout(self.manual_frame)
        manual_layout.setContentsMargins(14, 12, 14, 12)
        manual_title = QLabel("自动下载失败，请手动下载 FFmpeg（>= 5.1）：")
        manual_title.setWordWrap(True)
        manual_hint = QLabel(
            "下载后把 ffmpeg.exe / ffprobe.exe 放入上面的应用目录，再重新启动本程序。"
        )
        manual_hint.setObjectName("hint")
        manual_hint.setWordWrap(True)
        buttons_row = QHBoxLayout()
        github_button = QPushButton("GitHub 源")
        github_button.setObjectName("primaryButton")
        github_button.clicked.connect(
            lambda _checked=False: QDesktopServices.openUrl(QUrl(FFMPEG_GITHUB_PAGE))
        )
        gitee_button = QPushButton("中国境内源（Gitee）")
        gitee_button.setObjectName("primaryButton")
        gitee_button.clicked.connect(
            lambda _checked=False: QDesktopServices.openUrl(QUrl(FFMPEG_GITEE_PAGE))
        )
        buttons_row.addWidget(github_button)
        buttons_row.addWidget(gitee_button)
        buttons_row.addStretch(1)
        manual_layout.addWidget(manual_title)
        manual_layout.addWidget(manual_hint)
        manual_layout.addLayout(buttons_row)
        self.manual_frame.hide()
        layout.addWidget(self.manual_frame)

        bottom_row = QHBoxLayout()
        self.background_button = QPushButton("后台加载")
        self.background_button.setObjectName("smallButton")
        self.background_button.setToolTip("最小化到系统托盘，安装会在后台继续")
        self.background_button.clicked.connect(self._minimize_to_tray)
        self.background_button.hide()
        bottom_row.addStretch(1)
        bottom_row.addWidget(self.background_button)
        self.close_button = QPushButton("关闭")
        self.close_button.setObjectName("primaryButton")
        self.close_button.setMinimumWidth(120)
        self.close_button.clicked.connect(self.close)
        self.close_button.hide()
        bottom_row.addWidget(self.close_button)
        layout.addLayout(bottom_row)

        self.installEventFilter(self)

    # -- tray -------------------------------------------------------------

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = load_application_icon()
        if icon is None:
            icon = QIcon()
        self._tray = QSystemTrayIcon(icon, self)
        self._tray.setToolTip(f"{APP_NAME} · FFmpeg 初始化")
        menu = QMenu()
        show_action = menu.addAction("显示安装窗口")
        show_action.triggered.connect(self._restore_from_tray)
        exit_action = menu.addAction("取消安装并退出")
        exit_action.triggered.connect(self._cancel_install)
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(
            lambda reason: self._restore_from_tray()
            if reason
            in (
                QSystemTrayIcon.ActivationReason.Trigger,
                QSystemTrayIcon.ActivationReason.DoubleClick,
            )
            else None
        )
        self._tray.show()

    def _minimize_to_tray(self) -> None:
        if self._tray is None:
            # No tray support on this session: fall back to the taskbar.
            self.showMinimized()
            return
        self.hide()
        self._tray.showMessage(
            APP_NAME,
            "FFmpeg 正在后台加载，完成后会自动进入主界面。",
            QSystemTrayIcon.MessageIcon.Information,
            4000,
        )

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _cancel_install(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._cancel_requested = True
        self.close()

    def eventFilter(self, watched, event) -> bool:
        if watched is self and event.type() == QEvent.Type.WindowStateChange:
            if self.isMinimized():
                QTimer.singleShot(0, self._minimize_to_tray)
        return super().eventFilter(watched, event)

    def closeEvent(self, event) -> None:
        if self._install_running and not self._cancel_requested:
            # Closing during an install cancels the downloads so the process
            # can exit without background leftovers (severe bug #0).
            self._cancel_requested = True
            if self._cancel_event is not None:
                self._cancel_event.set()
        event.accept()

    # -- wiring -----------------------------------------------------------

    def set_cancel_event(self, cancel_event: threading.Event) -> None:
        self._cancel_event = cancel_event

    def set_install_running(self, running: bool) -> None:
        self._install_running = running
        self.background_button.setVisible(running and not self._failed)

    def report_progress(self, payload: dict) -> None:
        self.bridge.progress.emit(dict(payload))

    def report_done(self, payload: dict) -> None:
        self.bridge.done.emit(dict(payload))

    def _ensure_bar(self, name: str) -> dict[str, QWidget]:
        existing = self._bars.get(name)
        if existing is not None:
            return existing
        row = QWidget()
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(2)
        label = QLabel(name)
        label.setObjectName("hint")
        bar = QProgressBar()
        bar.setObjectName("orangeProgress")
        bar.setRange(0, 1000)
        bar.setTextVisible(True)
        bar.setFormat("%p%")
        row_layout.addWidget(label)
        row_layout.addWidget(bar)
        self.bar_host.addWidget(row)
        entry = {"frame": row, "label": label, "bar": bar}
        self._bars[name] = entry
        return entry

    def _on_progress(self, raw: object) -> None:
        payload = dict(raw) if isinstance(raw, dict) else {}
        stage = str(payload.get("stage") or "")
        name = str(payload.get("name") or "")
        detail = str(payload.get("detail") or "")
        if stage == "download":
            done = int(payload.get("done") or 0)
            total = int(payload.get("total") or 0)
            speed = float(payload.get("speed") or 0)
            eta = payload.get("eta")
            self.title_label.setText("正在下载 FFmpeg")
            bar_entry = self._ensure_bar(name)
            bar = bar_entry["bar"]
            if total > 0:
                bar.setRange(0, 1000)
                bar.setValue(round(done / total * 1000))
                bar.setFormat(
                    f"{done / total * 100:.0f}% · "
                    f"{format_file_size(done)} / {format_file_size(total)}"
                )
            else:
                bar.setRange(0, 0)
                bar.setFormat(f"已下载 {format_file_size(done)}")
            speed_text = f"{format_file_size(speed)}/s" if speed > 0 else "--"
            eta_text = (
                f"预计剩余 {int(eta)} 秒"
                if isinstance(eta, (int, float)) and eta >= 0
                else ""
            )
            bar_entry["label"].setText(f"{name} · 速度 {speed_text} · {eta_text}")
        elif stage == "extract":
            self.title_label.setText("正在解压 FFmpeg …")
            self.stage_label.setText(detail or f"正在解压 {name}")
            if name:
                bar_entry = self._ensure_bar(name)
                bar_entry["bar"].setRange(0, 0)
                bar_entry["bar"].setFormat("解压中")
        else:
            self.title_label.setText(detail or "正在准备 FFmpeg …")
            self.stage_label.setText(detail or "")

    def _on_done(self, raw: object) -> None:
        payload = dict(raw) if isinstance(raw, dict) else {}
        self._install_done = bool(payload.get("installed"))
        self.set_install_running(False)
        if payload.get("error"):
            self._failed = True
            self.title_label.setText("FFmpeg 初始化失败")
            for bar_entry in self._bars.values():
                bar_entry["bar"].setRange(0, 1000)
                bar_entry["bar"].setValue(0)
                bar_entry["bar"].setFormat("失败")
            self.stage_label.setText(str(payload.get("error")))
            self.detail_label.setText(
                f"安装目录：{payload.get('install_dir', FFMPEG_INSTALL_DIR)}"
            )
            self.manual_frame.show()
            self.close_button.show()
            if not self.isVisible() and self._tray is not None:
                self._tray.showMessage(
                    APP_NAME,
                    "FFmpeg 安装失败，请打开安装窗口查看详情。",
                    QSystemTrayIcon.MessageIcon.Critical,
                    6000,
                )


def _write_preferences_document(preferences: dict[str, object]) -> None:
    """Atomically write a complete preferences document."""
    APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
    document = dict(DEFAULT_PREFERENCES)
    document.update(preferences)
    document["config_version"] = PREFERENCES_FORMAT_VERSION
    temporary_path = APP_SETTINGS_PATH.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(APP_SETTINGS_PATH)


def load_app_preferences() -> dict[str, object]:
    """Read preferences, replacing unreadable/pre-1.3.7 files with defaults."""
    preferences = dict(DEFAULT_PREFERENCES)
    valid_document = False
    try:
        loaded = json.loads(APP_SETTINGS_PATH.read_text(encoding="utf-8"))
        loaded_version = _version_tuple(
            loaded.get("config_version") if isinstance(loaded, dict) else None
        )
        if (
            isinstance(loaded, dict)
            and loaded_version is not None
            and loaded_version >= MIN_PREFERENCES_FORMAT_VERSION
        ):
            valid_document = True
            for key in preferences:
                if key in loaded:
                    preferences[key] = loaded[key]
            previous_backend = loaded.get("encoding_backend")
            if "enabled_hw_backends" not in loaded and previous_backend in BACKENDS:
                preferences["enabled_hw_backends"] = (previous_backend,)
    except (OSError, json.JSONDecodeError, UnicodeError):
        pass
    if not valid_document:
        try:
            _write_preferences_document(preferences)
        except OSError:
            pass

    def limited_int(key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(preferences.get(key) or default)
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    preferences["log_max_entries"] = limited_int(
        "log_max_entries", 8, 1, 100
    )
    preferences["log_max_size_mb"] = limited_int(
        "log_max_size_mb", 8, 1, 1024
    )
    preferences["parallel_threshold_minutes"] = limited_int(
        "parallel_threshold_minutes", DEFAULT_PARALLEL_MINUTES, 1, 9999
    )
    preferences["encoder_hyperthread_extra"] = limited_int(
        "encoder_hyperthread_extra", 1, 1, 4
    )
    if preferences.get("encoder_hyperthread_mode") not in {"multiplier", "input"}:
        preferences["encoder_hyperthread_mode"] = "multiplier"
    preferences["window_width"] = limited_int(
        "window_width", 1180, 900, 7680
    )
    preferences["window_height"] = limited_int(
        "window_height", 900, 680, 4320
    )
    return preferences


def single_instance_preferred() -> bool:
    """Whether the single-instance IPC is enabled in the saved preferences."""
    try:
        return bool(load_app_preferences().get("single_instance", True))
    except Exception:
        return True


class CodecFoundryWindow(QMainWindow):
    def __init__(self, ipc_server: QLocalServer | None = None) -> None:
        super().__init__()
        self.preferences = self._load_preferences()
        self.debug_progress_enabled = bool(self.preferences["debug_progress"])
        self.logging_enabled = bool(self.preferences["logging_enabled"])
        self.log_max_entries = int(self.preferences["log_max_entries"])
        self.log_max_size_mb = int(self.preferences["log_max_size_mb"])
        self.check_update_on_startup = bool(self.preferences["check_update_on_startup"])
        self.single_instance_enabled = bool(self.preferences["single_instance"])
        self.drag_animation_enabled = bool(self.preferences["drag_animation"])
        self.parallel_single_video = bool(self.preferences["parallel_single_video"])
        self.parallel_threshold_minutes = int(self.preferences["parallel_threshold_minutes"])
        self.encoder_hyperthread_enabled = bool(
            self.preferences["encoder_hyperthread"]
        )
        self.encoder_hyperthread_mode = str(
            self.preferences["encoder_hyperthread_mode"]
        )
        self.encoder_hyperthread_extra = int(
            self.preferences["encoder_hyperthread_extra"]
        )
        self.prefer_smaller_output = bool(self.preferences["prefer_smaller_output"])
        self.non_strict_validation = bool(self.preferences["non_strict_validation"])
        enabled = self.preferences["enabled_hw_backends"]
        self.enabled_hw_backends = (
            tuple(backend for backend in BACKENDS if backend in enabled)
            if isinstance(enabled, (list, tuple)) else BACKENDS
        )
        self.allow_cpu_encoding = self.preferences["allow_cpu_encoding"] is True
        self._validation_reviews: deque = deque()
        self._validation_review_active = False
        self.cq_values = {
            "hevc": str(self.preferences["cq_hevc"]),
            "av1": str(self.preferences["cq_av1"]),
        }
        self._active_cq_codec = (
            "av1" if self.preferences["codec"] == "AV1" else "hevc"
        )
        try:
            APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
            APP_LOG_DIR.mkdir(parents=True, exist_ok=True)
            storage_error = None
        except OSError as exc:
            storage_error = str(exc)
        self.app_logger = AppLogManager(
            self.logging_enabled,
            self.log_max_entries,
            self.log_max_size_mb,
        )
        self.settings_window: SettingsDialog | None = None
        self.setWindowTitle(APP_TITLE)
        source_icon = load_application_icon()
        if source_icon is not None:
            self.setWindowIcon(source_icon)
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAcceptDrops(True)
        self.setMinimumSize(900, 680)
        self.resize(
            int(self.preferences["window_width"]),
            int(self.preferences["window_height"]),
        )

        self.bridge = BackendBridge(self)
        self.bridge.log_message.connect(self._log)
        self.bridge.backend_event.connect(self._handle_backend_event)
        self.bridge.finished.connect(self._finish)
        self.bridge.update_result.connect(self._on_update_result)

        self.ipc_server = ipc_server
        if ipc_server is not None:
            ipc_server.newConnection.connect(self._accept_ipc_connection)
        self.worker: threading.Thread | None = None
        self.controller: ProcessController | None = None
        self.scheduler: LiveScheduler | None = None
        self.intake_queue: queue.Queue | None = None
        self.closing = False
        self.close_finalized = False
        self.log_lines: list[str] = []
        self.log_saved_path: Path | None = None
        self.report_path: str | None = None
        self.batch_skipped_count = 0
        self.total_equivalent_frames = 0.0
        self.session_completed_equivalent = 0.0
        self.session_completed_count = 0
        self.session_total_count = 0
        self.active_slot_files: dict[int, str] = {}
        self.slot_widgets: dict[int, dict[str, QWidget]] = {}
        self.slot_states: dict[int, dict[str, object]] = {}
        self.task_widgets: dict[str, dict[str, QWidget]] = {}
        self.task_records: dict[str, dict[str, object]] = {}
        self.waiting_order: list[str] = []
        self.hlm_path: Path | None = None
        self.last_batch_args: list[str] = []
        self.pending_restarts: dict[str, dict[str, object]] = {}
        self.restart_batch_active = False
        self.restart_batch_keys: set[str] = set()
        self.restart_keys: set[str] = set()
        self.batch_cancelled_count = 0
        self.failure_alert_shown = False
        self.pause_in_progress = False
        self.paused_batch_active = False
        self.restored_progress: dict[str, float | int] | None = None
        self.resume_completed_offset = 0.0
        self.restored_failed_details: list[str] = []
        self._update_check_running = False
        self._active_drag_key: str | None = None
        self._drag_index = 0
        self._resize_edge: str | None = None
        self._resize_start_geometry: QRect | None = None
        self._resize_start_global: QPoint | None = None
        self._sidebar_sizes_initialized = False
        self._drop_indicator: QFrame | None = None
        self._reflow_animations: dict[str, QPropertyAnimation] = {}
        app_instance = QApplication.instance()
        if app_instance is not None:
            app_instance.installEventFilter(self)

        self._build_ui()
        self._apply_preferences()
        self._apply_responsive_layout()

        self.close_timer = QTimer(self)
        self.close_timer.setInterval(100)
        self.close_timer.timeout.connect(self._finish_close_when_ready)
        self._log(f"[启动] {APP_TITLE} · 配置目录：{APP_DATA_DIR}")
        if storage_error or self.app_logger.last_error:
            self._log(
                f"[警告] 无法初始化 Roaming 配置/日志目录："
                f"{storage_error or self.app_logger.last_error}"
            )

    @staticmethod
    def _load_preferences() -> dict[str, object]:
        return load_app_preferences()

    def _build_ui(self) -> None:
        surface = QWidget()
        surface.setObjectName("windowSurface")
        self.setCentralWidget(surface)
        root = QVBoxLayout(surface)
        root.setContentsMargins(1, 1, 1, 1)
        root.setSpacing(0)
        self.title_bar = TitleBar(self)
        root.addWidget(self.title_bar)

        body = QWidget()
        body.setObjectName("body")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        root.addWidget(body, 1)

        header = QWidget()
        header.setMinimumHeight(102)
        header.setMaximumHeight(118)
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(36, 14, 36, 8)
        header_layout.setSpacing(0)
        brand = QLabel(APP_NAME)
        brand.setObjectName("brand")
        brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tagline = QLabel("HEVC / AV1 · NVIDIA / AMD / Intel / CPU")
        tagline.setObjectName("tagline")
        tagline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tagline.setMinimumHeight(29)
        tagline.setWordWrap(False)
        divider = QFrame()
        divider.setObjectName("headerDivider")
        divider.setFixedHeight(1)
        header_layout.addWidget(brand)
        header_layout.addWidget(tagline)
        header_layout.addWidget(divider)
        body_layout.addWidget(header)

        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.setHandleWidth(6)
        body_layout.addWidget(self.main_splitter, 1)

        self.left_shell = QWidget()
        self.left_shell.setObjectName("contentHost")
        left_layout = QVBoxLayout(self.left_shell)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)
        self.main_splitter.addWidget(self.left_shell)

        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("contentHost")
        content.setMinimumWidth(760)
        self.content_layout = QVBoxLayout(content)
        self.content_layout.setContentsMargins(36, 8, 30, 12)
        self.content_layout.setSpacing(12)
        self.content_scroll.setWidget(content)
        left_layout.addWidget(self.content_scroll, 1)

        self._build_inputs()
        self._build_parameters()
        self._build_progress()

        bottom = QWidget()
        bottom.setObjectName("contentHost")
        self.bottom_layout = QVBoxLayout(bottom)
        self.bottom_layout.setContentsMargins(36, 7, 30, 10)
        self.bottom_layout.setSpacing(8)
        self._build_log_panel()
        self._build_actions()
        left_layout.addWidget(bottom, 0)

        self._build_task_sidebar()
        self.main_splitter.addWidget(self.task_sidebar)
        self.main_splitter.setStretchFactor(0, 3)
        self.main_splitter.setStretchFactor(1, 1)

        self.status_label = QLabel("就绪 · 默认 HEVC / CQ 23 / 保持分辨率与帧率")
        self.status_label.setObjectName("statusBar")
        self.status_label.setFixedHeight(self._status_bar_height())
        body_layout.addWidget(self.status_label)

    def _apply_preferences(self) -> None:
        values = self.preferences
        self.codec_combo.blockSignals(True)
        self.codec_combo.setCurrentText(str(values["codec"]))
        self.codec_combo.blockSignals(False)
        self._active_cq_codec = "av1" if self.codec_combo.currentText() == "AV1" else "hevc"
        self.cq_edit.setText(self.cq_values[self._active_cq_codec])
        self.maxrate_edit.setText(str(values["maxrate"]))
        self.bufsize_edit.setText(str(values["bufsize"]))
        self.resolution_edit.setText(str(values["resolution"]))
        self.fps_edit.setText(str(values["fps"]))
        self.preset_combo.setCurrentText(str(values["preset"]))
        self.multipass_combo.setCurrentText(str(values["multipass"]))
        self.lookahead_edit.setText(str(values["lookahead"]))
        self.container_combo.setCurrentText(str(values["container"]))
        self.output_edit.setText(str(values["output_dir"]))
        self.recursive_check.setChecked(bool(values["recursive"]))
        self.overwrite_check.setChecked(bool(values["overwrite"]))
        self.subtitle_check.setChecked(bool(values["copy_subtitles"]))
        self.affinity_check.setChecked(bool(values["cpu_affinity"]))
        self._toggle_debug_slots(self.debug_progress_enabled)
        if bool(values["window_maximized"]):
            QTimer.singleShot(0, lambda: self.set_maximized(True))

    def _collect_preferences(self) -> dict[str, object]:
        normal_size = self.normalGeometry().size() if self.isMaximized() else self.size()
        self.cq_values[self._active_cq_codec] = self.cq_edit.text().strip()
        return {
            "config_version": PREFERENCES_FORMAT_VERSION,
            "codec": self.codec_combo.currentText(),
            "cq_hevc": self.cq_values["hevc"],
            "cq_av1": self.cq_values["av1"],
            "maxrate": self.maxrate_edit.text().strip(),
            "bufsize": self.bufsize_edit.text().strip(),
            "resolution": self.resolution_edit.text().strip(),
            "fps": self.fps_edit.text().strip(),
            "preset": self.preset_combo.currentText(),
            "multipass": self.multipass_combo.currentText(),
            "lookahead": self.lookahead_edit.text().strip(),
            "container": self.container_combo.currentText(),
            "output_dir": self.output_edit.text().strip(),
            "recursive": self.recursive_check.isChecked(),
            "overwrite": self.overwrite_check.isChecked(),
            "copy_subtitles": self.subtitle_check.isChecked(),
            "cpu_affinity": self.affinity_check.isChecked(),
            "debug_progress": self.debug_progress_enabled,
            "logging_enabled": self.logging_enabled,
            "log_max_entries": self.log_max_entries,
            "log_max_size_mb": self.log_max_size_mb,
            "check_update_on_startup": self.check_update_on_startup,
            "single_instance": self.single_instance_enabled,
            "drag_animation": self.drag_animation_enabled,
            "parallel_single_video": self.parallel_single_video,
            "parallel_threshold_minutes": self.parallel_threshold_minutes,
            "encoder_hyperthread": self.encoder_hyperthread_enabled,
            "encoder_hyperthread_mode": self.encoder_hyperthread_mode,
            "encoder_hyperthread_extra": self.encoder_hyperthread_extra,
            "prefer_smaller_output": self.prefer_smaller_output,
            "non_strict_validation": self.non_strict_validation,
            "enabled_hw_backends": self.enabled_hw_backends,
            "allow_cpu_encoding": self.allow_cpu_encoding,
            "window_width": max(900, normal_size.width()),
            "window_height": max(680, normal_size.height()),
            "window_maximized": self.isMaximized(),
        }

    def _save_preferences(self) -> bool:
        try:
            _write_preferences_document(self._collect_preferences())
            return True
        except OSError as exc:
            self._log(f"[警告] 无法保存个性化设置：{exc}")
            return False

    def _section_header(self, text: str, controls: list[QWidget] | None = None) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        title = QLabel(text)
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        layout.addStretch(1)
        for control in controls or []:
            layout.addWidget(control)
        return row

    @staticmethod
    def _small_button(text: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("smallButton")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setMinimumHeight(30)
        return button

    def _build_inputs(self) -> None:
        add_video = self._small_button("添加视频")
        add_folder = self._small_button("添加目录")
        remove = self._small_button("移除")
        clear = self._small_button("清空")
        add_video.clicked.connect(self.add_files)
        add_folder.clicked.connect(self.add_directory)
        remove.clicked.connect(self.remove_selected)
        clear.clicked.connect(self.clear_inputs)
        self.content_layout.addWidget(
            self._section_header("输入视频 / 目录（支持拖放）", [add_video, add_folder, remove, clear])
        )

        self.input_list = DropInputList()
        self.input_list.paths_dropped.connect(self._handle_dropped_paths)
        self.input_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.input_list.setToolTip("可将视频文件或文件夹直接拖到此处")
        self.input_list.setMinimumHeight(82)
        self.input_list.setMaximumHeight(118)
        self.content_layout.addWidget(self.input_list)

        output_row = QWidget()
        row = QHBoxLayout(output_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        label = QLabel("输出目录")
        label.setMinimumWidth(68)
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("留空则输出到源目录")
        browse = self._small_button("浏览")
        browse.clicked.connect(self.choose_output)
        row.addWidget(label)
        row.addWidget(self.output_edit, 1)
        row.addWidget(browse)
        self.content_layout.addWidget(output_row)
        hint = QLabel("留空：输出到源目录；若与源文件同名同扩展名，则使用 compressed 子目录")
        hint.setObjectName("hint")
        hint.setContentsMargins(76, 0, 0, 0)
        self.content_layout.addWidget(hint)

    def _build_parameters(self) -> None:
        panel = QFrame()
        panel.setObjectName("panel")
        grid = QGridLayout(panel)
        grid.setContentsMargins(16, 13, 16, 13)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(7)

        self.codec_combo = QComboBox()
        self.codec_combo.addItems(["HEVC（默认）", "AV1"])
        self.cq_edit = QLineEdit("23")
        self.codec_combo.currentTextChanged.connect(self._on_codec_changed)
        self.maxrate_edit = QLineEdit()
        self.maxrate_edit.setPlaceholderText("如 20M")
        self.bufsize_edit = QLineEdit()
        self.bufsize_edit.setPlaceholderText("默认=maxrate")
        self.resolution_edit = QLineEdit()
        self.resolution_edit.setPlaceholderText("保持原分辨率")
        self.fps_edit = QLineEdit()
        self.fps_edit.setPlaceholderText("保持原帧率")
        self.preset_combo = QComboBox()
        self.preset_combo.addItems([f"p{i}" for i in range(1, 8)])
        self.preset_combo.setCurrentText("p7")
        self.multipass_combo = QComboBox()
        self.multipass_combo.addItems(["disabled", "qres", "fullres"])
        self.multipass_combo.setCurrentText("fullres")

        fields = [
            ("编码", self.codec_combo),
            ("CQ 质量", self.cq_edit),
            ("最大码率", self.maxrate_edit),
            ("VBV 缓冲", self.bufsize_edit),
            ("分辨率", self.resolution_edit),
            ("帧率", self.fps_edit),
            ("Preset", self.preset_combo),
            ("多遍分析", self.multipass_combo),
        ]
        for index, (label_text, widget) in enumerate(fields):
            row, column = divmod(index, 4)
            field_column = column * 2
            label = QLabel(label_text)
            label.setObjectName("hint")
            grid.addWidget(label, row * 2, field_column)
            grid.addWidget(widget, row * 2 + 1, field_column, 1, 2)
            grid.setColumnStretch(field_column + 1, 1)

        advanced = QWidget()
        advanced_layout = QHBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 4, 0, 0)
        advanced_layout.setSpacing(8)
        advanced_hint = QLabel("CQ 越低质量越高 · 最大码率留空 = 无限制")
        advanced_hint.setObjectName("hint")
        self.lookahead_edit = QLineEdit("30")
        self.lookahead_edit.setFixedWidth(58)
        self.container_combo = QComboBox()
        self.container_combo.addItems(["mp4", "mkv"])
        self.container_combo.setFixedWidth(74)
        advanced_layout.addWidget(advanced_hint, 1)
        advanced_layout.addWidget(QLabel("Lookahead"))
        advanced_layout.addWidget(self.lookahead_edit)
        advanced_layout.addWidget(QLabel("容器"))
        advanced_layout.addWidget(self.container_combo)
        grid.addWidget(advanced, 4, 0, 1, 8)

        checks = QWidget()
        checks_layout = QHBoxLayout(checks)
        checks_layout.setContentsMargins(0, 2, 0, 0)
        checks_layout.setSpacing(18)
        self.recursive_check = QCheckBox("递归扫描目录")
        self.overwrite_check = QCheckBox("覆盖已有输出")
        self.subtitle_check = QCheckBox("复制字幕")
        self.subtitle_check.setChecked(True)
        self.affinity_check = QCheckBox("CPU 核心分组")
        self.affinity_check.setChecked(True)
        for checkbox in (
            self.recursive_check,
            self.overwrite_check,
            self.subtitle_check,
            self.affinity_check,
        ):
            checks_layout.addWidget(checkbox)
        checks_layout.addStretch(1)
        grid.addWidget(checks, 5, 0, 1, 8)
        self.content_layout.addWidget(panel)

    @staticmethod
    def _codec_key(codec_text: str) -> str:
        return "av1" if codec_text == "AV1" else "hevc"

    @staticmethod
    def _format_cq(value: float) -> str:
        return f"{value:.3f}".rstrip("0").rstrip(".")

    def _on_codec_changed(self, codec_text: str) -> None:
        target_codec = self._codec_key(codec_text)
        source_codec = self._active_cq_codec
        if target_codec == source_codec:
            return
        current_text = self.cq_edit.text().strip()
        self.cq_values[source_codec] = current_text
        try:
            mapped = mapped_cq(float(current_text), source_codec, target_codec)
            target_text = self._format_cq(mapped)
        except ValueError:
            target_text = self.cq_values[target_codec]
        self.cq_values[target_codec] = target_text
        self._active_cq_codec = target_codec
        self.cq_edit.setText(target_text)

    def _build_progress(self) -> None:
        self.overall_detail = QLabel("总进度 0.0% · 等待任务")
        self.overall_detail.setObjectName("hint")
        self.content_layout.addWidget(
            self._section_header("编码引擎进度", [self.overall_detail])
        )
        self.overall_progress = QProgressBar()
        self.overall_progress.setObjectName("overallProgress")
        self.overall_progress.setRange(0, 1000)
        self.overall_progress.setTextVisible(False)
        self.content_layout.addWidget(self.overall_progress)

        engine_viewport = QFrame()
        engine_viewport.setObjectName("engineViewport")
        engine_viewport.setMinimumHeight(164)
        engine_layout = QVBoxLayout(engine_viewport)
        engine_layout.setContentsMargins(7, 7, 7, 7)
        engine_layout.setSpacing(0)
        self.slot_scroll = QScrollArea()
        self.slot_scroll.setWidgetResizable(True)
        self.slot_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.slot_scroll.setMinimumHeight(0)
        self.slot_host = QWidget()
        self.slot_host.setObjectName("engineHost")
        self.slot_layout = QGridLayout(self.slot_host)
        self.slot_layout.setContentsMargins(0, 0, 0, 0)
        self.slot_layout.setSpacing(7)
        self.slot_scroll.setWidget(self.slot_host)
        engine_layout.addWidget(self.slot_scroll)
        self.engine_viewport = engine_viewport
        self.content_layout.addWidget(engine_viewport, 1)

    def _build_log_panel(self) -> None:
        clear = self._small_button("清空日志")
        clear.clicked.connect(self.clear_log)
        self.bottom_layout.addWidget(self._section_header("运行信息", [clear]))
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMinimumHeight(96)
        self.log_edit.setMaximumHeight(150)
        self.log_edit.setMaximumBlockCount(10000)
        self.log_edit.setFont(QFont("Consolas", 9))
        self.bottom_layout.addWidget(self.log_edit)

    def _build_actions(self) -> None:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        help_button = QPushButton("详细帮助")
        help_button.setObjectName("primaryButton")
        help_button.clicked.connect(self.show_help)
        self.stop_button = QPushButton("停止全部")
        self.stop_button.setObjectName("dangerButton")
        self.stop_button.clicked.connect(self.stop_all)
        self.stop_button.setEnabled(False)
        self.pause_button = QPushButton("暂停全部")
        self.pause_button.setObjectName("primaryButton")
        self.pause_button.clicked.connect(self.pause_all)
        self.pause_button.setEnabled(False)
        self.start_button = QPushButton("开始压制")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setMinimumWidth(180)
        self.start_button.clicked.connect(self.start)
        layout.addWidget(help_button)
        layout.addStretch(1)
        layout.addWidget(self.pause_button)
        layout.addWidget(self.stop_button)
        layout.addWidget(self.start_button)
        self.bottom_layout.addWidget(row)

    def _build_task_sidebar(self) -> None:
        sidebar = QWidget()
        sidebar.setMinimumWidth(360)
        sidebar.setMaximumWidth(760)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(10, 8, 20, 12)
        title = QLabel("编码队列")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.task_scroll = scroll
        self.task_host = TaskHostWidget()
        self.task_host.setObjectName("contentHost")
        self.task_host.on_resize = self._on_task_host_resized
        self.task_layout = QVBoxLayout(self.task_host)
        # Positions are managed by _rebuild_task_sidebar's real-height stack;
        # disable the layout's own relayout so Qt never overrides them.
        self.task_layout.setEnabled(False)
        self.task_layout.setContentsMargins(0, 0, 0, 0)
        self.task_layout.setSpacing(6)
        self.task_layout.addStretch(1)
        scroll.setWidget(self.task_host)
        layout.addWidget(scroll, 1)
        self.retry_all_button = QPushButton("一键重试全部失败任务")
        self.retry_all_button.setObjectName("primaryButton")
        self.retry_all_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_all_button.clicked.connect(self._retry_all_failed)
        self.retry_all_button.hide()
        layout.addWidget(self.retry_all_button)
        self.task_sidebar = sidebar

    def toggle_maximized(self) -> None:
        self.set_maximized(not self.isMaximized())

    def set_maximized(self, maximized: bool) -> None:
        if maximized:
            self.showMaximized()
        else:
            self.showNormal()
        self._sync_maximize_button()

    def _sync_maximize_button(self) -> None:
        if not hasattr(self, "title_bar"):
            return
        if self.isMaximized():
            self.title_bar.maximize_button.setText("❐")
            self.title_bar.maximize_button.setToolTip("还原")
        else:
            self.title_bar.maximize_button.setText("□")
            self.title_bar.maximize_button.setToolTip("最大化")

    def _resize_edge_at(self, position: QPoint) -> str | None:
        """Edge mask inside the window's 3-logical-pixel border, else None."""
        margin = 3
        rect = self.rect()
        if rect.width() <= 0 or rect.height() <= 0:
            return None
        on_left = position.x() <= margin
        on_right = position.x() >= rect.width() - margin
        on_top = position.y() <= margin
        on_bottom = position.y() >= rect.height() - margin
        if not (on_left or on_right or on_top or on_bottom):
            return None
        parts = []
        if on_left:
            parts.append("l")
        if on_right:
            parts.append("r")
        if on_top:
            parts.append("t")
        if on_bottom:
            parts.append("b")
        return "".join(parts)

    _RESIZE_CURSORS = {
        "l": Qt.CursorShape.SizeHorCursor,
        "r": Qt.CursorShape.SizeHorCursor,
        "t": Qt.CursorShape.SizeVerCursor,
        "b": Qt.CursorShape.SizeVerCursor,
        "lt": Qt.CursorShape.SizeFDiagCursor,
        "rb": Qt.CursorShape.SizeFDiagCursor,
        "rt": Qt.CursorShape.SizeBDiagCursor,
        "lb": Qt.CursorShape.SizeBDiagCursor,
    }

    def _update_resize_cursor(self, global_position: QPoint) -> None:
        if self.isMaximized() or self.isFullScreen():
            return
        edge = self._resize_edge_at(self.mapFromGlobal(global_position))
        if edge and edge in self._RESIZE_CURSORS:
            target = self._RESIZE_CURSORS[edge]
            if self.cursor().shape() != target:
                self.setCursor(target)
        elif self.cursor().shape() != Qt.CursorShape.ArrowCursor:
            self.unsetCursor()

    def _apply_resize_delta(self, global_position: QPoint) -> None:
        if (
            not self._resize_edge
            or self._resize_start_geometry is None
            or self._resize_start_global is None
        ):
            return
        delta = global_position - self._resize_start_global
        edge = self._resize_edge
        geometry = QRect(self._resize_start_geometry)
        min_width = self.minimumWidth()
        min_height = self.minimumHeight()
        if "l" in edge:
            geometry.setLeft(
                min(geometry.right() - min_width, geometry.left() + delta.x())
            )
        if "r" in edge:
            geometry.setRight(
                max(geometry.left() + min_width, geometry.right() + delta.x())
            )
        if "t" in edge:
            geometry.setTop(
                min(geometry.bottom() - min_height, geometry.top() + delta.y())
            )
        if "b" in edge:
            geometry.setBottom(
                max(geometry.top() + min_height, geometry.bottom() + delta.y())
            )
        self.setGeometry(geometry)

    def eventFilter(self, watched, event) -> bool:
        """Frameless window: resize via a 3px border on all four edges/corners.

        Everything works in Qt logical coordinates, so DPI scaling can never
        shift the hit zone away from the visible window border.  The handler
        does not depend on which child widget received the event: any mouse
        event whose global position falls inside this window's rectangle is
        eligible, which keeps the right border working even when it is covered
        by scrollbars or the task sidebar.
        """
        if getattr(self, "close_finalized", False) or getattr(self, "closing", False):
            return super().eventFilter(watched, event)
        event_type = event.type()
        if event_type not in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonRelease,
        ):
            return super().eventFilter(watched, event)
        if event_type == QEvent.Type.MouseButtonPress:
            if (
                event.button() == Qt.MouseButton.LeftButton
                and not self.isMaximized()
                and not self.isFullScreen()
            ):
                global_position = event.globalPosition().toPoint()
                if self._position_belongs_to_window(global_position):
                    edge = self._resize_edge_at(
                        self.mapFromGlobal(global_position)
                    )
                    if edge:
                        self._resize_edge = edge
                        self._resize_start_geometry = QRect(self.geometry())
                        self._resize_start_global = global_position
                        return True
        elif event_type == QEvent.Type.MouseMove:
            if self._resize_edge:
                self._apply_resize_delta(event.globalPosition().toPoint())
                return True
            if not event.buttons():
                global_position = event.globalPosition().toPoint()
                if self._position_belongs_to_window(global_position):
                    self._update_resize_cursor(global_position)
        elif event_type == QEvent.Type.MouseButtonRelease:
            if self._resize_edge and event.button() == Qt.MouseButton.LeftButton:
                self._resize_edge = None
                self._resize_start_geometry = None
                self._resize_start_global = None
                self.unsetCursor()
                return True
        return super().eventFilter(watched, event)

    def _position_belongs_to_window(self, global_position: QPoint) -> bool:
        """True when the position is over this window and not a popup above it."""
        if not self.frameGeometry().contains(global_position):
            return False
        top_widget = QApplication.widgetAt(global_position)
        return top_widget is None or top_widget.window() is self

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()
        self._layout_slot_cards()
        self._sync_maximize_button()
        if hasattr(self, "status_label"):
            self.status_label.setFixedHeight(self._status_bar_height())

    def _status_bar_height(self) -> int:
        """Scale from a compact 1080p bar to the existing comfortable 4K size."""
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return 18
        physical_height = screen.availableGeometry().height() * screen.devicePixelRatio()
        return self._status_bar_height_for_physical_screen(physical_height)

    @staticmethod
    def _status_bar_height_for_physical_screen(physical_height: float) -> int:
        scale = max(0.0, min(1.0, (physical_height - 1080.0) / 1080.0))
        return round(18 + 9 * scale)

    def _task_sidebar_width(self) -> int:
        """Scale the queue from roughly 300 px at 1080p to 600 px at 4K."""

        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return 300
        physical_height = screen.availableGeometry().height() * screen.devicePixelRatio()
        return self._task_sidebar_width_for_physical_screen(physical_height)

    @staticmethod
    def _task_sidebar_width_for_physical_screen(physical_height: float) -> int:
        scale = max(0.0, min(1.0, (physical_height - 1080.0) / 1080.0))
        return round(360 + 240 * scale)

    def _apply_responsive_layout(self) -> None:
        if not hasattr(self, "task_sidebar"):
            return
        show_sidebar = self.width() >= 1380 and self.height() >= 760
        self.task_sidebar.setVisible(show_sidebar)
        # The splitter handle stays draggable: the sidebar width is bounded but
        # never locked (min != max), and the initial proportion is set only once.
        self.task_sidebar.setMinimumWidth(360)
        self.task_sidebar.setMaximumWidth(760)
        if not self._sidebar_sizes_initialized and show_sidebar:
            self._sidebar_sizes_initialized = True
            available = max(1, self.main_splitter.width())
            sidebar_width = self._task_sidebar_width()
            left_width = max(760, available - sidebar_width)
            self.main_splitter.setSizes([left_width, sidebar_width])
        handle = self.main_splitter.handle(1)
        if handle is not None and handle.cursor().shape() != Qt.CursorShape.SizeHorCursor:
            handle.setCursor(Qt.CursorShape.SizeHorCursor)
        left_margin = 36 if self.width() >= 980 else 22
        self.content_layout.setContentsMargins(left_margin, 8, 30, 12)
        self.bottom_layout.setContentsMargins(left_margin, 7, 30, 10)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(
            url.isLocalFile() for url in event.mimeData().urls()
        ):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event) -> None:
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self._handle_dropped_paths(paths)
            event.acceptProposedAction()
            return
        event.ignore()

    def _handle_dropped_paths(self, paths: Sequence[str]) -> None:
        accepted: list[str] = []
        hlm_files: list[Path] = []
        rejected = 0
        for raw_path in paths:
            path = Path(raw_path).expanduser()
            if path.is_file() and path.suffix.lower() == ".hlm":
                hlm_files.append(path)
            elif path.is_dir() or (path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS):
                accepted.append(str(path))
            else:
                rejected += 1
        if hlm_files:
            if len(hlm_files) > 1 or accepted:
                QMessageBox.warning(self, APP_TITLE, "一次只能导入一份 HLM，且不能与普通输入混用。")
            else:
                try:
                    self.import_hlm(hlm_files[0])
                except TranscodeError as exc:
                    QMessageBox.critical(self, APP_TITLE, str(exc))
            return
        if accepted:
            self._append_inputs(accepted)
        if rejected:
            self._set_status(
                f"已拖入 {len(accepted)} 个视频/目录；忽略 {rejected} 个非视频项目"
            )

    def add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "选择视频或 FlashCut HLM",
            THIS_PC_SHELL_PATH,
            "视频 / HLM (*.mp4 *.mkv *.mov *.avi *.webm *.ts *.m2ts *.wmv *.m4v *.mpeg *.mpg *.HLM);;所有文件 (*.*)",
        )
        if any(Path(path).suffix.lower() == ".hlm" for path in paths):
            self._handle_dropped_paths(paths)
        else:
            self._append_inputs(paths)

    def import_hlm(self, path: str | Path) -> None:
        manifest = Path(path).expanduser().resolve()
        document = load_hlm_document(manifest)
        source = hlm_source_path(document, manifest)
        defaults = hlm_processing_defaults(document, manifest)
        self.input_list.clear()
        for job in document["processing"]["jobs"]:
            job_id = str(job.get("id") or "")
            stem = str(job.get("output_stem") or job_id)
            start = float(job.get("start", 0) or 0)
            end = float(job.get("end", 0) or 0)
            self.input_list.addItem(f"{stem}  ·  原片 {source.name}  ·  {start:.3f}s-{end:.3f}s")
            self.input_list.item(self.input_list.count() - 1).setData(
                Qt.ItemDataRole.UserRole,
                job_id,
            )
        self.hlm_path = manifest
        self.codec_combo.setCurrentText("AV1" if defaults["codec"] == "av1" else "HEVC（默认）")
        self.container_combo.setCurrentText(str(defaults["container"]))
        output_dir = defaults["output_dir"]
        self.output_edit.setText(str(output_dir) if output_dir else "")
        self.overwrite_check.setChecked(bool(defaults["overwrite"]))
        self.subtitle_check.setChecked(bool(defaults["copy_subtitles"]))
        self._set_status(f"已从 {manifest.name} 载入 {self.input_list.count()} 个 HL 视频任务")
        self._log(f"[HLM] 已载入：{manifest}；原片：{source}")

    def add_directory(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "选择视频目录", THIS_PC_SHELL_PATH
        )
        if path:
            self._append_inputs([path])

    def _append_inputs(self, paths: Sequence[str]) -> None:
        if paths and self.hlm_path is not None:
            self.input_list.clear()
            self.hlm_path = None
        existing = {self.input_list.item(i).text() for i in range(self.input_list.count())}
        for path in paths:
            normalized = str(Path(path).expanduser().resolve())
            if normalized not in existing:
                self.input_list.addItem(normalized)
                existing.add(normalized)
        self._set_status(f"已选择 {self.input_list.count()} 个输入项")

    def remove_selected(self) -> None:
        for item in self.input_list.selectedItems():
            self.input_list.takeItem(self.input_list.row(item))
        self._set_status(f"已选择 {self.input_list.count()} 个输入项")

    def clear_inputs(self) -> None:
        self.input_list.clear()
        self.hlm_path = None
        self._set_status("输入列表已清空")

    def choose_output(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择输出目录")
        if path:
            self.output_edit.setText(str(Path(path).resolve()))

    def clear_log(self) -> None:
        self.log_edit.clear()
        self.log_lines.clear()

    def show_settings(self) -> None:
        if self.settings_window is not None and self.settings_window.isVisible():
            self.settings_window.raise_()
            self.settings_window.activateWindow()
            return
        dialog = SettingsDialog(self)
        self.settings_window = dialog
        dialog.destroyed.connect(lambda: setattr(self, "settings_window", None))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def apply_settings_dialog(self, dialog: SettingsDialog) -> None:
        previous_debug = self.debug_progress_enabled
        previous_hyperthread = (
            self.encoder_hyperthread_enabled,
            self.encoder_hyperthread_mode,
            self.encoder_hyperthread_extra,
        )
        self.debug_progress_enabled = dialog.debug_check.isChecked()
        self.check_update_on_startup = dialog.update_check.isChecked()
        self.single_instance_enabled = dialog.single_instance_check.isChecked()
        self.drag_animation_enabled = dialog.drag_animation_check.isChecked()
        self.parallel_single_video = dialog.parallel_single_check.isChecked()
        self.parallel_threshold_minutes = dialog.parallel_minutes_spin.value()
        self.encoder_hyperthread_enabled = dialog.hyperthread_check.isChecked()
        self.encoder_hyperthread_mode = str(
            dialog.hyperthread_mode_combo.currentData()
        )
        self.encoder_hyperthread_extra = dialog.hyperthread_extra_spin.value()
        self.prefer_smaller_output = dialog.best_output_check.isChecked()
        self.non_strict_validation = dialog.non_strict_check.isChecked()
        self.enabled_hw_backends = tuple(
            backend for backend, check in dialog.hardware_checks.items() if check.isChecked()
        )
        self.allow_cpu_encoding = dialog.allow_cpu_check.isChecked()
        self.logging_enabled = dialog.logging_check.isChecked()
        self.log_max_entries = dialog.max_entries_spin.value()
        self.log_max_size_mb = dialog.max_size_spin.value()
        self.app_logger.configure(
            self.logging_enabled,
            self.log_max_entries,
            self.log_max_size_mb,
        )
        if self.debug_progress_enabled != previous_debug:
            self._toggle_debug_slots(self.debug_progress_enabled)
        saved = self._save_preferences()
        if self.logging_enabled and self.app_logger.last_error:
            QMessageBox.warning(
                self,
                APP_TITLE,
                f"日志设置已保存，但无法打开主日志：\n{self.app_logger.last_error}",
            )
        self._log(
            f"[设置] 日志={'开启' if self.logging_enabled else '关闭'} · "
            f"最多 {self.log_max_entries} 个 · 单文件 {self.log_max_size_mb} MB"
        )
        hyperthread_changed = previous_hyperthread != (
            self.encoder_hyperthread_enabled,
            self.encoder_hyperthread_mode,
            self.encoder_hyperthread_extra,
        )
        running = bool(self.scheduler and self.scheduler.has_work()) or bool(
            self.worker and self.worker.is_alive() and not self.start_button.isEnabled()
        )
        if hyperthread_changed and running:
            QMessageBox.information(
                self,
                APP_TITLE,
                "编码核心超线程设置已保存，将在下次压制时生效。",
            )
        self._set_status("个性化设置已保存" if saved else "设置已应用，但配置文件保存失败")

    def open_log_folder(self) -> None:
        try:
            APP_LOG_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.critical(self, APP_TITLE, f"无法创建日志文件夹：\n{exc}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(APP_LOG_DIR))):
            QMessageBox.warning(self, APP_TITLE, f"无法打开日志文件夹：\n{APP_LOG_DIR}")

    def reset_defaults(self) -> None:
        if self.worker and self.worker.is_alive():
            QMessageBox.information(self, APP_TITLE, "任务运行中，不能重置参数。")
            return
        self.codec_combo.blockSignals(True)
        self.codec_combo.setCurrentIndex(0)
        self.codec_combo.blockSignals(False)
        self.cq_values = {
            "hevc": str(DEFAULT_PREFERENCES["cq_hevc"]),
            "av1": str(DEFAULT_PREFERENCES["cq_av1"]),
        }
        self._active_cq_codec = "hevc"
        self.cq_edit.setText(self.cq_values["hevc"])
        self.maxrate_edit.clear()
        self.bufsize_edit.clear()
        self.resolution_edit.clear()
        self.fps_edit.clear()
        self.preset_combo.setCurrentText("p7")
        self.multipass_combo.setCurrentText("fullres")
        self.lookahead_edit.setText("30")
        self.container_combo.setCurrentText("mp4")
        self.recursive_check.setChecked(False)
        self.overwrite_check.setChecked(False)
        self.subtitle_check.setChecked(True)
        self.affinity_check.setChecked(True)
        self.debug_progress_enabled = False
        self._toggle_debug_slots(False)
        self._save_preferences()
        self._set_status("已恢复默认参数")

    def _validate_and_build_args(self) -> list[str] | None:
        if self.hlm_path is not None:
            inputs = ["--hlm", str(self.hlm_path)]
            for index in range(self.input_list.count()):
                job_id = self.input_list.item(index).data(Qt.ItemDataRole.UserRole)
                if job_id:
                    inputs.extend(["--hlm-job", str(job_id)])
        else:
            inputs = [self.input_list.item(i).text() for i in range(self.input_list.count())]
        if not inputs or (self.hlm_path is not None and self.input_list.count() == 0):
            QMessageBox.warning(self, APP_TITLE, "请先添加至少一个视频、目录或 HLM 任务。")
            return None
        try:
            cq = float(self.cq_edit.text().strip())
            if not math.isfinite(cq) or not 0 <= cq <= 51:
                raise ValueError("CQ 必须在 0 到 51 之间")
            lookahead = int(self.lookahead_edit.text().strip())
            if not 0 <= lookahead <= 32:
                raise ValueError("Lookahead 必须在 0 到 32 之间")
            if self.maxrate_edit.text().strip():
                parse_bitrate(self.maxrate_edit.text().strip())
            if self.bufsize_edit.text().strip():
                if not self.maxrate_edit.text().strip():
                    raise ValueError("设置 VBV 缓冲前必须先设置最大码率")
                parse_bitrate(self.bufsize_edit.text().strip())
            if self.resolution_edit.text().strip():
                parse_resolution(self.resolution_edit.text().strip())
            if self.fps_edit.text().strip():
                parse_fps(self.fps_edit.text().strip())
        except (ValueError, argparse.ArgumentTypeError) as exc:
            QMessageBox.critical(self, APP_TITLE, f"参数错误：{exc}")
            return None

        args = inputs + [
            "--codec", "av1" if self.codec_combo.currentText() == "AV1" else "hevc",
            "--cq", f"{cq:g}",
            "--preset", self.preset_combo.currentText(),
            "--multipass", self.multipass_combo.currentText(),
            "--lookahead", str(lookahead),
            "--container", self.container_combo.currentText(),
        ]
        for option, value in (
            ("--maxrate", self.maxrate_edit.text().strip()),
            ("--bufsize", self.bufsize_edit.text().strip()),
            ("--resolution", self.resolution_edit.text().strip()),
            ("--fps", self.fps_edit.text().strip()),
            ("--output-dir", self.output_edit.text().strip()),
        ):
            if value:
                args.extend([option, value])
        if self.recursive_check.isChecked():
            args.append("--recursive")
        if self.overwrite_check.isChecked():
            args.append("--overwrite")
        if not self.subtitle_check.isChecked():
            args.append("--no-subtitles")
        if not self.affinity_check.isChecked():
            args.append("--no-cpu-affinity")
        if not self.prefer_smaller_output:
            args.append("--no-best-output")
        if self.non_strict_validation:
            args.append("--non-strict-validation")
        if self.encoder_hyperthread_enabled:
            args.extend([
                "--encoder-hyperthread",
                "--hyperthread-mode", self.encoder_hyperthread_mode,
            ])
            if self.encoder_hyperthread_mode == "input":
                args.extend([
                    "--hyperthread-extra", str(self.encoder_hyperthread_extra)
                ])
        if self.debug_progress_enabled:
            args.append("--debug-progress")
        return args

    def start(self) -> None:
        if self.paused_batch_active:
            if self.resume_paused_batch_if_available():
                return
            self._set_status("暂停收尾尚未完成，请稍候再继续")
            return
        if APP_PAUSED_BATCH_PATH.is_file() and self.resume_paused_batch_if_available():
            return
        if self.scheduler is not None and self.scheduler.has_work():
            QMessageBox.information(
                self,
                APP_TITLE,
                "已有任务正在编码或排队，请等待完成，或先点击“停止全部”。",
            )
            return
        args = self._validate_and_build_args()
        if args is None:
            return
        self._save_preferences()
        self.last_batch_args = list(args)
        self.pending_restarts.clear()
        self.restart_batch_active = False
        self.restart_batch_keys.clear()
        self._launch_backend(args, restart=False)

    def _ensure_backend_running(self) -> bool:
        """Start the persistent scheduler backend when no worker is alive."""
        if self.worker is not None and self.worker.is_alive():
            return True
        controller = ProcessController()
        scheduler = LiveScheduler(controller)
        intake_queue: queue.Queue = queue.Queue()
        self.controller = controller
        self.scheduler = scheduler
        self.intake_queue = intake_queue
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.pause_button.setEnabled(True)

        def run_scheduler() -> None:
            set_output_callback(self.bridge.log_message.emit)
            set_event_callback(self.bridge.backend_event.emit)
            set_unreadable_input_callback(wait_for_gui_unreadable_input_decision)
            try:
                code = scheduler.scheduler_loop(intake_queue)
            except SystemExit as exc:
                code = int(exc.code or 0)
            except BaseException as exc:
                self.bridge.log_message.emit(
                    f"GUI 后台异常：{type(exc).__name__}: {exc}"
                )
                code = 2
            finally:
                set_unreadable_input_callback(None)
                set_output_callback(None)
                set_event_callback(None)
            self.bridge.finished.emit(code)

        self.worker = threading.Thread(
            target=run_scheduler, daemon=True, name="CodecFoundryScheduler"
        )
        self.worker.start()
        return True

    def _launch_backend(self, args: Sequence[str], *, restart: bool) -> None:
        created_session = not (
            self.worker is not None and self.worker.is_alive()
        )
        self._ensure_backend_running()
        if created_session:
            self._reset_session_counters()
            if restart:
                self._reset_overall_progress("正在重新排队所选任务……")
                self._set_status("正在重新排队所选任务……")
        if restart:
            self._log("重新开始所选任务")
        else:
            self.report_path = None
            self.batch_skipped_count = 0
            self.batch_cancelled_count = 0
            self.active_slot_files.clear()
            self.slot_states.clear()
            self.stop_button.setEnabled(True)
            self.start_button.setEnabled(False)
            self._ensure_slot_cards(4 if self.debug_progress_enabled else 0)
            self._reset_overall_progress("正在探测视频…")
            self._set_status("正在探测视频并安排编码任务……")
            self._log("=" * 72)
            self._log("开始新的批处理")
        if self.intake_queue is None:
            self._log("后台调度器未就绪，任务请求被丢弃")
            return
        self.intake_queue.put(SchedulerRequest(self._with_encoding_preferences(args), fresh=not restart))

    def _with_encoding_preferences(self, args: Sequence[str]) -> list[str]:
        """Use current settings for fresh, retried, and resumed GUI work."""
        result = []
        arguments = iter(args)
        for arg in arguments:
            option = arg.partition("=")[0]
            if option in ("--backend", "--disable-backend", "--parallel-threshold-minutes"):
                if arg == option:
                    next(arguments, None)
            elif arg not in ("--allow-cpu", "--no-parallel-single-video"):
                result.append(arg)
        for backend in BACKENDS:
            if backend not in self.enabled_hw_backends:
                result.extend(["--disable-backend", backend])
        if not self.parallel_single_video:
            result.append("--no-parallel-single-video")
        elif self.parallel_threshold_minutes != DEFAULT_PARALLEL_MINUTES:
            result.extend(["--parallel-threshold-minutes", str(self.parallel_threshold_minutes)])
        if self.allow_cpu_encoding:
            result.append("--allow-cpu")
        return result

    def _build_restart_args(
        self, records: list[tuple[str, dict[str, object]]]
    ) -> list[str] | None:
        if not self.last_batch_args or "--codec" not in self.last_batch_args:
            self._set_status("无法恢复原批次参数，请重新开始整个批次")
            return None
        option_index = self.last_batch_args.index("--codec")
        option_args = list(self.last_batch_args[option_index:])
        if "--overwrite" not in option_args:
            option_args.append("--overwrite")
        external_ids = [
            str(record.get("external_id") or "") for _, record in records
        ]
        if all(external_ids) and "--hlm" in self.last_batch_args:
            hlm_index = self.last_batch_args.index("--hlm")
            input_args = ["--hlm", self.last_batch_args[hlm_index + 1]]
            for external_id in external_ids:
                input_args.extend(["--hlm-job", external_id])
        else:
            input_args = list(dict.fromkeys(
                str(record.get("source") or "") for _, record in records
            ))
        return input_args + option_args

    def _launch_pending_restarts(self) -> None:
        if self.closing or not self.pending_restarts:
            return
        records = list(self.pending_restarts.items())
        self.pending_restarts.clear()
        args = self._build_restart_args(records)
        if args is None:
            return
        self.restart_batch_keys = {key for key, _ in records}
        self.restart_batch_active = True
        self._launch_backend(args, restart=True)

    def stop_all(self) -> None:
        if not self.controller or not self.worker or not self.worker.is_alive():
            return
        for task_key in tuple(self.pending_restarts):
            record = self.task_records.get(task_key, {})
            self._update_task_card(
                task_key,
                "cancelled",
                int(record.get("slot_id") or 0),
            )
        self.pending_restarts.clear()
        self.restart_batch_keys.clear()
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.paused_batch_active = False
        self.pause_in_progress = False
        try:
            remove_paused_batch_state()
        except OSError as exc:
            self._log(f"[警告] 无法删除已放弃的暂停文件：{exc}")
        self._set_status("正在停止全部 FFmpeg 进程，请稍候……")
        self._log("[取消] 用户请求停止全部任务")
        threading.Thread(target=self._cancel_session, daemon=True).start()

    def _build_pause_snapshot(self) -> dict[str, object]:
        ordered_keys = list(self.waiting_order)
        ordered_keys.extend(key for key in self.task_records if key not in ordered_keys)
        records: list[dict[str, object]] = []
        remaining: list[tuple[str, dict[str, object]]] = []
        resumable_statuses = {"waiting", "running", "verifying", "stopping", "paused"}
        for key in ordered_keys:
            record = self.task_records.get(key)
            if record is None:
                continue
            # Round-trip through JSON now so an unexpected Qt/Python object can
            # never make the final atomic snapshot fail halfway through.
            safe_record = json.loads(json.dumps(record, ensure_ascii=False, default=str))
            status = str(safe_record.get("status") or "waiting")
            if status in resumable_statuses or key in self.pending_restarts:
                safe_record["status"] = "waiting"
                safe_record["progress"] = 0.0
                remaining.append((key, safe_record))
            records.append(safe_record)
        resume_args = self._build_restart_args(remaining) if remaining else None
        if not resume_args:
            resume_args = list(self.last_batch_args)
        return {
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "original_argv": list(self.last_batch_args),
            "resume_argv": list(resume_args),
            "records": records,
            "waiting_order": ordered_keys,
            "input_items": [
                self.input_list.item(index).text()
                for index in range(self.input_list.count())
            ],
            "hlm_path": str(self.hlm_path) if self.hlm_path else None,
            "progress": {
                "total_equivalent_frames": self.total_equivalent_frames,
                "completed_equivalent_frames": self.session_completed_equivalent,
                "completed_count": self.session_completed_count,
                "total_count": self.session_total_count,
            },
        }

    def pause_all(self) -> None:
        if self.pause_in_progress:
            return
        if not self.worker or not self.worker.is_alive() or not self.last_batch_args:
            return
        try:
            snapshot = self._build_pause_snapshot()
            write_paused_batch_state(snapshot)
        except (OSError, TypeError, ValueError) as exc:
            QMessageBox.critical(
                self,
                APP_TITLE,
                f"无法保存暂停状态，因此没有停止任何任务：\n"
                f"{APP_PAUSED_BATCH_PATH}\n\n{exc}",
            )
            return
        self.pause_in_progress = True
        self.paused_batch_active = True
        self.pending_restarts.clear()
        self.restart_keys.clear()
        self.restart_batch_keys.clear()
        self.pause_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self.start_button.setEnabled(False)
        for key, record in list(self.task_records.items()):
            if str(record.get("status") or "") in {
                "waiting", "running", "verifying", "stopping"
            }:
                self._update_task_card(key, "paused", int(record.get("slot_id") or 0))
        self._set_status("正在暂停全部任务并保存恢复状态……")
        self._log(f"[暂停] 状态已原子保存：{APP_PAUSED_BATCH_PATH}")
        threading.Thread(target=self._pause_session, daemon=True).start()

    def _pause_session(self) -> None:
        try:
            if self.scheduler is not None:
                self.scheduler.request_pause()
            if self.controller is not None:
                try:
                    self.controller.cancel()
                except Exception as exc:
                    self._log(f"[暂停] 停止编码器异常（{type(exc).__name__}），已强制清扫")
        finally:
            if self.controller is not None:
                self.controller.force_stop_all()
            kill_all_app_processes()

    def resume_paused_batch_if_available(self) -> bool:
        if self.worker is not None and self.worker.is_alive() and (
            self.scheduler is None or self.scheduler.shutdown or self._has_active_tasks()
        ):
            return False
        state = load_paused_batch_state()
        if state is None:
            self.paused_batch_active = False
            return False
        resume_args = [str(item) for item in state.get("resume_argv", [])]
        records = [dict(item) for item in state.get("records", [])]
        self.last_batch_args = [
            str(item) for item in state.get("original_argv", resume_args)
        ]
        self.input_list.clear()
        for item in state.get("input_items", []):
            self.input_list.addItem(str(item))
        raw_hlm = str(state.get("hlm_path") or "")
        self.hlm_path = Path(raw_hlm) if raw_hlm else None
        self._clear_task_cards()
        saved_order = [str(item) for item in state.get("waiting_order", [])]
        by_key = {
            str(record.get("output") or record.get("source") or ""): record
            for record in records
        }
        self.waiting_order = []
        for key in [*saved_order, *(item for item in by_key if item not in saved_order)]:
            record = by_key.get(key)
            if not record:
                continue
            status = str(record.get("status") or "waiting")
            self._create_task_card(int(record.get("slot_id") or 0), record, status)
            self.waiting_order.append(key)
        self._rebuild_task_sidebar(animate=False)
        progress = state.get("progress")
        self.restored_progress = dict(progress) if isinstance(progress, dict) else {}
        self.resume_completed_offset = float(
            self.restored_progress.get("completed_equivalent_frames", 0.0)
        )
        self.restored_failed_details = [
            f"{record.get('filename') or record.get('source') or '未知文件'}："
            f"{record.get('error') or record.get('detail') or '此前编码失败'}"
            for record in records
            if str(record.get("status") or "") == "failed"
        ]
        remaining_keys = {
            key for key, record in by_key.items()
            if str(record.get("status") or "") == "waiting"
        }
        self.restart_batch_active = bool(records)
        self.restart_batch_keys = remaining_keys
        self.paused_batch_active = True
        self.pause_in_progress = False
        self.start_button.setText("开始压制")
        self._log(f"[恢复] 自动载入未完成暂停批次：{APP_PAUSED_BATCH_PATH}")
        self._set_status("已载入暂停批次，正在继续未完成任务……")
        self._launch_backend(resume_args, restart=bool(records))
        return True

    def _cancel_session(self) -> None:
        # Stop dispatching new work first, then cancel every FFmpeg process,
        # sweep the controller again, and finally taskkill every PID this app
        # ever spawned so nothing keeps encoding after "停止全部".  The final
        # sweeps live in a finally block: even if a cancellation step raises,
        # the hard kill must still run.
        try:
            if self.scheduler is not None:
                self.scheduler.request_shutdown()
            if self.controller is not None:
                try:
                    self.controller.cancel()
                except Exception as exc:
                    self._log(f"[停止] 取消流程异常（{type(exc).__name__}），已强制清扫")
        finally:
            if self.controller is not None:
                self.controller.force_stop_all()
            kill_all_app_processes()

    def _reset_session_counters(self) -> None:
        self.total_equivalent_frames = 0.0
        self.session_completed_equivalent = 0.0
        self.session_completed_count = 0
        self.session_total_count = 0

    def _log(self, message: str) -> None:
        text = str(message).rstrip()
        self.log_lines.extend(text.splitlines() or [""])
        self.app_logger.write(text)
        self.log_edit.appendPlainText(text)
        scrollbar = self.log_edit.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _set_status(self, text: str) -> None:
        self.status_label.setText(f"  {text}")

    def _reset_overall_progress(self, suffix: str = "等待任务") -> None:
        self.overall_progress.setValue(0)
        self.overall_detail.setText(f"总进度 0.0% · {suffix}")

    @staticmethod
    def _new_slot_state() -> dict[str, object]:
        return {
            "task_index": -1,
            "queue_total": 0,
            "queue_equivalent": 0.0,
            "completed_equivalent": 0.0,
            "completed_count": 0,
            "current_equivalent": 0.0,
            "progress": 0.0,
            "equivalent_fps": 0.0,
            "rate_samples": deque(),
            "active": False,
            "cancelled": False,
            "filename": "尚未分配视频",
        }

    def _toggle_debug_slots(self, checked: bool) -> None:
        if self.worker and self.worker.is_alive():
            if checked:
                self._ensure_slot_cards(max(4, len(self.slot_widgets)))
            return
        self.slot_states.clear()
        self._ensure_slot_cards(4 if checked else 0)
        self._reset_overall_progress()

    def _ensure_slot_cards(self, count: int) -> None:
        count = max(0, count)
        for slot_id in sorted(tuple(self.slot_widgets), reverse=True):
            if slot_id >= count:
                self.slot_widgets[slot_id]["frame"].deleteLater()
                del self.slot_widgets[slot_id]
                self.slot_states.pop(slot_id, None)
        for slot_id in range(count):
            if slot_id in self.slot_widgets:
                continue
            frame = QFrame()
            frame.setObjectName("panel")
            layout = QVBoxLayout(frame)
            layout.setContentsMargins(11, 8, 11, 8)
            layout.setSpacing(4)
            title = QLabel(f"E{slot_id} · 等待任务")
            title.setObjectName("cardTitle")
            filename = QLabel("尚未分配视频")
            filename.setObjectName("hint")
            filename.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            current = QProgressBar()
            current.setObjectName("orangeProgress")
            current.setRange(0, 1000)
            current.setTextVisible(False)
            current_text = QLabel("当前 0.0% · fps -- · ETA --")
            current_text.setObjectName("hint")
            queued = QProgressBar()
            queued.setObjectName("blueProgress")
            queued.setRange(0, 1000)
            queued.setTextVisible(False)
            queue_text = QLabel("队列 0/0 · 0.0% · ETA --")
            queue_text.setObjectName("hint")
            for widget in (title, filename, current, current_text, queued, queue_text):
                layout.addWidget(widget)
            self.slot_widgets[slot_id] = {
                "frame": frame,
                "title": title,
                "filename": filename,
                "current": current,
                "current_text": current_text,
                "queue": queued,
                "queue_text": queue_text,
            }
            self.slot_states.setdefault(slot_id, self._new_slot_state())
        self._layout_slot_cards()

    def _layout_slot_cards(self) -> None:
        if not hasattr(self, "slot_layout"):
            return
        while self.slot_layout.count():
            self.slot_layout.takeAt(0)
        available = self.slot_scroll.viewport().width() if hasattr(self, "slot_scroll") else 0
        columns = 2 if available >= 760 else 1
        for slot_id, widgets in sorted(self.slot_widgets.items()):
            self.slot_layout.addWidget(
                widgets["frame"], slot_id // columns, slot_id % columns
            )
        for column in range(columns):
            self.slot_layout.setColumnStretch(column, 1)
        self.slot_layout.setRowStretch(max(1, (len(self.slot_widgets) + columns - 1) // columns), 1)

    def _clear_task_cards(self) -> None:
        for widgets in self.task_widgets.values():
            widgets["frame"].deleteLater()
        self.task_widgets.clear()
        self.task_records.clear()
        self.waiting_order.clear()

    def _on_task_host_resized(self) -> None:
        """Splitter changed the sidebar width: restack cards to the new width."""
        if not hasattr(self, "task_layout"):
            return
        drag_key = self._active_drag_key
        self._rebuild_task_sidebar(
            exclude_key=drag_key, insert_key=drag_key, animate=False
        )

    def _rebuild_task_sidebar(
        self,
        exclude_key: str | None = None,
        insert_key: str | None = None,
        animate: bool | None = None,
    ) -> None:
        """Lay cards out: waiting tasks first in queue order, then the rest.

        During a drag, ``exclude_key`` removes the dragged card from the layout
        and ``insert_key`` draws a highlighted line where it will be inserted;
        the other cards glide to their new positions when ``animate`` is True
        (drag avoidance).  Status changes pass ``animate=False`` so a card that
        grows (e.g. the "完成" summary appears) reflows the next card
        immediately instead of overlapping it.
        """
        if not hasattr(self, "task_layout"):
            return
        if animate is None:
            animate = bool(getattr(self, "drag_animation_enabled", True))
        old_positions: dict[str, QPoint] = {}
        if animate:
            for key, widgets in self.task_widgets.items():
                if key == exclude_key:
                    continue
                old_positions[key] = QPoint(widgets["frame"].pos())
        waiting_keys = [
            key
            for key in self.waiting_order
            if key in self.task_widgets and key != exclude_key
        ]
        waiting_set = set(waiting_keys)
        other_keys = [
            key
            for key in self.task_records
            if key not in waiting_set and key != exclude_key
        ]
        while self.task_layout.count():
            self.task_layout.takeAt(0)
        for key in reversed(waiting_keys + other_keys):
            self.task_layout.insertWidget(0, self.task_widgets[key]["frame"])
        indicator = self._ensure_drop_indicator()
        indicator_index: int | None = None
        if insert_key is not None and insert_key in self.waiting_order:
            indicator_index = min(self.waiting_order.index(insert_key), len(waiting_keys))
            self.task_layout.insertWidget(indicator_index, indicator)
            indicator.show()
        else:
            # takeAt() above detaches but does not hide the widget; hide it
            # explicitly so the line only exists during a manual drag.
            indicator.hide()
        self.task_layout.addStretch(1)
        # Stack by REAL widget heights (heightForWidth-aware), never by raw
        # sizeHints: a card whose content grew (e.g. the "完成" summary) always
        # pushes the next card down by its true size, so cards can never embed.
        targets, total_height = self._stack_targets_by_real_height(
            waiting_keys, other_keys, indicator, indicator_index
        )
        if animate:
            self._animate_reflow(old_positions, targets)
        else:
            for key, target in targets.items():
                self.task_widgets[key]["frame"].move(target)
        self.task_host.setMinimumHeight(total_height)
        self.task_layout.invalidate()

    def _frame_real_height(self, frame: QFrame, width: int) -> int:
        """True content height of a card laid out at ``width``."""
        needed = frame.heightForWidth(max(1, width))
        if needed > 0:
            return needed
        return max(frame.height(), frame.sizeHint().height(), 1)

    def _stack_targets_by_real_height(
        self,
        waiting_keys: list[str],
        other_keys: list[str],
        indicator: QFrame,
        indicator_index: int | None,
    ) -> tuple[dict[str, QPoint], int]:
        """Compute target positions stacking cards by their real heights."""
        spacing = max(0, self.task_layout.spacing())
        margins = self.task_layout.contentsMargins()
        x = margins.left()
        y = margins.top()
        content_width = max(1, self.task_host.width() - margins.left() - margins.right())
        targets: dict[str, QPoint] = {}
        placed = 0
        for key in waiting_keys + other_keys:
            if indicator_index is not None and placed == indicator_index:
                indicator.move(x, y)
                y += indicator.height() + spacing
            frame = self.task_widgets[key]["frame"]
            real_height = self._frame_real_height(frame, content_width)
            frame.resize(content_width, max(1, real_height))
            targets[key] = QPoint(x, y)
            y += real_height + spacing
            placed += 1
        if indicator_index is not None and indicator_index >= placed:
            indicator.move(x, y)
            y += indicator.height() + spacing
        return targets, y + margins.bottom()

    def _ensure_drop_indicator(self) -> QFrame:
        if self._drop_indicator is None:
            indicator = QFrame()
            indicator.setObjectName("dropIndicator")
            indicator.setFixedHeight(3)
            indicator.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            indicator.hide()
            self._drop_indicator = indicator
        return self._drop_indicator

    def _animate_reflow(
        self, old_positions: dict[str, QPoint], targets: dict[str, QPoint]
    ) -> None:
        """Glide cards from their current to their new real-height positions.

        A rebuild always wins over an older glide still in flight: the
        previous animation for a card is stopped first, so a card can never
        keep sliding toward an outdated target (that stale glide embedded the
        next card after a drag).  The new glide starts from the frame's
        CURRENT position, not the one captured before the old animation ran.
        """
        for key, target in targets.items():
            widgets = self.task_widgets.get(key)
            if widgets is None:
                continue
            frame = widgets["frame"]
            previous = self._reflow_animations.pop(key, None)
            if previous is not None:
                previous.stop()
            if key not in old_positions:
                # Brand-new card: place it directly instead of gliding it
                # from wherever its default geometry happens to be.
                frame.move(target)
                continue
            start = frame.pos()
            if start == target:
                continue
            animation = QPropertyAnimation(frame, b"pos", self)
            animation.setDuration(140)
            animation.setStartValue(start)
            animation.setEndValue(target)
            animation.setEasingCurve(QEasingCurve.Type.OutCubic)
            animation.finished.connect(
                lambda k=key, a=animation: self._on_reflow_animation_finished(k, a)
            )
            animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
            self._reflow_animations[key] = animation

    def _on_reflow_animation_finished(self, key: str, animation) -> None:
        """Forget a finished glide only if it is still the registered one."""
        if self._reflow_animations.get(key) is animation:
            self._reflow_animations.pop(key, None)

    # -- manual long-press drag coordination --------------------------------

    def begin_card_drag(self, task_key: str) -> bool:
        """Remove the pressed card from the layout so others can reflow."""
        if self._active_drag_key is not None:
            return False
        record = self.task_records.get(task_key)
        if not record or str(record.get("status") or "") != "waiting":
            return False
        self._active_drag_key = task_key
        self._drag_index = (
            self.waiting_order.index(task_key)
            if task_key in self.waiting_order
            else 0
        )
        widgets = self.task_widgets.get(task_key)
        if widgets:
            self.task_layout.removeWidget(widgets["frame"])
        return True

    def on_card_drag_started(self, task_key: str) -> None:
        self._rebuild_task_sidebar(exclude_key=task_key, insert_key=task_key)

    def on_card_drag_moved(self, task_key: str, global_y: int) -> None:
        """Live-reorder around the dragged card (auto-avoid for the others)."""
        index = 0
        for key in self.waiting_order:
            if key == task_key:
                continue
            widgets = self.task_widgets.get(key)
            if widgets is None:
                continue
            frame = widgets["frame"]
            center_y = frame.mapToGlobal(frame.rect().center()).y()
            if global_y > center_y:
                index += 1
        if index != self._drag_index:
            self._drag_index = index
            if task_key in self.waiting_order:
                self.waiting_order.remove(task_key)
            self.waiting_order.insert(min(index, len(self.waiting_order)), task_key)
            self._rebuild_task_sidebar(exclude_key=task_key, insert_key=task_key)

    def on_card_drag_finished(self, task_key: str) -> None:
        """Insert the card at its release position and commit the new order."""
        self._active_drag_key = None
        self._drag_index = 0
        self._rebuild_task_sidebar()
        if self.scheduler is not None:
            self.scheduler.reorder_waiting(list(self.waiting_order))
        self._set_status("等待队列顺序已更新，将按新顺序调度")

    def _handle_card_reorder(self, dragged_key: str, target_key: object) -> None:
        keys = list(self.waiting_order)
        if dragged_key not in keys:
            return
        keys.remove(dragged_key)
        if target_key is not None and target_key in keys:
            keys.insert(keys.index(target_key), dragged_key)
        else:
            keys.append(dragged_key)
        self.waiting_order = keys
        if self.scheduler is not None:
            self.scheduler.reorder_waiting(keys)
        self._rebuild_task_sidebar()
        self._set_status("等待队列顺序已更新，将按新顺序调度")

    # -- one-click retry of failed/cancelled tasks --------------------------

    def _update_retry_all_button(self) -> None:
        if not hasattr(self, "retry_all_button"):
            return
        has_failed = any(
            str(record.get("status") or "") in {"failed", "cancelled"}
            for record in self.task_records.values()
        )
        can_retry = bool(self.last_batch_args and "--codec" in self.last_batch_args)
        self.retry_all_button.setVisible(has_failed and can_retry)

    def _retry_all_failed(self) -> None:
        if self.scheduler is not None and self.scheduler.has_work():
            QMessageBox.information(
                self, APP_TITLE, "请先等待当前任务完成，或点击“停止全部”。"
            )
            return
        retryable = [
            (key, dict(record))
            for key, record in self.task_records.items()
            if str(record.get("status") or "") in {"failed", "cancelled"}
        ]
        if not retryable:
            return
        for key, record in retryable:
            if key in self.restart_keys:
                continue
            self.restart_keys.add(key)
            self.pending_restarts[key] = record
            self._update_task_card(key, "waiting", int(record.get("slot_id") or 0))
            if key not in self.waiting_order:
                self.waiting_order.append(key)
        self._rebuild_task_sidebar(animate=False)
        self._log(f"[重新开始] 一键重试 {len(retryable)} 个任务")
        QTimer.singleShot(0, self._launch_pending_restarts)

    def _populate_task_sidebar(
        self,
        ordered_tasks: list[dict[str, object]],
        skipped_tasks: list[dict[str, object]],
    ) -> None:
        self._clear_task_cards()
        for task in ordered_tasks:
            slot_id = int(task.get("slot_id") or 0)
            task_key = str(task.get("output") or task.get("source") or "")
            self._create_task_card(slot_id, dict(task), "waiting")
            self.waiting_order.append(task_key)
        for task in skipped_tasks:
            self._create_task_card(-1, dict(task), "skipped")
        self._rebuild_task_sidebar(animate=False)

    def _create_task_card(self, slot_id: int, record: dict[str, object], status: str) -> None:
        source = str(record.get("source") or "")
        task_key = str(record.get("output") or source)
        record["slot_id"] = slot_id
        record["status"] = status
        frame = TaskCardFrame()
        frame.setObjectName("panel")
        frame.set_task_key(task_key)
        frame.set_host_window(self)
        if hasattr(self, "task_scroll"):
            frame.set_scroll_area(self.task_scroll)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(9, 7, 9, 7)
        layout.setSpacing(2)
        top = QWidget()
        top_layout = QHBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        filename = QLabel(str(record.get("filename") or Path(source).name))
        filename.setObjectName("cardTitle")
        filename.setWordWrap(True)
        status_label = QLabel()
        engine = QLabel(f"E{slot_id}" if slot_id >= 0 else "—")
        engine.setObjectName("hint")
        top_layout.addWidget(filename, 1)
        top_layout.addWidget(status_label)
        top_layout.addWidget(engine)
        path_label = QLabel(source)
        path_label.setObjectName("hint")
        path_label.setWordWrap(True)
        source_fps = record.get("source_fps")
        fps_text = f"{float(source_fps):g}" if source_fps else "未知"
        meta = QLabel(
            f"{str(record.get('source_container') or '未知').upper()} · "
            f"{record.get('source_width', '?')}x{record.get('source_height', '?')} · "
            f"{fps_text} fps · {str(record.get('input_codec') or '未知').upper()} · "
            f"{format_file_size(int(record.get('input_size') or 0))}"
        )
        meta.setObjectName("hint")
        meta.setWordWrap(True)
        after = QLabel("")
        after.setWordWrap(True)
        after.hide()
        action_row = QWidget()
        action_layout = QHBoxLayout(action_row)
        action_layout.setContentsMargins(0, 3, 0, 0)
        elapsed = QLabel()
        elapsed.setObjectName("hint")
        elapsed.setToolTip("从开始处理到最终文件写完，不含排队和校验")
        action_layout.addWidget(elapsed)
        action_layout.addStretch(1)
        action = QPushButton()
        action.clicked.connect(
            lambda _checked=False, key=task_key: self._handle_task_action(key)
        )
        action_layout.addWidget(action)
        layout.addWidget(top)
        layout.addWidget(path_label)
        layout.addWidget(meta)
        layout.addWidget(after)
        layout.addWidget(action_row)
        self.task_layout.insertWidget(max(0, self.task_layout.count() - 1), frame)
        self.task_widgets[task_key] = {
            "frame": frame,
            "filename": filename,
            "status": status_label,
            "engine": engine,
            "after": after,
            "elapsed": elapsed,
            "action": action,
        }
        self.task_records[task_key] = record
        self._update_task_card(task_key, status, slot_id)

    def _resolve_task_key(
        self,
        identifier: str,
        payload: dict[str, object] | None = None,
    ) -> str:
        output = str((payload or {}).get("output") or "")
        if output in self.task_records:
            return output
        if identifier in self.task_records:
            return identifier
        matches = [
            key
            for key, record in self.task_records.items()
            if str(record.get("source") or "") == identifier
        ]
        return matches[0] if len(matches) == 1 else identifier

    def _update_task_card(
        self,
        identifier: str,
        status: str,
        slot_id: int,
        payload: dict[str, object] | None = None,
    ) -> None:
        task_key = self._resolve_task_key(identifier, payload)
        widgets = self.task_widgets.get(task_key)
        record = self.task_records.get(task_key)
        if not widgets or record is None:
            return
        previous_status = str(record.get("status") or "")
        if status in {"waiting", "running"}:
            record.pop("elapsed_seconds", None)
        if payload is not None and "elapsed_seconds" in payload:
            record["elapsed_seconds"] = payload["elapsed_seconds"]
        elapsed = record.get("elapsed_seconds")
        widgets["elapsed"].setText(format_processing_time(float(elapsed)) if elapsed is not None else "")
        if status == "waiting":
            record["retained_output"] = False
        if payload is not None and "retained_output" in payload:
            record["retained_output"] = bool(payload["retained_output"])
            record["validation_error"] = str(payload.get("error") or "")
        retained = status == "failed" and bool(record.get("retained_output"))
        labels = {
            "waiting": ("等待中", COLOR_WAITING),
            "running": ("进行中", COLOR_RUNNING),
            "verifying": ("GPU 校验中", COLOR_ORANGE),
            "success": ("已完成", COLOR_DONE),
            "failed": ("失败", COLOR_FAILED),
            "cancelled": ("已停止", COLOR_FAILED),
            "stopping": ("停止中", COLOR_FAILED),
            "paused": ("待继续", COLOR_WAITING),
            "skipped": ("已验证 / 跳过", COLOR_WAITING),
        }
        text, color = labels.get(status, (status, COLOR_MUTED))
        if retained:
            text, color = "已保留 · 校验未通过", COLOR_ORANGE
        widgets["status"].setText(text)
        widgets["status"].setStyleSheet(f"color: {color}; font-weight: 600;")
        widgets["engine"].setText(f"E{slot_id}" if slot_id >= 0 else "—")
        record["status"] = status
        record["slot_id"] = slot_id
        action = widgets["action"]
        action_states = {
            "waiting": ("取消", "taskCancelButton", True),
            "running": ("停止", "taskStopButton", True),
            "verifying": ("停止", "taskStopButton", True),
            "stopping": ("停止中", "taskStopButton", False),
            "paused": ("待继续", "taskRestartButton", False),
            "cancelled": ("重新开始", "taskRestartButton", True),
            "failed": ("重新开始", "taskRestartButton", True),
            "success": ("打开", "taskOpenButton", True),
            "skipped": ("打开", "taskOpenButton", True),
        }
        action_text, object_name, enabled = action_states.get(
            status, ("重新开始", "taskRestartButton", True)
        )
        if retained:
            action_text, object_name, enabled = "打开", "taskOpenButton", True
        action.setText(action_text)
        action.setObjectName(object_name)
        action.setEnabled(enabled)
        action.style().unpolish(action)
        action.style().polish(action)
        if status != "success":
            widgets["after"].hide()
        if retained:
            widgets["after"].setText(str(record.get("validation_error") or "校验未通过，用户选择保留输出"))
            widgets["after"].setStyleSheet(f"color: {COLOR_ORANGE};")
            widgets["after"].show()
        if status == "success" and payload:
            input_size = int(payload.get("input_size") or record.get("input_size") or 0)
            output_size = int(payload.get("output_size") or 0)
            change = output_size - input_size
            ratio = (input_size - output_size) / input_size * 100 if input_size else 0.0
            if payload.get("kept_source"):
                after_text = f"编码结果更大，保留原文件 · {format_file_size(output_size)} · 完整校验通过"
            else:
                arrow = "↓" if change <= 0 else "↑"
                after_text = (
                    f"压制后 {format_file_size(output_size)} · {arrow} "
                    f"{format_file_size(abs(change))} · 压缩率 {ratio:.2f}% · 完整校验通过"
                )
            widgets["after"].setText(after_text)
            widgets["after"].setStyleSheet(f"color: {COLOR_DONE if change <= 0 else COLOR_FAILED};")
            widgets["after"].show()
        if isinstance(widgets["frame"], TaskCardFrame):
            widgets["frame"].set_draggable(status == "waiting")
        if previous_status != status:
            # A card's height changes with its status (e.g. the "完成" summary
            # appears): recompute the layout immediately so cards never overlap.
            # The card KEEPS its queue position (it is not removed from the
            # list): this is what makes the batch visibly execute top-to-bottom
            # instead of running cards sinking to the bottom of the sidebar.
            self._rebuild_task_sidebar(exclude_key=self._active_drag_key, animate=False)
        self._update_retry_all_button()

    def _handle_task_action(self, task_key: str) -> None:
        record = self.task_records.get(task_key)
        if record is None:
            return
        status = str(record.get("status") or "")
        slot_id = int(record.get("slot_id") or 0)
        if status == "failed" and record.get("retained_output"):
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(record.get("output") or task_key)))
            return
        if status == "waiting":
            if task_key in self.pending_restarts:
                self.pending_restarts.pop(task_key, None)
                self.restart_keys.discard(task_key)
                self._update_task_card(task_key, "cancelled", slot_id)
            elif self.controller is not None and self.worker and self.worker.is_alive():
                self._update_task_card(task_key, "cancelled", slot_id)
                threading.Thread(
                    target=self.controller.cancel_task,
                    args=(task_key,),
                    daemon=True,
                ).start()
            else:
                self._update_task_card(task_key, "cancelled", slot_id)
            self._log(f"[取消任务] {record.get('filename', task_key)}")
            return
        if status in {"running", "verifying"}:
            if self.controller is None:
                return
            self._update_task_card(task_key, "stopping", slot_id)
            self._set_status(f"正在停止任务：{record.get('filename', task_key)}")
            self._log(f"[停止任务] {record.get('filename', task_key)}")
            threading.Thread(
                target=self.controller.cancel_task,
                args=(task_key,),
                daemon=True,
            ).start()
            return
        if status in {"cancelled", "failed"}:
            if task_key in self.restart_keys:
                return
            self.restart_keys.add(task_key)
            self.pending_restarts[task_key] = dict(record)
            self._update_task_card(task_key, "waiting", slot_id)
            if task_key not in self.waiting_order:
                self.waiting_order.append(task_key)
                self._rebuild_task_sidebar(animate=False)
            self._set_status(f"已加入重新开始队列：{record.get('filename', task_key)}")
            self._log(f"[重新开始] {record.get('filename', task_key)}")
            QTimer.singleShot(0, self._launch_pending_restarts)
            return
        if status in {"success", "skipped"}:
            self._open_task_output(record)

    def _open_task_output(self, record: dict[str, object]) -> None:
        output = Path(str(record.get("output") or ""))
        if not output.is_file():
            QMessageBox.warning(self, APP_TITLE, f"输出文件不存在：\n{output}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(output))):
            QMessageBox.warning(self, APP_TITLE, f"无法打开输出文件：\n{output}")

    @staticmethod
    def _format_duration(seconds: object) -> str:
        try:
            value = max(0, round(float(seconds)))
        except (TypeError, ValueError):
            return "--"
        hours, remainder = divmod(value, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"

    def _handle_backend_event(self, event_type: str, raw_payload: object) -> None:
        payload = dict(raw_payload) if isinstance(raw_payload, dict) else {}
        if event_type == "validation_review":
            self._handle_validation_review(payload)
            return
        if event_type == "probe_progress":
            progress = max(0.0, min(1.0, float(payload.get("progress") or 0)))
            current = int(payload.get("current") or 0)
            total = int(payload.get("total") or 0)
            stage = str(payload.get("stage") or "正在探测")
            filename = str(payload.get("filename") or "未知文件")
            self.overall_progress.setValue(round(progress * 1000))
            self.overall_detail.setText(
                f"探测进度 {progress * 100:.1f}% · 文件 {current}/{total} · {stage}"
            )
            self._set_status(f"{stage} · {filename}")
            return
        if event_type == "status":
            self._set_status(str(payload.get("text") or ""))
            return
        if event_type == "report":
            self.report_path = str(payload.get("path") or "")
            self._set_status(f"压缩报告已保存：{self.report_path}")
            return
        if event_type == "report_save_failed":
            self._save_failed_report_as(payload)
            return
        if event_type == "unreadable_input":
            self._handle_unreadable_input(payload)
            return
        if event_type == "batch_done":
            self.batch_cancelled_count = int(payload.get("cancelled") or 0)
            restored_failed = len(self.restored_failed_details)
            total_failed = int(payload.get("failed") or 0) + restored_failed
            if total_failed > 0 and not self.failure_alert_shown:
                self.failure_alert_shown = True
                combined = dict(payload)
                combined["failed"] = total_failed
                combined["failed_details"] = [
                    *self.restored_failed_details,
                    *list(payload.get("failed_details") or []),
                ]
                self._show_batch_failure_alert(combined)
            return
        if event_type == "request_failed":
            self.stop_button.setEnabled(False)
            self.pause_button.setEnabled(False)
            self.start_button.setEnabled(not self.closing)
            self._set_status(f"启动失败：{payload.get('text', '')}")
            return
        if event_type == "no_hardware_encoder":
            if not self.closing:
                self._show_no_hardware_warning(str(payload.get("text") or ""))
            return
        if event_type == "request_paused":
            self._set_status(str(payload.get("text") or "已暂停任务规划"))
            QTimer.singleShot(0, self.pause_all)
            return
        if event_type == "session_paused":
            self.pause_button.setEnabled(False)
            self.stop_button.setEnabled(False)
            self.start_button.setText("继续任务")
            self.start_button.setEnabled(not self.closing)
            self._set_status("全部任务已暂停；当前编码任务已归回待完成")
            return
        if event_type == "session_idle":
            self._handle_session_idle(payload)
            return
        if event_type == "ffmpeg_setup":
            stage = str(payload.get("stage") or "")
            name = str(payload.get("name") or "")
            detail = str(payload.get("detail") or "")
            progress = payload.get("progress")
            if stage == "download" and progress is not None:
                self._set_status(f"正在下载 {name} … {float(progress) * 100:.0f}%")
            else:
                self._set_status(detail or "正在准备 FFmpeg……")
            return
        if event_type == "ffmpeg_failed":
            github_page = str(payload.get("github_page") or FFMPEG_GITHUB_PAGE)
            gitee_page = str(payload.get("gitee_page") or FFMPEG_GITEE_PAGE)
            detail = str(payload.get("detail") or "缺少可用 FFmpeg")
            install_dir = str(payload.get("install_dir") or "")
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle(APP_TITLE)
            box.setText(detail)
            box.setInformativeText(
                "FFmpeg >= 5.1 才能使用 -fps_mode。\n"
                f"安装目录：{install_dir}\n"
                "可手动下载 ffmpeg.exe / ffprobe.exe 放入该目录。"
            )
            github_button = box.addButton("GitHub 源", QMessageBox.ButtonRole.AcceptRole)
            gitee_button = box.addButton("中国境内源（Gitee）", QMessageBox.ButtonRole.ActionRole)
            box.addButton("关闭", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is github_button:
                QDesktopServices.openUrl(QUrl(github_page))
            elif box.clickedButton() is gitee_button:
                QDesktopServices.openUrl(QUrl(gitee_page))
            return
        if event_type == "slot_queues":
            for summary in payload.get("slots", []):
                slot_id = int(summary["slot_id"])
                state = self.slot_states.setdefault(slot_id, self._new_slot_state())
                state.update(summary)
                if slot_id in self.slot_widgets:
                    self._update_slot_queue(slot_id)
            return
        if event_type == "slots_changed":
            slots = list(payload.get("slots", []))
            for slot_plan in slots:
                slot_id = int(slot_plan.get("slot_id") or 0)
                self._ensure_slot_cards(max(len(self.slot_widgets), slot_id + 1))
                widgets = self.slot_widgets.get(slot_id)
                if widgets:
                    widgets["title"].setText(
                        f"E{slot_id} · GPU {slot_plan.get('gpu_index', '?')} / "
                        f"{slot_plan.get('backend', 'NVENC')} {int(slot_plan.get('engine') or 0) + 1}"
                    )
            return
        if event_type == "plan":
            self.failure_alert_shown = False
            slots = list(payload.get("slots", []))
            self._reset_session_counters()
            self.batch_skipped_count = int(payload.get("skipped_count") or 0)
            remaining_work = float(payload.get("total_equivalent_frames") or 0)
            remaining_count = int(payload.get("task_count") or 0)
            if self.restored_progress is not None:
                saved = self.restored_progress
                self.session_completed_equivalent = float(
                    saved.get("completed_equivalent_frames", 0.0)
                )
                self.session_completed_count = int(saved.get("completed_count", 0))
                self.total_equivalent_frames = max(
                    float(saved.get("total_equivalent_frames", 0.0)),
                    self.session_completed_equivalent + remaining_work,
                )
                self.session_total_count = max(
                    int(saved.get("total_count", 0)),
                    self.session_completed_count + remaining_count,
                )
                self.restored_progress = None
            else:
                self.resume_completed_offset = 0.0
                self.total_equivalent_frames = remaining_work
                self.session_total_count = remaining_count
            display_slots = int(payload.get("display_slots") or 0)
            self.slot_states.clear()
            self._ensure_slot_cards(display_slots)
            ordered_tasks = [dict(raw_task) for raw_task in list(payload.get("ordered_tasks", []))]
            skipped_tasks = [dict(raw_task) for raw_task in list(payload.get("skipped_tasks", []))]
            if self.restart_batch_active:
                # Restarting selected tasks: keep existing cards instead of wiping the sidebar.
                for raw_task in ordered_tasks:
                    task = dict(raw_task)
                    slot_id = int(task.get("slot_id") or 0)
                    task_key = str(task.get("output") or task.get("source") or "")
                    if task_key in self.task_records:
                        self.task_records[task_key].update(task)
                        self.task_records[task_key]["slot_id"] = slot_id
                        self._update_task_card(task_key, "waiting", slot_id)
                    else:
                        self._create_task_card(slot_id, task, "waiting")
                    if task_key not in self.waiting_order:
                        self.waiting_order.append(task_key)
                for raw_task in skipped_tasks:
                    task = dict(raw_task)
                    task_key = str(task.get("output") or task.get("source") or "")
                    if task_key in self.task_records:
                        self.task_records[task_key].update(task)
                        self._update_task_card(task_key, "skipped", -1)
                    else:
                        self._create_task_card(-1, task, "skipped")
                self.restart_batch_active = False
                self.restart_batch_keys.clear()
                self._rebuild_task_sidebar(animate=False)
            else:
                self._populate_task_sidebar(ordered_tasks, skipped_tasks)
            for slot_id, widgets in self.slot_widgets.items():
                self.slot_states[slot_id] = self._new_slot_state()
                widgets["title"].setText(f"E{slot_id} · 等待任务")
                widgets["filename"].setText("尚未分配视频")
                widgets["current"].setValue(0)
                widgets["queue"].setValue(0)
            for slot_plan in slots:
                slot_id = int(slot_plan.get("slot_id") or 0)
                state = self.slot_states.setdefault(slot_id, self._new_slot_state())
                state["queue_total"] = len(slot_plan.get("tasks", []))
                state["queue_equivalent"] = float(slot_plan.get("queue_equivalent_frames") or 0)
                widgets = self.slot_widgets.get(slot_id)
                if widgets:
                    widgets["title"].setText(
                        f"E{slot_id} · GPU {slot_plan.get('gpu_index', '?')} / "
                        f"{slot_plan.get('backend', 'NVENC')} {int(slot_plan.get('engine') or 0) + 1}"
                    )
                    widgets["queue_text"].setText(
                        f"队列 0/{state['queue_total']} · 0.0% · ETA --"
                    )
            self._reset_overall_progress(
                f"已安排 {int(payload.get('task_count') or 0)} 个视频 · "
                f"跳过 {self.batch_skipped_count} 个"
            )
            if self.total_equivalent_frames and self.session_completed_equivalent:
                restored_ratio = min(
                    1.0,
                    self.session_completed_equivalent / self.total_equivalent_frames,
                )
                self.overall_progress.setValue(round(restored_ratio * 1000))
                self.overall_detail.setText(
                    f"总进度 {restored_ratio * 100:.1f}% · 已恢复暂停批次"
                )
            return
        if event_type == "tasks_added":
            self.failure_alert_shown = False
            added_keys: set[str] = set()
            for raw_task in list(payload.get("ordered_tasks", [])):
                task = dict(raw_task)
                slot_id = int(task.get("slot_id") or 0)
                task_key = str(task.get("output") or task.get("source") or "")
                added_keys.add(task_key)
                if task_key in self.task_records:
                    self.task_records[task_key].update(task)
                    self.task_records[task_key]["slot_id"] = slot_id
                    self._update_task_card(task_key, "waiting", slot_id)
                else:
                    self._create_task_card(slot_id, task, "waiting")
                if task_key not in self.waiting_order:
                    self.waiting_order.append(task_key)
            for raw_task in list(payload.get("skipped_tasks", [])):
                task = dict(raw_task)
                task_key = str(task.get("output") or task.get("source") or "")
                if task_key in self.task_records:
                    self.task_records[task_key].update(task)
                    self._update_task_card(task_key, "skipped", -1)
                else:
                    self._create_task_card(-1, task, "skipped")
            for task_key in added_keys:
                self.restart_keys.discard(task_key)
                self.pending_restarts.pop(task_key, None)
            if self.restart_batch_keys and (added_keys & self.restart_batch_keys):
                self.restart_batch_active = False
                self.restart_batch_keys.clear()
            self.total_equivalent_frames += float(payload.get("total_equivalent_frames") or 0)
            self.session_total_count += len(added_keys) + int(payload.get("skipped_count") or 0)
            self._rebuild_task_sidebar(animate=False)
            self._set_status(f"已把 {len(added_keys)} 个任务加入编码队列")
            return
        if "slot_id" not in payload:
            return
        slot_id = int(payload["slot_id"])
        if slot_id not in self.slot_widgets:
            self._ensure_slot_cards(max(len(self.slot_widgets), slot_id + 1))
        state = self.slot_states.setdefault(slot_id, self._new_slot_state())
        widgets = self.slot_widgets[slot_id]

        if event_type == "segment_start":
            state["segment_owner"] = int(payload["owner"])
            state["rate_samples"] = deque()
        if event_type in {"segment_reset", "task_done"}:
            for peer_id, peer in self.slot_states.items():
                if peer.get("segment_owner") != slot_id:
                    continue
                peer.pop("segment_owner")
                if peer_id == slot_id:
                    continue
                self.active_slot_files.pop(peer_id, None)
                peer["active"] = False
                peer["current_equivalent"] = 0.0
                peer_widgets = self.slot_widgets[peer_id]
                completed = event_type == "task_done" and payload.get("status") == "success"
                peer_widgets["current"].setValue(1000 if completed else 0)
                peer_widgets["current_text"].setText("分段完成" if completed else "已停止分段")
                if event_type == "segment_reset":
                    peer_widgets["filename"].setText("等待任务")
            if event_type == "segment_reset":
                state["rate_samples"] = deque()

        if event_type in {"task_start", "segment_start", "segment_reset"}:
            state.update(
                {
                    "current_equivalent": float(payload.get("equivalent_frames") or 0),
                    "progress": 0.0,
                    "active": True,
                    "cancelled": False,
                    "filename": str(payload.get("filename") or "未知文件"),
                }
            )
            if event_type == "task_start":
                self.session_completed_equivalent = float(
                    (
                        float(payload.get("completed_equivalent_frames") or 0.0)
                        + self.resume_completed_offset
                    )
                    or self.session_completed_equivalent
                )
                task_key = str(payload.get("output") or payload.get("source") or "")
                self._update_task_card(task_key, "running", slot_id, payload)
            self._record_queue_sample(state)
            self.active_slot_files[slot_id] = str(state["filename"])
            widgets["filename"].setText(str(state["filename"]))
            widgets["current"].setValue(0)
            widgets["current_text"].setText("当前 0.0% · fps -- · ETA --")
            self._update_slot_queue(slot_id)
            self._update_active_status()
            self._update_overall_progress()
            return
        if event_type == "task_progress":
            progress = max(0.0, min(1.0, float(payload.get("progress") or 0)))
            state["progress"] = progress
            self._record_queue_sample(state, max(0.0, float(payload.get("equivalent_fps") or 0)))
            encoding_fps = float(payload.get("encoding_fps") or 0)
            widgets["current"].setValue(round(progress * 1000))
            widgets["current_text"].setText(
                f"当前 {progress * 100:.1f}% · fps {encoding_fps:.1f} · "
                f"ETA {self._format_duration(payload.get('eta_seconds'))}"
            )
            self._update_slot_queue(slot_id)
            self._update_overall_progress()
            return
        if event_type == "task_retry":
            backend = str(payload.get("backend") or "")
            device = str(payload.get("device") or "")
            widgets["current_text"].setText(f"正在重试 · {device} / {backend}")
            return
        if event_type == "task_verification_start":
            for peer_id, peer in self.slot_states.items():
                if peer.get("segment_owner") == slot_id:
                    peer["progress"] = 1.0
                    self.slot_widgets[peer_id]["current_text"].setText("分段完成 · 等待整片校验")
                    self.slot_widgets[peer_id]["current"].setValue(1000)
                    self._update_slot_queue(peer_id)
            widgets["current"].setValue(1000)
            widgets["current_text"].setText("编码完成 · 全量解码校验中…")
            task_key = str(payload.get("output") or payload.get("source") or "")
            self._update_task_card(task_key, "verifying", slot_id, payload)
            self._set_status(f"GPU 校验最终输出 · {payload.get('filename', '')}")
            return
        if event_type == "task_done":
            status = str(payload.get("status") or "failed")
            if self.pause_in_progress and status == "cancelled":
                status = "paused"
            task_key = str(payload.get("output") or payload.get("source") or "")
            self._update_task_card(task_key, status, slot_id, payload)
            state["active"] = False
            state["cancelled"] = status == "cancelled"
            self.active_slot_files.pop(slot_id, None)
            if status in {"success", "failed"}:
                state["progress"] = 1.0
                state["completed_count"] = int(state.get("completed_count") or 0) + 1
                state["completed_equivalent"] = (
                    float(state.get("completed_equivalent") or 0)
                    + float(state.get("current_equivalent") or 0)
                )
                self.session_completed_equivalent = float(
                    (
                        float(payload.get("completed_equivalent_frames") or 0.0)
                        + self.resume_completed_offset
                    )
                    or self.session_completed_equivalent
                )
                self.session_completed_count += 1
                widgets["current"].setValue(1000)
            label = {
                "success": "已完成并通过校验",
                "failed": "失败",
                "cancelled": "已停止",
                "paused": "待继续",
            }.get(status, status)
            if payload.get("retained_output"):
                label = "已保留输出 · 校验未通过"
            widgets["current_text"].setText(f"当前任务：{label}")
            widgets["filename"].setText(f"{state['filename']} · {label}")
            state["current_equivalent"] = 0.0
            state["progress"] = 0.0
            self._update_slot_queue(slot_id)
            self._update_active_status()
            self._update_overall_progress()

    def _show_no_hardware_warning(self, message: str) -> None:
        box = QMessageBox(QMessageBox.Icon.Warning, "没有可用的硬件编码器", message, parent=self)
        settings = box.addButton("打开设置", QMessageBox.ButtonRole.ActionRole)
        dismiss = box.addButton("关闭", QMessageBox.ButtonRole.RejectRole)
        for button, background in ((settings, COLOR_BLUE), (dismiss, COLOR_ENTRY)):
            button.setStyleSheet(
                f"QPushButton {{ color: white; background: {background}; padding: 5px 16px; }}"
            )
        box.setDefaultButton(dismiss)
        box.exec()
        if box.clickedButton() is settings:
            self.show_settings()

    def _handle_validation_review(self, payload: dict[str, object]) -> None:
        """Serialize decisions from concurrent engines on the Qt thread."""
        self._validation_reviews.append(payload)
        if self._validation_review_active:
            return
        self._validation_review_active = True
        try:
            while self._validation_reviews:
                review = self._validation_reviews.popleft()
                response = review.get("response_queue")
                controller = review.get("controller")
                output = str(review.get("output") or "")

                def cancelled():
                    return self.closing or (
                        controller is not None
                        and (controller.cancelled or controller.task_cancelled(output))
                    )

                decision = "keep"
                try:
                    if cancelled():
                        decision = "delete"
                        continue
                    box = QMessageBox(self)
                    box.setIcon(QMessageBox.Icon.Warning)
                    box.setWindowTitle("非严格模式 · 输出校验未通过")
                    box.setTextFormat(Qt.TextFormat.PlainText)
                    box.setText(f"是否保留本次输出文件？\n{output}")
                    box.setInformativeText(
                        str(review.get("difference") or "校验未通过")
                        + "\n\n保留后仍标记校验未通过，并在报告中记录；源文件不受影响。"
                        + "\n关闭此提示默认保留输出。"
                    )
                    box.setDetailedText(f"源文件：{review.get('source', '')}\n输出文件：{output}")
                    keep = box.addButton("保留输出文件", QMessageBox.ButtonRole.AcceptRole)
                    delete = box.addButton("删除输出文件", QMessageBox.ButtonRole.DestructiveRole)
                    box.setDefaultButton(keep)
                    box.setEscapeButton(keep)
                    box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
                    # Stop/pause/exit must release both the modal dialog and worker.
                    timer = QTimer(box)
                    timer.setInterval(100)
                    timer.timeout.connect(lambda: box.reject() if cancelled() else None)
                    timer.start()
                    try:
                        box.exec()
                    finally:
                        timer.stop()
                    if cancelled() or box.clickedButton() is delete:
                        decision = "delete"
                finally:
                    try:
                        response.put_nowait(decision)
                    except (AttributeError, queue.Full):
                        pass
        finally:
            self._validation_review_active = False

    def _handle_unreadable_input(self, payload: dict[str, object]) -> None:
        """Resolve an unreadable source without letting planning continue unseen."""
        path = Path(str(payload.get("path") or ""))
        error = str(payload.get("error") or "ffprobe 无法读取该视频")
        response = payload.get("response_queue")
        decision = "pause"
        self.show()
        self.raise_()
        self.activateWindow()
        while not self.closing:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle(f"{APP_TITLE} · 视频无法读取")
            box.setText(f"无法读取视频：\n{path}")
            box.setInformativeText(
                "文件可能尚未写完、已损坏，或缺少 MP4 的 moov 信息。\n"
                "请选择暂停本次任务、跳过此文件继续，或打开视频所在位置。"
            )
            box.setDetailedText(error)
            pause_button = box.addButton("暂停", QMessageBox.ButtonRole.RejectRole)
            skip_button = box.addButton("跳过", QMessageBox.ButtonRole.AcceptRole)
            open_button = box.addButton(
                "打开视频所在位置", QMessageBox.ButtonRole.ActionRole
            )
            box.setDefaultButton(pause_button)
            box.setEscapeButton(pause_button)
            box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            box.exec()
            clicked = box.clickedButton()
            if clicked is open_button:
                opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent)))
                if not opened:
                    QMessageBox.warning(
                        self, APP_TITLE, f"无法打开视频所在位置：\n{path.parent}"
                    )
                continue
            decision = "skip" if clicked is skip_button else "pause"
            break
        try:
            response.put_nowait(decision)
        except (AttributeError, queue.Full):
            pass

    def _save_failed_report_as(self, payload: dict[str, object]) -> None:
        """Immediately offer a user-selected destination for an unsaved report."""
        label = str(payload.get("label") or "压缩报告")
        original_path = str(payload.get("path") or "")
        error = str(payload.get("error") or "未知错误")
        content = str(payload.get("content") or "")
        suggested_name = str(payload.get("suggested_name") or "nvtranscode_report.txt")
        QMessageBox.warning(
            self,
            APP_TITLE,
            f"{label}保存失败：\n{original_path}\n\n{error}\n\n请选择其他保存位置。",
        )
        initial = str(Path.home() / "Documents" / suggested_name)
        while True:
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                f"另存{label}",
                initial,
                "文本报告 (*.txt);;所有文件 (*)",
            )
            if not chosen:
                return
            destination = Path(chosen)
            try:
                write_text_atomically(destination, content)
            except (OSError, TypeError) as exc:
                QMessageBox.critical(
                    self,
                    APP_TITLE,
                    f"仍无法保存报告：\n{destination}\n\n{exc}\n\n请重新选择位置。",
                )
                initial = str(destination)
                continue
            self.report_path = str(destination)
            self._log(f"压缩报告已另存：{destination}")
            self._set_status(f"压缩报告已另存：{destination}")
            return

    def _show_batch_failure_alert(self, payload: dict[str, object]) -> None:
        failed = int(payload.get("failed") or 0)
        details = [str(item) for item in list(payload.get("failed_details") or [])]
        detail_text = "\n\n".join(details[:5])
        if len(details) > 5:
            detail_text += f"\n\n……另有 {len(details) - 5} 项，请查看压缩报告。"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle(f"{APP_TITLE} · 编码失败")
        box.setText(f"批处理已完成，但有 {failed} 个文件失败。")
        box.setInformativeText(
            (detail_text + "\n\n" if detail_text else "")
            + "源文件不会被删除或覆盖。请查看任务列表和压缩报告后重试。"
        )
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.show()
        self.raise_()
        self.activateWindow()
        box.exec()

    def _handle_session_idle(self, payload: dict[str, object]) -> None:
        if self.scheduler is not None and self.scheduler.has_work():
            return
        self.batch_cancelled_count = int(payload.get("cancelled") or 0)
        failed_count = int(payload.get("failed") or 0) + len(self.restored_failed_details)
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.start_button.setEnabled(not self.closing)
        self.start_button.setText("开始压制")
        self.pause_in_progress = False
        self.paused_batch_active = False
        self.resume_completed_offset = 0.0
        self.restored_failed_details = []
        try:
            remove_paused_batch_state()
        except OSError as exc:
            self._log(f"[警告] 批次完成，但无法删除暂停文件：{exc}")
        if failed_count:
            self._set_status(f"批处理结束 · 失败 {failed_count} 个任务，请查看报告")
        elif self.batch_cancelled_count:
            self._set_status(f"批处理结束 · 已停止 {self.batch_cancelled_count} 个任务")
        else:
            if self.total_equivalent_frames > 0:
                self.overall_progress.setValue(1000)
                self.overall_detail.setText("总进度 100.0% · 全部输出均已通过完整校验")
            else:
                self._reset_overall_progress("无需编码 · 已有输出均验证有效")
            suffix = f" · 报告：{self.report_path}" if self.report_path else ""
            self._set_status(f"全部任务已完成并验证{suffix}")

    def _queue_processed(self, state: dict[str, object]) -> float:
        """Processed equivalent frames belonging to this engine only."""
        current = float(state.get("current_equivalent") or 0)
        progress = float(state.get("progress") or 0)
        return float(state.get("completed_equivalent") or 0) + current * progress

    def _combined_rate(self) -> float:
        rate = 0.0
        for state in self.slot_states.values():
            if state.get("active") and not state.get("cancelled"):
                rate += float(state.get("equivalent_fps") or 0)
        return rate

    def _record_queue_sample(self, state: dict[str, object], fallback_rate: float = 0.0) -> None:
        samples = state.get("rate_samples")
        if not isinstance(samples, deque):
            samples = deque()
            state["rate_samples"] = samples
        state["equivalent_fps"] = update_recent_work_rate(
            samples,
            time.monotonic(),
            self._queue_processed(state),
            fallback_rate,
            window_seconds=10.0,
        )

    def _update_slot_queue(self, slot_id: int) -> None:
        state = self.slot_states[slot_id]
        widgets = self.slot_widgets[slot_id]
        total = float(state.get("queue_equivalent") or 0)
        processed = self._queue_processed(state)
        percentage = min(1.0, processed / total) if total else 0.0
        rate = float(state.get("equivalent_fps") or 0)
        remaining = max(0.0, total - processed)
        eta = (
            self._format_duration(remaining / rate)
            if remaining > 0 and rate > 0
            else ("00:00:00" if remaining <= 0 else "--")
        )
        widgets["queue"].setValue(round(percentage * 1000))
        widgets["queue_text"].setText(
            f"队列 {int(state.get('completed_count') or 0)}/{int(state.get('queue_total') or 0)} · "
            f"{percentage * 100:.1f}% · ETA {eta}"
        )

    def _update_overall_progress(self) -> None:
        total = self.total_equivalent_frames
        running_work = 0.0
        for state in self.slot_states.values():
            if state.get("active"):
                running_work += float(state.get("current_equivalent") or 0) * float(
                    state.get("progress") or 0
                )
        processed = (
            min(total, self.session_completed_equivalent + running_work)
            if total
            else 0.0
        )
        percentage = processed / total if total else 0.0
        combined_rate = self._combined_rate()
        remaining = max(0.0, total - processed)
        eta_value = (
            remaining / combined_rate
            if remaining > 0 and combined_rate > 0
            else (0.0 if remaining <= 0 else None)
        )
        eta = self._format_duration(eta_value) if eta_value is not None else "--"
        self.overall_progress.setValue(round(min(1.0, percentage) * 1000))
        self.overall_detail.setText(
            f"总进度 {percentage * 100:.1f}% · 10秒等效 {combined_rate:.1f} fps · ETA {eta}"
        )

    def _update_active_status(self) -> None:
        if self.active_slot_files:
            active = " | ".join(
                f"E{key} {name}" for key, name in sorted(self.active_slot_files.items())
            )
            self._set_status(f"正在编码 · {active}")
        else:
            self._set_status("当前编码已结束，正在汇总结果……")

    def _finish(self, code: int) -> None:
        finished_restart_batch = self.restart_batch_active
        self.restart_batch_active = False
        self.restart_batch_keys.clear()
        has_pending_restarts = bool(self.pending_restarts) and not self.closing
        self.start_button.setEnabled(not self.closing and not has_pending_restarts)
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        if code == 0 and self.batch_cancelled_count:
            self._set_status(f"批处理结束 · 已停止 {self.batch_cancelled_count} 个任务")
        elif code == 0:
            if self.total_equivalent_frames > 0:
                self.overall_progress.setValue(1000)
                self.overall_detail.setText("总进度 100.0% · 全部输出均已通过完整校验")
            else:
                self._reset_overall_progress("无需编码 · 已有输出均验证有效")
            suffix = f" · 报告：{self.report_path}" if self.report_path else ""
            self._set_status(f"全部任务已完成并验证{suffix}")
        elif code == 130:
            self._set_status("全部任务已取消")
        elif code == 131:
            self.pause_in_progress = False
            self.paused_batch_active = True
            self.start_button.setText("继续任务")
            self.start_button.setEnabled(not self.closing)
            self._set_status("全部任务已暂停，恢复状态已保存")
        else:
            self._set_status(f"批处理结束，退出码 {code}；请查看运行信息")
        if self.closing:
            self._finish_close_when_ready()
        elif has_pending_restarts:
            QTimer.singleShot(0, self._launch_pending_restarts)
        elif finished_restart_batch:
            self.start_button.setEnabled(True)

    def show_help(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("CodecFoundry 详细帮助")
        dialog.resize(860, 680)
        layout = QVBoxLayout(dialog)
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(build_parser().format_help())
        text.setFont(QFont("Microsoft YaHei UI", 10))
        close_button = QPushButton("关闭")
        close_button.setObjectName("primaryButton")
        close_button.clicked.connect(dialog.accept)
        layout.addWidget(text, 1)
        layout.addWidget(close_button, 0, Qt.AlignmentFlag.AlignRight)
        dialog.exec()

    def show_about(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(f"关于 {APP_NAME}")
        if not self.windowIcon().isNull():
            dialog.setWindowIcon(self.windowIcon())
        dialog.setWindowFlag(Qt.WindowType.Tool, True)
        dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        dialog.setModal(True)
        dialog.setFixedSize(510, 520)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(28, 18, 28, 18)
        layout.setSpacing(8)

        title = QLabel(APP_NAME)
        title.setObjectName("brand")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle = QLabel("VIDEO TRANSCODING WORKBENCH")
        subtitle.setObjectName("hint")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        divider = QFrame()
        divider.setObjectName("headerDivider")
        divider.setFixedHeight(2)
        layout.addWidget(title)
        layout.addWidget(subtitle)
        layout.addWidget(divider)

        identity = QHBoxLayout()
        author_caption = QLabel("作者：")
        author_link = QLabel(
            f'<a href="{AUTHOR_URL}" style="color:#9aa7ff; '
            f'text-decoration:underline;">{AUTHOR_NAME}</a>'
        )
        author_link.setOpenExternalLinks(False)
        author_link.setCursor(Qt.CursorShape.PointingHandCursor)
        author_link.linkActivated.connect(
            lambda url: QDesktopServices.openUrl(QUrl(url))
        )
        version = QLabel(f"版本：{APP_VERSION}")
        author_caption.setStyleSheet("color: #bfbfbf;")
        version.setStyleSheet("color: #bfbfbf;")
        identity.addWidget(author_caption)
        identity.addWidget(author_link)
        identity.addStretch(1)
        identity.addWidget(version)
        layout.addLayout(identity)

        changes_title = QLabel("更新内容")
        changes_title.setObjectName("sectionTitle")
        changes = QLabel(
            f"v{APP_VERSION}（当前版本）<br>"
            "1. <b>新增单视频多引擎分段并行编码，理论提速倍速=引擎数</b><br>"
            "2. 新增 AMD AMF 和 Intel Quick Sync 的 HEVC / AV1 编码与完整校验<br><br>"
            "v1.6.1<br>"
            "  新增非商业软件许可，分发时须免费提供对应源码<br><br>"
            "v1.4.1<br>"
            "  HEVC / AV1 独立 CQ、择优机制与配置版本检查<br><br>"
            "v1.3.6<br>"
            "  1. GPU 能力字典迁移到 APPDATA，并支持在线原子更新<br>"
            "  2. 新增 GPU 型号近似匹配、未知型号试运行与 CPU 解码降级<br><br>"
            "v1.3.5<br>"
            "  1. 队列严格按任务卡从上到下执行，任务状态原位更新<br>"
            "  2. 修复停止残留进程、卡片拖拽嵌入和宽度自适应问题<br><br>"
            "v1.3.2-beta 及更早<br>"
            "  单实例 IPC、任务拖拽排序、FFmpeg 自动配置与更新检查"
        )
        changes.setWordWrap(True)
        changes.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        changes.setStyleSheet("color: #bfbfbf; line-height: 1.5;")
        layout.addWidget(changes_title)
        changes_scroll = QScrollArea()
        changes_scroll.setWidgetResizable(True)
        changes_scroll.setWidget(changes)
        layout.addWidget(changes_scroll, 1)

        banner_cn = QLabel("技术宅照亮世界")
        banner_cn.setAlignment(Qt.AlignmentFlag.AlignCenter)
        banner_cn.setStyleSheet(
            "background: #353535; color: #bdbdbd; font-size: 14pt; "
            "font-style: italic; font-weight: 700; padding: 7px;"
        )
        banner_en = QLabel("TECH OTAKUS ILLUMINATE THE WORLD")
        banner_en.setAlignment(Qt.AlignmentFlag.AlignCenter)
        banner_en.setStyleSheet(
            "background: #3e3e3e; color: #ababab; font-size: 10pt; "
            "font-style: italic; font-weight: 700; padding: 5px;"
        )
        layout.addWidget(banner_cn)
        layout.addWidget(banner_en)

        github_button = QPushButton("探索更多免费好用的工具")
        github_button.setObjectName("primaryButton")
        github_button.setCursor(Qt.CursorShape.PointingHandCursor)
        github_button.setToolTip(AUTHOR_GITHUB_URL)
        github_button.clicked.connect(
            lambda _checked=False: QDesktopServices.openUrl(QUrl(AUTHOR_GITHUB_URL))
        )
        layout.addWidget(github_button)

        footer = QHBoxLayout()
        license_notice = QLabel("许可：非商业使用 · 免费分发")
        license_notice.setObjectName("hint")
        close_button = QPushButton("返回")
        close_button.setObjectName("primaryButton")
        close_button.setMinimumWidth(170)
        close_button.clicked.connect(dialog.accept)
        footer.addWidget(license_notice)
        footer.addStretch(1)
        footer.addWidget(close_button)
        layout.addLayout(footer)
        dialog.exec()

    # -- update checking ---------------------------------------------------

    def check_for_updates_manual(self) -> None:
        self._run_update_check("manual")

    def start_auto_update_check(self) -> None:
        if not self.check_update_on_startup:
            return
        # Fire the background check immediately at startup.
        QTimer.singleShot(300, lambda: self._run_update_check("auto"))

    def _run_update_check(self, mode: str) -> None:
        if self._update_check_running:
            return
        self._update_check_running = True
        if mode == "manual":
            self._set_status("正在检查更新……")

        def worker() -> None:
            try:
                info = check_for_updates()
                reachable = update_sources_reachable()
            except Exception as exc:
                self._log(f"[更新] 检查更新异常：{exc}")
                info = None
                reachable = False
            self.bridge.update_result.emit(mode, {"info": info, "reachable": reachable})

        threading.Thread(target=worker, daemon=True, name="CodecFoundryUpdater").start()

    def _on_update_result(self, mode: str, payload: object) -> None:
        self._update_check_running = False
        data = dict(payload) if isinstance(payload, dict) else {}
        info = data.get("info")
        reachable = bool(data.get("reachable", True))
        if isinstance(info, dict):
            latest = str(info.get("latest") or "")
            self._set_status(f"发现新版本 {latest}，可在更新窗口中查看")
            dialog = UpdateDialog(self, info)
            dialog.exec()
        elif reachable:
            self._set_status(f"已是最新版本 {APP_VERSION}")
            if mode == "manual":
                QMessageBox.information(self, APP_TITLE, "当前已是最新版本。")
        else:
            self._set_status("无法连接更新服务器，请检查网络后重试")
            if mode == "manual":
                QMessageBox.warning(
                    self,
                    APP_TITLE,
                    "无法连接更新服务器，请检查网络后重试。",
                )

    # -- single-instance IPC ----------------------------------------------

    def retry_ipc_claim(self) -> None:
        """Second chance to claim the instance slot once the event loop runs."""
        if self.ipc_server is not None or self.closing:
            return
        server, forwarded = acquire_single_instance(
            getattr(self, "startup_argv", [])
        )
        if forwarded:
            # Another instance took over this launch request; do not keep a
            # second full instance running without IPC.
            self._log("[单实例] 已有实例接管本次启动请求，本窗口自动退出")
            self._begin_safe_exit(running=bool(self.worker and self.worker.is_alive()))
            return
        if server is None:
            return
        self.ipc_server = server
        server.newConnection.connect(self._accept_ipc_connection)
        self._log("[单实例] 已取得单实例服务")

    def _accept_ipc_connection(self) -> None:
        server = self.ipc_server
        if server is None:
            return
        sockets = getattr(self, "_ipc_sockets", None)
        if sockets is None:
            sockets = set()
            self._ipc_sockets = sockets
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            if socket is None:
                continue
            # Keep a reference: the socket dies when Python garbage-collects it.
            sockets.add(socket)
            socket.disconnected.connect(lambda client=socket: sockets.discard(client))
            socket.readyRead.connect(
                lambda client=socket: self._read_ipc_payload(client)
            )

    def _read_ipc_payload(self, socket) -> None:
        try:
            raw = bytes(socket.readAll())
        except (OSError, RuntimeError):
            return
        if not raw.strip():
            return
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                raise ValueError("payload is not a JSON object")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            # Tell the caller the request was NOT accepted so it can fall back
            # to running locally instead of silently losing the job.
            try:
                socket.write(b"err")
                socket.flush()
            except (OSError, RuntimeError):
                pass
            finally:
                socket.disconnectFromServer()
            return
        try:
            socket.write(b"ok")
            socket.flush()
        except (OSError, RuntimeError):
            pass
        finally:
            socket.disconnectFromServer()
        argv = [str(item) for item in data.get("argv", []) if str(item) != "--cli"]
        if not argv:
            self._activate_from_external()
            return
        self._handle_external_request(argv)

    def _activate_from_external(self) -> None:
        if self.closing:
            # A dying instance must never come back to the foreground.
            return
        self._log("[单实例] 收到新启动请求，已激活现有窗口")
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _handle_external_request(self, argv: list[str]) -> None:
        if self.closing:
            self._log("[单实例] 窗口正在退出，忽略外部任务请求")
            return
        if any(flag in argv for flag in ("--version", "--help", "-h", "--doctor", "--dry-run")):
            return
        has_job = "--hlm" in argv or any(not str(item).startswith("-") for item in argv)
        if not has_job:
            self._activate_from_external()
            return
        self._log(f"[单实例] 收到外部任务请求：{subprocess.list2cmdline(argv)}")
        if self.intake_queue is None or self.worker is None or not self.worker.is_alive():
            self._ensure_backend_running()
        if self.intake_queue is None:
            self._log("[单实例] 后台调度器未就绪，任务请求被丢弃")
            return
        self.intake_queue.put(SchedulerRequest(self._with_encoding_preferences(argv), fresh=False))
        self._set_status("已接收外部任务，正在加入编码队列……")

    def _save_session_log(self) -> Path | None:
        self._save_preferences()
        if not self.logging_enabled:
            return None
        self.app_logger.write(f"[退出] {APP_TITLE} 已完成资源释放")
        return APP_LOG_PATH if APP_LOG_PATH.exists() else None

    def _set_safe_exit_topmost(self, enabled: bool) -> None:
        """Temporarily keep the main window above unrelated applications."""
        window_state = self.windowState()
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        self.setWindowState(window_state)
        if enabled or was_visible:
            self.show()
            self.raise_()
            self.activateWindow()

    def closeEvent(self, event) -> None:
        if self.close_finalized:
            event.accept()
            return
        if self.closing:
            event.ignore()
            return
        running = self._has_active_tasks()
        was_topmost = bool(
            self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
        )
        self._set_safe_exit_topmost(True)
        box = QMessageBox(self)
        box.setWindowTitle("退出保护")
        if not self.windowIcon().isNull():
            box.setWindowIcon(self.windowIcon())
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        box.setIcon(QMessageBox.Icon.Warning if running else QMessageBox.Icon.Question)
        if running:
            box.setText("编码或校验任务仍在运行。")
            box.setInformativeText("退出会先停止全部 FFmpeg 进程、等待后台释放资源并保存日志。")
            confirm = box.addButton("停止全部并退出", QMessageBox.ButtonRole.AcceptRole)
        else:
            box.setText("确定退出 CodecFoundry 吗？")
            box.setInformativeText("退出前会保存本次运行日志。")
            confirm = box.addButton("安全退出", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.show()
        box.raise_()
        box.activateWindow()
        box.exec()
        if box.clickedButton() is not confirm:
            if not was_topmost:
                self._set_safe_exit_topmost(False)
            event.ignore()
            return
        event.ignore()
        self._begin_safe_exit(running)

    def _has_active_tasks(self) -> bool:
        """An idle persistent scheduler is not an encoding/verification task."""
        if not (self.worker and self.worker.is_alive()):
            return False
        return bool(
            self.active_slot_files
            or (self.scheduler is not None and self.scheduler.has_work())
            or (self.intake_queue is not None and not self.intake_queue.empty())
            or not self.start_button.isEnabled()
        )

    def _begin_safe_exit(self, running: bool) -> None:
        """Hide first, then perform process cleanup and log persistence."""
        self.closing = True
        self.start_button.setEnabled(False)
        if self.settings_window is not None:
            self.settings_window.close()
        # Immediately release the single-instance slot: a quick relaunch must
        # start a fresh instance instead of forwarding into this dying one.
        if self.ipc_server is not None:
            try:
                self.ipc_server.close()
                self.ipc_server.deleteLater()
            except RuntimeError:
                pass
            self.ipc_server = None
        # Last-resort watchdog: never leave a hidden, unclosable zombie behind.
        self.exit_watchdog = QTimer(self)
        self.exit_watchdog.setSingleShot(True)
        self.exit_watchdog.setInterval(20000)
        self.exit_watchdog.timeout.connect(lambda: os._exit(0))
        self.exit_watchdog.start()
        # Drop the topmost hint set for the confirmation box, then hide.
        self._set_safe_exit_topmost(False)
        self.hide()
        if running:
            self._set_status("正在停止任务、释放资源并保存日志……")
            self.stop_all()
            self.close_timer.start()
        else:
            if self.scheduler is not None:
                self.scheduler.request_shutdown()
            if self.worker and self.worker.is_alive():
                self.close_timer.start()
            self._finish_close_when_ready()

    def _finish_close_when_ready(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        self.close_timer.stop()
        self._finalize_close()

    def _finalize_close(self) -> None:
        if self.close_finalized:
            return
        try:
            set_output_callback(None)
            set_event_callback(None)
            application = QApplication.instance()
            if application is not None:
                try:
                    application.removeEventFilter(self)
                except RuntimeError:
                    pass
            if self.ipc_server is not None:
                try:
                    self.ipc_server.close()
                    self.ipc_server.deleteLater()
                except RuntimeError:
                    pass
                self.ipc_server = None
            self.log_saved_path = self._save_session_log()
            self.app_logger.close()
            self.close_finalized = True
            self.close()
        finally:
            watchdog = getattr(self, "exit_watchdog", None)
            if watchdog is not None:
                watchdog.stop()
            # The main window is deliberately hidden before cleanup.  Qt does
            # not reliably emit lastWindowClosed when an already-hidden window
            # closes, so explicitly stop the event loop after every resource
            # is released.
            application = QApplication.instance()
            if application is not None:
                application.quit()


def run_ffmpeg_startup_phase() -> bool:
    """Provision FFmpeg before the main window exists; False on failure/cancel.

    The dedicated FfmpegSetupWindow shows per-archive progress, speed and ETA
    while the main interface stays unstarted; it can be minimized to the tray
    ("后台加载") and closing it cancels the install so the process exits cleanly
    without background leftovers.
    """
    setup = FfmpegSetupWindow()
    cancel_event = threading.Event()
    setup.set_cancel_event(cancel_event)
    outcome: dict[str, object] = {}
    finished = threading.Event()

    def progress_callback(stage, name, done, total, speed, eta) -> None:
        try:
            setup.report_progress(
                {
                    "stage": stage,
                    "name": name,
                    "done": done,
                    "total": total,
                    "speed": speed,
                    "eta": eta,
                }
            )
        except RuntimeError:
            pass

    def worker() -> None:
        try:
            ffmpeg_path, ffprobe_path = ensure_ffmpeg_runtime(
                progress_callback=progress_callback, cancel_event=cancel_event
            )
            outcome["ffmpeg"] = str(ffmpeg_path)
            outcome["ffprobe"] = str(ffprobe_path)
            outcome["installed"] = ffmpeg_installed_this_run()
        except TranscodeError as exc:
            if cancel_event.is_set():
                outcome["cancelled"] = True
            else:
                outcome["error"] = str(exc)
        finished.set()

    setup.set_install_running(True)
    threading.Thread(
        target=worker, daemon=True, name="CodecFoundryFfmpegSetup"
    ).start()

    show_timer = QTimer()
    show_timer.setSingleShot(True)
    show_timer.setInterval(250)
    show_timer.timeout.connect(
        lambda: setup.show() if not finished.is_set() else None
    )
    show_timer.start()

    application = QApplication.instance()
    while not finished.is_set():
        if application is not None:
            application.processEvents()
        time.sleep(0.02)
    if application is not None:
        application.processEvents()
    show_timer.stop()
    setup._on_done(outcome)
    if outcome.get("cancelled"):
        setup._cancel_requested = True
        setup.close()
        return False
    if outcome.get("error"):
        setup.show()
        setup.raise_()
        setup.activateWindow()
        setup.exec()
        return False
    if outcome.get("installed"):
        box = QMessageBox()
        box.setWindowTitle(f"{APP_NAME} · FFmpeg 安装完成")
        box.setText("FFmpeg 已安装到应用目录。")
        box.setInformativeText(
            "是否同时安装到 C:\\Windows 使系统全局可用？\n"
            "选择“全局安装”会弹出 UAC 管理员授权。"
        )
        yes = box.addButton("全局安装（UAC）", QMessageBox.ButtonRole.YesRole)
        no = box.addButton("仅应用目录", QMessageBox.ButtonRole.NoRole)
        box.setDefaultButton(no)
        box.exec()
        if box.clickedButton() is yes:
            success = copy_ffmpeg_to_system(FFMPEG_INSTALL_DIR)
            QMessageBox.information(
                None,
                APP_TITLE,
                "已全局安装到 C:\\Windows。" if success else "全局安装失败或已被取消；应用目录版本仍可使用。",
            )
    setup.close()
    return True


def gui_main(argv: Sequence[str] | None = None) -> int:
    gui_arguments = list(argv) if argv is not None else sys.argv[1:]
    gui_parser = argparse.ArgumentParser(add_help=False)
    gui_parser.add_argument("--hlm", type=Path)
    gui_options, unknown = gui_parser.parse_known_args(gui_arguments)
    if unknown:
        raise TranscodeError(f"无法识别 GUI 启动参数：{' '.join(unknown)}")
    detach_windows_console_for_gui()
    if os.name == "nt":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                f"O-TREE.CodecFoundry.{APP_VERSION}"
            )
        except (AttributeError, OSError):
            pass
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    source_icon = load_application_icon()
    if source_icon is not None:
        app.setWindowIcon(source_icon)
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(COLOR_BG))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(COLOR_TEXT))
    palette.setColor(QPalette.ColorRole.Base, QColor(COLOR_ENTRY))
    palette.setColor(QPalette.ColorRole.Text, QColor(COLOR_TEXT))
    palette.setColor(QPalette.ColorRole.Button, QColor(COLOR_PANEL))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(COLOR_TEXT))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(COLOR_BLUE))
    app.setPalette(palette)
    app.setStyleSheet(APP_STYLESHEET)
    use_ipc = single_instance_preferred()
    ipc_server: QLocalServer | None = None
    forwarded = False
    if use_ipc:
        ipc_server, forwarded = acquire_single_instance(gui_arguments)
    if forwarded:
        # The request was handed to the running instance; do not open a second window.
        return 0
    # FFmpeg version check/install runs at startup, before the main window.
    if not run_ffmpeg_startup_phase():
        return 1
    window = CodecFoundryWindow(ipc_server=ipc_server)
    window.startup_argv = list(gui_arguments)
    window.show()
    QTimer.singleShot(0, report_startup)
    if ipc_server is None and use_ipc:
        # Lost the claim race: retry once the event loop is running.
        QTimer.singleShot(600, window.retry_ipc_claim)
    if gui_options.hlm:
        try:
            window.import_hlm(gui_options.hlm)
        except TranscodeError as exc:
            QMessageBox.critical(window, APP_TITLE, f"无法载入 FlashCut HLM：\n{exc}")
    QTimer.singleShot(0, window.resume_paused_batch_if_available)
    window.start_auto_update_check()
    return app.exec()


if __name__ == "__main__":
    if "--cli" in sys.argv or "--version" in sys.argv:
        cli_args = [argument for argument in sys.argv[1:] if argument != "--cli"]
        if "--version" in cli_args:
            raise SystemExit(main(cli_args))
        if single_instance_preferred() and _cli_request_can_forward(cli_args):
            app = QApplication.instance() or QApplication(["CodecFoundry-forward"])
            if _forward_to_running_instance(cli_args):
                raise SystemExit(0)
        raise SystemExit(main(cli_args, standalone_launch=True))
    raise SystemExit(gui_main(sys.argv[1:]))
