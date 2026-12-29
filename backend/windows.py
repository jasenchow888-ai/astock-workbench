"""Only manage the workstation's own launch task. No scheduled trading or recap."""

import json
import ntpath
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from .storage import BASE, HOME, TEST, atomic

TASK = "AStockWorkbenchDailyScan"
ENTRY = HOME / "start-workbench.py"
CONFIG = HOME / "validated.json"


def query():
    if os.name != "nt" or TEST:
        return {"status": "非 Windows 或隔离模式"}
    result = subprocess.run(
        ["schtasks", "/Query", "/TN", TASK, "/XML"], capture_output=True
    )
    if result.returncode:
        return {"status": "未配置或无法读取"}
    state = parse(result.stdout)
    if state.get("stable"):
        try:
            state["target"] += " → " + json.loads(CONFIG.read_text("utf8"))
        except (OSError, ValueError, TypeError):
            state["status"] += "，验证目标不可读"
    return state


def parse(xml):
    root = ET.fromstring(xml)
    command = root.findtext(".//{*}Exec/{*}Command", "").strip('"')
    args = root.findtext(".//{*}Exec/{*}Arguments", "")
    stable = args.strip().strip('"').casefold() == str(ENTRY).casefold()
    known = ntpath.basename(command) == "启动炒股工作台.bat" or stable
    enabled = root.findtext("./{*}Settings/{*}Enabled", "true").strip().lower() in (
        "true",
        "1",
    )
    target = (
        " ".join(part for part in (command, args) if part) if known else "未知同名任务"
    )
    return dict(
        target=target,
        known=known,
        enabled=enabled,
        stable=stable,
        status="已启用" if enabled else "已停用",
    )


def schedule(enabled, when, repair=False):
    state = query()
    if state.get("known") is False:
        raise ValueError("发现其他同名任务，已停止操作")
    if repair:
        if not state.get("enabled") or not state.get("known") or state.get("stable"):
            return
        args = ["/Change", "/TN", TASK, "/TR", f'"{sys.executable}" "{ENTRY}"']
    elif enabled:
        args = [
            "/Create",
            "/TN",
            TASK,
            "/TR",
            f'"{sys.executable}" "{ENTRY}"',
            "/SC",
            "WEEKLY",
            "/D",
            "MON,TUE,WED,THU,FRI",
            "/ST",
            when,
        ]
        if state.get("known"):
            args.append("/F")
    else:
        if not state.get("known"):
            return
        args = ["/Delete", "/TN", TASK, "/F"]
    subprocess.run(["schtasks", *args], check=True, capture_output=True)


def validated_start():
    if os.name != "nt" or TEST:
        return
    runner = """import json, subprocess, sys
from pathlib import Path
base = Path(json.loads(Path(__file__).with_name('validated.json').read_text('utf8')))
subprocess.run([sys.executable, str(base/'app.py'), '--no-browser'], cwd=base)
"""
    tmp = ENTRY.with_suffix(".tmp")
    tmp.write_text(runner, encoding="utf8")
    tmp.replace(ENTRY)
    atomic(CONFIG, str(BASE))
    schedule(True, None, repair=True)
