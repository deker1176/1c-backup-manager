# -*- coding: utf-8 -*-
"""Opt-in Windows EXE updates from verified GitHub Releases (never from branch HEAD)."""
from __future__ import annotations

from dataclasses import dataclass
import ctypes
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import urlparse
from urllib.request import Request, urlopen

REPOSITORY = "deker1176/1c-backup-manager"
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASE_EXE = "1CBackupManager.exe"
MAX_EXE_BYTES = 250 * 1024 * 1024
SERVICE_NAME = "OneCBackupManager"
USER_AGENT = "1CBackupManager-Updater/1.0"


@dataclass(frozen=True)
class ReleaseUpdate:
    version: str
    notes: str
    url: str
    sha256: str
    size: int
    release_page: str


def version_tuple(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?", str(value).strip())
    if not match:
        raise ValueError(f"Недопустимый номер версии: {value}")
    return tuple(int(part or 0) for part in match.groups())


def _request(url: str, accept: str = "application/octet-stream") -> Request:
    return Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})


def _read_limited(url: str, limit: int = 1024 * 1024) -> bytes:
    with urlopen(_request(url, "application/vnd.github+json"), timeout=15) as response:
        payload = response.read(limit + 1)
    if len(payload) > limit:
        raise ValueError("Ответ сервера слишком большой")
    return payload


def _release_exe_url_ok(url: str, version: str) -> bool:
    p = urlparse(url)
    return (p.scheme == "https" and p.netloc == "github.com" and not p.query
            and not p.fragment
            and p.path == f"/{REPOSITORY}/releases/download/v{version}/{RELEASE_EXE}")


def _sha_from_sums(release: dict, version: str) -> str:
    for asset in release.get("assets", []):
        if asset.get("name") != "SHA256SUMS.txt":
            continue
        url = str(asset.get("browser_download_url", ""))
        expected_url = f"https://github.com/{REPOSITORY}/releases/download/v{version}/SHA256SUMS.txt"
        if url != expected_url:
            raise ValueError("Неожиданный URL файла контрольных сумм")
        data = _read_limited(url, 65536).decode("utf-8-sig")
        for line in data.splitlines():
            match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?1CBackupManager\.exe", line.strip())
            if match:
                return match.group(1).lower()
    raise ValueError("У релиза отсутствует проверяемая контрольная сумма SHA-256")


def parse_release(release: dict, current_version: str) -> ReleaseUpdate | None:
    if release.get("draft") or release.get("prerelease"):
        return None
    tag = str(release.get("tag_name", "")).strip()
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError("У релиза некорректный тег версии")
    version = tag[1:]
    if version_tuple(version) <= version_tuple(current_version):
        return None
    asset = next((a for a in release.get("assets", []) if a.get("name") == RELEASE_EXE), None)
    if not asset:
        raise ValueError("В новом релизе отсутствует 1CBackupManager.exe")
    url = str(asset.get("browser_download_url", ""))
    if not _release_exe_url_ok(url, version):
        raise ValueError("Неожиданный адрес исполняемого файла")
    size = int(asset.get("size") or 0)
    if not (0 < size <= MAX_EXE_BYTES):
        raise ValueError("Недопустимый размер файла обновления")
    digest = str(asset.get("digest") or "").lower()
    if digest.startswith("sha256:"):
        sha = digest[7:]
    elif not digest:
        sha = _sha_from_sums(release, version)
    else:
        raise ValueError("Неизвестный алгоритм контрольной суммы")
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("Недопустимая контрольная сумма SHA-256")
    return ReleaseUpdate(version, str(release.get("body") or ""),
                         url, sha, size, str(release.get("html_url") or ""))


