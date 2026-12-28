"""Only manage the workstation's own launch task. No scheduled trading or recap."""
import json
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
    result = subprocess.run(["schtasks", "/Query", "/TN", TASK, "/XML"], capture_output=True)
    if result.returncode:
        return {"status": "未配置或无法读取"}
    return parse(result.stdout)


def parse(xml):
    root = ET.fromstring(xml)
    command = root.findtext(".//{*}Exec/{*}Command", "").strip('"')
    args = root.findtext(".//{*}Exec/{*}Arguments", "")
    known = os.path.basename(command) == "启动炒股工作台.bat" or str(ENTRY) in args
    enabled = root.findtext("./{*}Settings/{*}Enabled", "true") == "true"
    return dict(target=command if known else "未知同名任务", known=known, enabled=enabled,
                stable=str(ENTRY) in args, status="已启用" if enabled else "已停用")


def schedule(enabled, when, repair=False):
    state = query()
    if state.get("known") is False:
        raise ValueError("发现其他同名任务，已停止操作")
    if repair:
        if not state.get("enabled") or not state.get("known") or state.get("stable"):
            return
        args = ["/Change", "/TN", TASK, "/TR", f'"{sys.executable}" "{ENTRY}"']
    elif enabled:
        args = ["/Create", "/TN", TASK, "/TR", f'"{sys.executable}" "{ENTRY}"', "/SC",
                "WEEKLY", "/D", "MON,TUE,WED,THU,FRI", "/ST", when]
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
