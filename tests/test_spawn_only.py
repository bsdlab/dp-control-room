import logging
import sys
import time
from pathlib import Path

import psutil
import pytest

from control_room.utils.modules import ControlRoomModuleSpawnOnly, initialize_modules

CFG_PATH = Path("./tests/resources/test_cfg.toml").resolve()

# A process which simply stays alive until it is terminated
SLEEPER_ARGS = ["-c", "import time; time.sleep(60)"]


def process_alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def exe_module_cfg(**extra) -> dict:
    return {
        "kind": "exe",
        "type": "spawn_only",
        "path": sys.executable,
        "args": SLEEPER_ARGS,
    } | extra


@pytest.fixture()
def spawn_only_connection():
    cfg = {"modules": {"dp-sleeper": exe_module_cfg()}}
    conn = initialize_modules(cfg, CFG_PATH)[0]
    yield conn
    try:
        conn.stop()
    except Exception:
        pass


def test_spawn_only_creates_no_communicator(spawn_only_connection):
    conn = spawn_only_connection
    assert isinstance(conn, ControlRoomModuleSpawnOnly)
    assert conn.communicator is None
    assert conn.gui_pcomms == [], "Spawn only modules must not expose pcomms"


def test_spawn_only_lifetime_is_managed(spawn_only_connection):
    """The process is started and terminated alongside the connection."""
    conn = spawn_only_connection
    assert conn.is_up() is False, "Module should not be up before it is started"

    conn.start()  # must not try to connect
    time.sleep(0.5)
    pid = conn.launcher.process.pid
    assert conn.is_up() is True, "Running process should be reported as up"

    conn.get_pcommands()  # called by main.py for every connection
    assert conn.pcomms == []

    conn.stop()
    assert conn.is_up() is False, "Module should not be up after it was stopped"
    assert not process_alive(pid), (
        "Process should be terminated when the module is stopped"
    )


def test_spawn_only_reports_crashed_process_as_down(spawn_only_connection):
    conn = spawn_only_connection
    conn.start()
    time.sleep(0.5)
    conn.launcher.process.kill()
    conn.launcher.process.wait(timeout=5)
    assert conn.is_up() is False


def test_spawn_only_works_for_python_modules():
    cfg = {
        "modules": {
            "modules_root": "./tests/resources/",
            "dp-mockupmodule": {"kind": "python", "type": "spawn_only"},
        }
    }
    conn = initialize_modules(cfg, CFG_PATH)[0]
    assert isinstance(conn, ControlRoomModuleSpawnOnly)
    assert conn.communicator is None


def test_spawn_only_ignores_ip_and_port_for_connection(caplog, monkeypatch):
    monkeypatch.setattr(logging.getLogger("control_room"), "propagate", True)
    cfg = {"modules": {"dp-sleeper": exe_module_cfg(ip="127.0.0.1", port=8099)}}

    with caplog.at_level(logging.WARNING, logger="control_room"):
        conn = initialize_modules(cfg, CFG_PATH)[0]

    assert conn.communicator is None
    assert any("spawn_only" in msg for msg in caplog.messages)


def test_spawn_only_type_is_case_insensitive():
    cfg = {"modules": {"dp-sleeper": exe_module_cfg(type=" Spawn_Only ")}}
    conn = initialize_modules(cfg, CFG_PATH)[0]
    assert isinstance(conn, ControlRoomModuleSpawnOnly)


def test_spawn_only_conflicts_with_conn_only():
    cfg = {"modules": {"dp-x": {"kind": "conn_only", "type": "spawn_only"}}}
    with pytest.raises(ValueError, match="spawn_only"):
        initialize_modules(cfg, CFG_PATH)


def test_missing_connection_hints_at_spawn_only():
    cfg = {"modules": {"dp-sleeper": exe_module_cfg(type="something-else")}}
    with pytest.raises(ValueError, match="spawn_only"):
        initialize_modules(cfg, CFG_PATH)


def test_half_configured_connection_raises_value_error():
    module_cfg = {"kind": "exe", "path": sys.executable, "port": 8099}
    cfg = {"modules": {"dp-sleeper": module_cfg}}
    with pytest.raises(ValueError, match="both must be set"):
        initialize_modules(cfg, CFG_PATH)