def check_for_update(current_version: str) -> ReleaseUpdate | None:
    payload = json.loads(_read_limited(LATEST_RELEASE_API).decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Неожиданный ответ GitHub")
    return parse_release(payload, current_version)


def download_update(release: ReleaseUpdate, progress=None) -> Path:
    """Download only to a new temp directory; never overwrite a running EXE."""
    if not _release_exe_url_ok(release.url, release.version):
        raise ValueError("Недоверенный адрес скачивания")
    dest_dir = Path(tempfile.mkdtemp(prefix="1cbm_update_"))
    dest = dest_dir / RELEASE_EXE
    digest = hashlib.sha256()
    received = 0
    try:
        with urlopen(_request(release.url), timeout=40) as response, dest.open("wb") as target:
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                received += len(block)
                if received > MAX_EXE_BYTES or received > release.size:
                    raise ValueError("Размер скачанного файла больше объявленного")
                digest.update(block)
                target.write(block)
                if progress:
                    progress(received, release.size)
        if received != release.size:
            raise ValueError("Файл загружен не полностью")
        if digest.hexdigest().lower() != release.sha256.lower():
            raise ValueError("Контрольная сумма SHA-256 не совпадает. Обновление отменено")
        return dest
    except Exception:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise


# Executed only *after* the GUI has exited, in a separate elevated PowerShell process.
# The service is stopped gracefully; a timed-out stop leaves the old EXE in place.
UPDATER_PS1 = r'''
param(
    [Parameter(Mandatory=$true)][string]$Target,
    [Parameter(Mandatory=$true)][string]$Package,
    [Parameter(Mandatory=$true)][string]$ExpectedHash,
    [Parameter(Mandatory=$true)][int]$ParentPid,
    [Parameter(Mandatory=$true)][string]$LogPath
)
$ErrorActionPreference = 'Stop'
$backup = "$Target.rollback"
$moved = $false
$wasRunning = $false
try {
    try { Wait-Process -Id $ParentPid -Timeout 120 -ErrorAction SilentlyContinue } catch { }
    if (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) {
        throw 'The old GUI has not closed. No files have been replaced.'
    }
    $service = Get-Service -Name 'OneCBackupManager' -ErrorAction SilentlyContinue
    if ($service) {
        $svcInfo = Get-CimInstance Win32_Service -Filter "Name='OneCBackupManager'"
        if ($svcInfo) {
            $cmd = [string]$svcInfo.PathName
            if ($cmd.StartsWith('"')) {
                $svcExe = $cmd.Split('"')[1]
            } else {
                $match = [regex]::Match($cmd, '^(.+?\.exe)(?:\s|$)', 'IgnoreCase')
                $svcExe = $match.Groups[1].Value
            }
            if (-not $svcExe -or
                [System.IO.Path]::GetFullPath($svcExe) -ine [System.IO.Path]::GetFullPath($Target)) {
                throw 'The Windows service points to a different EXE. Update it manually.'
            }
        }
        $wasRunning = $service.Status -eq 'Running'
        if ($wasRunning) {
            Stop-Service -Name 'OneCBackupManager' -ErrorAction Stop
            $service.WaitForStatus('Stopped', [TimeSpan]::FromMinutes(15))
        }
    }
    if (-not (Test-Path -LiteralPath $Package)) { throw 'Downloaded EXE is missing.' }
    $hash = (Get-FileHash -LiteralPath $Package -Algorithm SHA256).Hash
    if ($hash -ine $ExpectedHash) { throw 'SHA-256 verification failed.' }
    if (-not (Test-Path -LiteralPath $Target)) { throw 'Current EXE is missing.' }

    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Force }
    Move-Item -LiteralPath $Target -Destination $backup -ErrorAction Stop
    $moved = $true
    Copy-Item -LiteralPath $Package -Destination $Target -ErrorAction Stop
    if ((Get-FileHash -LiteralPath $Target -Algorithm SHA256).Hash -ine $ExpectedHash) {
        throw 'Installed EXE failed SHA-256 verification.'
    }
    if ($wasRunning) {
        Start-Service -Name 'OneCBackupManager' -ErrorAction Stop
        (Get-Service -Name 'OneCBackupManager').WaitForStatus('Running', [TimeSpan]::FromSeconds(60))
    }
    # The GUI is relaunched by a non-elevated watcher under the original user.
    ("OK " + (Get-Date -Format o)) | Out-File -LiteralPath $LogPath -Encoding utf8
    Remove-Item -LiteralPath $Package -Force -ErrorAction SilentlyContinue
    exit 0
} catch {
    $errorText = $_.Exception.ToString()
    if ($moved) {
        try {
            # Never roll back an EXE while the newly started service still holds it.
            if ($wasRunning -and (Get-Service -Name 'OneCBackupManager').Status -eq 'Running') {
                Stop-Service -Name 'OneCBackupManager' -ErrorAction Stop
                (Get-Service -Name 'OneCBackupManager').WaitForStatus(
                    'Stopped', [TimeSpan]::FromMinutes(15))
            }
            if (Test-Path -LiteralPath $Target) { Remove-Item -LiteralPath $Target -Force }
            Move-Item -LiteralPath $backup -Destination $Target -ErrorAction Stop
        } catch { $errorText += "; ROLLBACK FAILED: " + $_.Exception.ToString() }
    }
    if ($wasRunning) {
        try {
            if ((Get-Service -Name 'OneCBackupManager').Status -ne 'Running') {
                Start-Service -Name 'OneCBackupManager' -ErrorAction Stop
            }
        } catch { $errorText += "; SERVICE RESTART FAILED: " + $_.Exception.ToString() }
    }
    ("ERROR " + (Get-Date -Format o) + ": " + $errorText) |
        Out-File -LiteralPath $LogPath -Encoding utf8
    exit 1
}
'''



# Launched by the original (non-elevated) GUI to preserve its Windows identity.
RESTART_PS1 = r'''
param(
    [Parameter(Mandatory=$true)][string]$Target,
    [Parameter(Mandatory=$true)][string]$LogPath
)
$deadline = (Get-Date).AddMinutes(20)
while ((Get-Date) -lt $deadline) {
    if (Test-Path -LiteralPath $LogPath) {
        $result = Get-Content -LiteralPath $LogPath -Raw -ErrorAction SilentlyContinue
        if ($result -match '^OK ') {
            Start-Process -FilePath $Target
            exit 0
        }
        if ($result -match '^ERROR ') {
            # A failed rollback may leave a partial EXE. Do not start it automatically.
            Add-Type -AssemblyName System.Windows.Forms
            [System.Windows.Forms.MessageBox]::Show(
                "Обновление не установлено. Проверьте журнал: $LogPath",
                '1C Backup Manager', 'OK', 'Error') | Out-Null
            exit 1
        }
    }
    Start-Sleep -Seconds 2
}
'''

def launch_updater(package: Path, release: ReleaseUpdate) -> Path:
    """Ask Windows for elevation and start the external updater. Returns its log path."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise RuntimeError("Установка обновлений доступна только в собранной версии Windows EXE")
    target = Path(sys.executable).resolve()
    if target.name.lower() != RELEASE_EXE.lower():
        raise RuntimeError("Для автоматического обновления EXE должен называться 1CBackupManager.exe")
    if not package.is_file():
        raise FileNotFoundError("Загруженное обновление не найдено")
    updater_dir = package.parent
    script = updater_dir / "apply_update.ps1"
    watcher = updater_dir / "restart_gui.ps1"
    log = updater_dir / "update_result.log"
    script.write_text(UPDATER_PS1, encoding="utf-8-sig")
    watcher.write_text(RESTART_PS1, encoding="utf-8-sig")
    args = subprocess.list2cmdline([
        "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(script), "-Target", str(target), "-Package", str(package),
        "-ExpectedHash", release.sha256, "-ParentPid", str(os.getpid()),
        "-LogPath", str(log)
    ])
    shell_execute = ctypes.windll.shell32.ShellExecuteW
    shell_execute.restype = ctypes.c_void_p
    result = shell_execute(None, "runas", "powershell.exe", args, str(updater_dir), 1)
    if not result or result <= 32:
        raise OSError(f"Не удалось запустить обновление (код {result}); старый EXE не изменён")
    # This process is created without elevation, so DPAPI and the GUI user are preserved.
    # If the watcher cannot start, the update still proceeds; user may reopen GUI manually.
    try:
        subprocess.Popen([
            "powershell.exe", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", str(watcher),
            "-Target", str(target), "-LogPath", str(log),
        ], cwd=str(updater_dir), creationflags=0x08000000)
    except OSError:
        pass
    return log


class UpdateController:
    """Tk controller: non-blocking checks and downloads, explicit user confirmation."""
    def __init__(self, root, version: str, is_busy, close_gui):
        self.root = root
        self.version = version
        self.is_busy = is_busy
        self.close_gui = close_gui
        self.events = queue.Queue()
        self.checking = False
        self.downloading = False
        self.dialog = None
        self.status = None
        self.install_button = None
        self.later_button = None
        self.root.after(200, self._drain)
        self.root.after(2500, lambda: self.check(silent=True))

    def check(self, silent: bool = False):
        if self.checking or self.downloading:
            return
        self.checking = True

        def run():
            try:
                info = check_for_update(self.version)
                self.events.put(("checked", info, silent))
            except Exception as exc:
                self.events.put(("check_error", str(exc), silent))

        threading.Thread(target=run, daemon=True, name="GitHubUpdateCheck").start()

    def _show_release(self, info: ReleaseUpdate):
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        window = tk.Toplevel(self.root)
        self.dialog = window
        window.title("Обновление 1C Backup Manager")
        window.geometry("600x410")
        window.minsize(480, 320)
        window.transient(self.root)
        window.protocol("WM_DELETE_WINDOW", self._close_dialog)
        ttk.Label(window, text=f"Доступна версия {info.version} (установлена {self.version})",
                  font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=16, pady=(16, 8))
        ttk.Label(window, text="Что нового в релизе:").pack(anchor="w", padx=16)
        notes = tk.Text(window, height=10, wrap="word")
        notes.pack(fill="both", expand=True, padx=16, pady=(4, 10))
        notes.insert("1.0", (info.notes or "Описание изменений не опубликовано.")[:6000])
        notes.configure(state="disabled")
        self.status = tk.StringVar(value="Сначала будет скачан и проверен SHA-256.")
        ttk.Label(window, textvariable=self.status, wraplength=560).pack(
            anchor="w", padx=16, pady=(0, 8))
        buttons = ttk.Frame(window)
        buttons.pack(fill="x", padx=16, pady=(0, 16))
        self.install_button = ttk.Button(buttons, text="Скачать и установить",
                                         command=lambda: self._download(info))
        self.install_button.pack(side="left")
        self.later_button = ttk.Button(buttons, text="Позже", command=self._close_dialog)
        self.later_button.pack(side="right")

    def _close_dialog(self):
        if self.downloading:
            messagebox.showinfo("Обновление", "Дождитесь завершения загрузки.", parent=self.root)
            return
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.destroy()

    def _download(self, info: ReleaseUpdate):
        if self.downloading:
            return
        if self.is_busy():
            messagebox.showwarning("Обновление",
                                   "Сейчас выполняется резервное копирование. Завершите задания перед обновлением.",
                                   parent=self.root)
            return
        if not messagebox.askyesno(
            "Установить обновление",
            "Программа будет закрыта и запущена снова.\n"
            "Windows-служба резервного копирования будет временно остановлена "
            "с ожиданием завершения текущего задания.\n"
            "Настройки и архивы не изменятся. Продолжить?",
            parent=self.root
        ):
            return
        self.downloading = True
        self.install_button.configure(state="disabled")
        self.later_button.configure(state="disabled")
        self.status.set("Скачивание обновления...")

        def progress(received, total):
            self.events.put(("progress", received, total))

        def run():
            try:
                package = download_update(info, progress=progress)
                self.events.put(("ready", package, info))
            except Exception as exc:
                self.events.put(("download_error", str(exc), None))

        threading.Thread(target=run, daemon=True, name="GitHubUpdateDownload").start()

    def _drain(self):
        try:
            while True:
                event, value, extra = self.events.get_nowait()
                if event == "checked":
                    self.checking = False
                    if value:
                        self._show_release(value)
                    elif not extra:
                        messagebox.showinfo("Обновления", f"Установлена актуальная версия {self.version}.",
                                            parent=self.root)
                elif event == "check_error":
                    self.checking = False
                    if not extra:
                        messagebox.showerror("Проверка обновлений", value, parent=self.root)
                elif event == "progress":
                    if self.status is not None:
                        self.status.set(f"Скачано {value / 1048576:.1f} из {extra / 1048576:.1f} МБ")
                elif event == "download_error":
                    self.downloading = False
                    if self.install_button and self.install_button.winfo_exists():
                        self.install_button.configure(state="normal")
                    if self.later_button and self.later_button.winfo_exists():
                        self.later_button.configure(state="normal")
                    messagebox.showerror("Ошибка обновления", value, parent=self.root)
                elif event == "ready":
                    self.downloading = False
                    if self.is_busy():
                        shutil.rmtree(value.parent, ignore_errors=True)
                        messagebox.showwarning("Обновление", "Началось резервное копирование; обновление отменено.",
                                               parent=self.root)
                        if self.install_button and self.install_button.winfo_exists():
                            self.install_button.configure(state="normal")
                        if self.later_button and self.later_button.winfo_exists():
                            self.later_button.configure(state="normal")
                        continue
                    try:
                        log = launch_updater(value, extra)
                    except Exception as exc:
                        shutil.rmtree(value.parent, ignore_errors=True)
                        if self.install_button and self.install_button.winfo_exists():
                            self.install_button.configure(state="normal")
                        if self.later_button and self.later_button.winfo_exists():
                            self.later_button.configure(state="normal")
                        messagebox.showerror("Ошибка запуска обновления", str(exc), parent=self.root)
                        continue
                    messagebox.showinfo(
                        "Обновление",
                        "Установщик запущен. Программа закроется и перезапустится после обновления.\n"
                        f"При ошибке журнал: {log}", parent=self.root)
                    self.close_gui()
                    return
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self.root.after(200, self._drain)
        except tk.TclError:
            pass
