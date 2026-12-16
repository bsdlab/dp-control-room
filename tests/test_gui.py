from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from control_room.gui.app import build_app
from control_room.gui.callbacks import (
    filter_log_lines,
    parse_log_lines,
    read_log_tail,
    render_log_line,
)
from control_room.gui.layout import get_module_address, get_module_kind
from control_room.utils.modules import ControlRoomModuleConnection, NoopLauncher

MACROS = {
    "globals": {"sleep_s": 0.1},
    "start_streaming": {
        "name": "START_STREAMING",
        "description": "start streaming",
        "default_json": {"stream_name": "mockup_stream"},
        "cmds": {"com1": ["dp-a", "START", "stream_name=stream_name"]},
    },
}


@dataclass
class FakeModule(ControlRoomModuleConnection):
    def get_pcommands(self) -> None:
        self.pcomms = ["START", "STOP", "GET_PCOMMS", "UP"]

    def is_up(self, timeout_s: float = 0.1) -> bool:
        return True


def fake_modules() -> list[ControlRoomModuleConnection]:
    socket_like = SimpleNamespace(ip="127.0.0.1", port=8080, disconnect=lambda: None)
    with_conn = FakeModule(name="dp-a", launcher=NoopLauncher(), communicator=socket_like)
    # a module without any connection, e.g. only spawned
    no_conn = FakeModule(name="dp-b", launcher=NoopLauncher(), communicator=None)
    no_conn.pcomms = []
    return [with_conn, no_conn]


def collect_ids(component) -> set[str]:
    ids = set()
    if hasattr(component, "id") and getattr(component, "id", None):
        ids.add(component.id)
    children = getattr(component, "children", None)
    if children is None:
        return ids
    if not isinstance(children, (list, tuple)):
        children = [children]
    for child in children:
        if hasattr(child, "to_plotly_json"):
            ids |= collect_ids(child)
    return ids


def test_all_callback_ids_exist_in_layout():
    """Every Input, Output and State of a callback must be part of the layout."""
    app = build_app(fake_modules(), macros=MACROS, cfg_path="configs/example_cfg.toml")
    layout_ids = collect_ids(app.layout)

    missing = set()
    for cb in app._callback_list:
        deps = cb["inputs"] + cb["state"]
        output = cb["output"]
        parts = output[2:-2].split("...") if output.startswith("..") else [output]
        dep_ids = [d["id"] for d in deps] + [p.rsplit(".", 1)[0] for p in parts]
        missing |= {i for i in dep_ids if i not in layout_ids}

    assert not missing, f"Callbacks reference ids missing in the layout: {missing}"


def test_modules_without_connection_get_no_command_tile():
    app = build_app(fake_modules(), macros=None)
    layout_ids = collect_ids(app.layout)

    assert "dp-a_tile" in layout_ids
    assert "dp-b_tile" not in layout_ids
    # but both are listed in the module details dropdown
    assert {"dp-a_check_box", "dp-b_check_box"} <= layout_ids


def test_module_labels():
    with_conn, no_conn = fake_modules()
    assert get_module_address(with_conn) == "127.0.0.1:8080"
    assert get_module_address(no_conn) == "no connection"
    assert get_module_kind(with_conn) == "connection only"


LOG = [
    "2026-12-16 15:02:11,123 - control_room - INFO - Opening control room",
    "2026-12-16 15:02:12,001 - dp-a - ERROR - Something failed",
    "Traceback (most recent call last):",
    '  File "x.py", line 1',
    "2026-12-16 15:02:13,500 - control_room - WARNING - Timeout while getting pcomms",
    "2026-12-16 15:02:14,000 - control_room - DEBUG - Sending msg='START'",
]


def test_parse_log_lines_keeps_continuations_with_previous_level():
    entries = parse_log_lines(LOG)

    assert entries[0] == {
        "time": "15:02:11",
        "level": "INFO",
        "source": "control_room",
        "msg": "Opening control room",
    }
    assert [e["level"] for e in entries] == [
        "INFO",
        "ERROR",
        "ERROR",
        "ERROR",
        "WARNING",
        "DEBUG",
    ]
    assert entries[2]["time"] == "" and entries[2]["msg"].startswith("Traceback")


@pytest.mark.parametrize(
    "level, search, expected",
    [
        ("ALL", None, 6),
        ("ERROR", None, 3),  # error line plus its traceback
        ("WARNING", None, 1),
        ("ALL", "pcomms", 1),
        ("ALL", "DP-A", 1),  # matches the source, case insensitive
        ("DEBUG", "nothing like this", 0),
    ],
)
def test_filter_log_lines(level, search, expected):
    assert len(filter_log_lines(parse_log_lines(LOG), level, search)) == expected


def test_read_log_tail_reads_only_the_end(tmp_path):
    logfile = tmp_path / "log.log"
    logfile.write_text("".join(f"line {i}\n" for i in range(10_000)))

    assert read_log_tail(logfile, max_lines=3) == ["line 9997", "line 9998", "line 9999"]

    # with a small byte window the cut off first line is dropped
    tail = read_log_tail(logfile, max_lines=0, max_bytes=100)
    assert tail[-1] == "line 9999"
    assert all(t.startswith("line ") and len(t) == 9 for t in tail)


def test_render_log_line_aligns_columns():
    entries = parse_log_lines(LOG)
    first = render_log_line(entries[0])
    continuation = render_log_line(entries[2])

    prefix_len = first.children.index("Opening")
    assert prefix_len == 37, "Column width must match the hanging indent in style.css"
    assert continuation.children.startswith(" " * 37 + "Traceback")
    assert "ERROR" in continuation.className
