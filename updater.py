from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

APP_DIR = Path(__file__).resolve().parent
ARCHIVE_URL = "https://github.com/tacticatrus-spec/wb-assistant/archive/refs/heads/main.zip"
ALLOWED_TOP = {"app.py", "requirements.txt", "run.bat", "updater.py", "update.json", "update.bat", "static", "templates"}


def safe_members(package: zipfile.ZipFile):
    entries = []
    for member in package.infolist():
        path = PurePosixPath(member.filename)
        parts = path.parts
        if len(parts) < 2 or parts[1] not in ALLOWED_TOP:
            continue
        if any(part in ("", ".", "..") for part in parts):
            raise RuntimeError("Архив содержит небезопасный путь")
        relative = Path(*parts[1:])
        entries.append((member, relative))
    if not entries:
        raise RuntimeError("В архиве не найдены файлы программы")
    return entries


def wait_then_restart(parent_pid: str | None):
    if parent_pid:
        try:
            pid = int(parent_pid)
            for _ in range(40):
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.5)
            else:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"], check=False,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                time.sleep(1)
        except (ValueError, OSError):
            pass
        if os.name == "nt":
            subprocess.Popen(["cmd", "/c", "start", "", str(APP_DIR / "run.bat")], cwd=APP_DIR,
                             creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
        else:
            subprocess.Popen([sys.executable, str(APP_DIR / "app.py")], cwd=APP_DIR,
                             start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parent_pid = os.environ.get("WB_UPDATE_PARENT_PID")
    with tempfile.TemporaryDirectory(prefix="wb-update-") as temp_dir:
        root = Path(temp_dir)
        archive = root / "update.zip"
        request = urllib.request.Request(ARCHIVE_URL, headers={"User-Agent": "WB-Assistant-Updater"})
        with urllib.request.urlopen(request, timeout=60) as response, archive.open("wb") as output:
            shutil.copyfileobj(response, output)
        with zipfile.ZipFile(archive) as package:
            entries = safe_members(package)
            stage = root / "stage"
            for member, relative in entries:
                destination = stage / relative
                if member.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with package.open(member) as source, destination.open("wb") as target:
                        shutil.copyfileobj(source, target)
        if not (stage / "app.py").is_file() or not (stage / "update.json").is_file():
            raise RuntimeError("В обновлении отсутствуют обязательные файлы")

        backup = APP_DIR / "backups" / ("code_update_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
        backup.mkdir(parents=True, exist_ok=True)
        for name in ALLOWED_TOP:
            current, incoming = APP_DIR / name, stage / name
            if not incoming.exists():
                continue
            if current.exists():
                saved = backup / name
                if current.is_dir():
                    shutil.copytree(current, saved, dirs_exist_ok=True)
                else:
                    shutil.copy2(current, saved)
            if incoming.is_dir():
                shutil.copytree(incoming, current, dirs_exist_ok=True)
            else:
                shutil.copy2(incoming, current)
    wait_then_restart(parent_pid)


if __name__ == "__main__":
    main()
