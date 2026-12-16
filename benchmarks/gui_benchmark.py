"""
Benchmark the server side of the control room GUI.

Runs the Dash app in-process with Flask's test client (no sockets, no
browser) using fake modules, fake LSL streams and a synthetic log file, and
measures:

- the size of the layout and the number of components in it
- the time and response size of every callback fired by the 3 s interval
- how long a log update takes when resolving LSL streams is slow

The version of control_room that is measured is whatever is importable, so
an older version can be compared by putting it first on the PYTHONPATH:

    python benchmarks/gui_benchmark.py --label new
    PYTHONPATH=/path/to/old/checkout python benchmarks/gui_benchmark.py --label old

Use `--out results.json` to keep the results apart from anything the app
prints.

Browser side rendering is not measured. The component counts are a proxy
for the DOM work a refresh causes.
"""

import argparse
import inspect
import json
import os
import statistics
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pylsl

from control_room.gui.app import build_app
from control_room.utils.modules import ControlRoomModuleConnection, NoopLauncher

MACROS = {
    "start_streaming": {
        "name": "START_STREAMING",
        "description": "start streaming",
        "default_json": {"stream_name": "mockup_stream", "date_root": "../"},
        "cmds": {"com1": ["dp-module-0", "START", "stream_name=stream_name"]},
    },
    "stop_streaming": {
        "name": "STOP_STREAMING",
        "description": "stop streaming",
        "cmds": {"com1": ["dp-module-0", "STOP"]},
    },
}


@dataclass
class FakeModule(ControlRoomModuleConnection):
    """A module connection which needs no process and no socket."""

    up: bool = True

    def get_pcommands(self) -> None:
        self.pcomms = ["START", "STOP", "SET_PARAMS", "GET_PCOMMS", "UP"]

    def is_up(self, timeout_s: float = 0.1) -> bool:
        return self.up


class FakeStreamInfo:
    def __init__(self, i: int):
        self._i = i

    def name(self):
        return f"mockup_stream_{self._i}"

    def type(self):
        return "EEG"

    def channel_count(self):
        return 32

    def nominal_srate(self):
        return 500.0

    def channel_format(self):
        return 1  # float32

    def hostname(self):
        return "lab-pc"


def make_modules(n: int) -> list[ControlRoomModuleConnection]:
    mods = []
    for i in range(n):
        m = FakeModule(
            name=f"dp-module-{i}",
            launcher=NoopLauncher(),
            communicator=SimpleNamespace(
                ip="127.0.0.1", port=8080 + i, disconnect=lambda: None
            ),
            up=(i % 4 != 3),
        )
        mods.append(m)
    return mods


def write_log(path: Path, n_lines: int) -> int:
    levels = ["DEBUG", "DEBUG", "INFO", "DEBUG", "WARNING", "DEBUG", "INFO", "ERROR"]
    with open(path, "w") as f:
        for i in range(n_lines):
            lvl = levels[i % len(levels)]
            f.write(
                f"2026-12-16 15:02:{i % 60:02d},{i % 1000:03d} - control_room - {lvl}"
                f" - Sending msg='START' to dp-module-{i % 4}@127.0.0.1:{8080 + i % 4}"
                f" (line {i})\n"
            )
    return path.stat().st_size


def count_components(obj) -> int:
    if isinstance(obj, dict):
        own = 1 if "type" in obj and "namespace" in obj else 0
        return own + sum(count_components(v) for v in obj.values())
    if isinstance(obj, list):
        return sum(count_components(v) for v in obj)
    return 0


def parse_outputs(key: str):
    parts = key[2:-2].split("...") if key.startswith("..") else [key]
    outs = [dict(zip(("id", "property"), p.rsplit(".", 1))) for p in parts]
    return outs if key.startswith("..") else outs[0]


def input_value(dep: dict):
    if dep["property"] == "n_intervals":
        return 1
    if dep["id"] == "log_level_filter":
        return "ALL"
    return None


def interval_callbacks(app) -> dict:
    cbs = {}
    for key, cb in app.callback_map.items():
        ids = [d["id"] for d in cb["inputs"]]
        if "interval_3s" in ids:
            cbs[key] = cb
    return cbs


def call(client, key: str, cb: dict, state_values: dict | None = None):
    state_values = state_values or {}
    payload = {
        "output": key,
        "outputs": parse_outputs(key),
        "inputs": [dict(d, value=input_value(d)) for d in cb["inputs"]],
        "state": [
            dict(d, value=state_values.get((d["id"], d["property"])))
            for d in cb.get("state", [])
        ],
        "changedPropIds": ["interval_3s.n_intervals"],
    }
    t0 = time.perf_counter()
    resp = client.post("/_dash-update-component", json=payload)
    dt = time.perf_counter() - t0
    assert resp.status_code in (200, 204), (resp.status_code, resp.data[:500])
    return dt, resp.data


def short_name(key: str) -> str:
    if "logfile_data" in key and "lsl_streams_list" in key:
        return "stats (log + lsl + status)"
    if "logfile_data" in key:
        return "log"
    if "lsl_streams_list" in key:
        return "lsl"
    if "module_status_summary" in key:
        return "module status"
    return key[:40]


def run(n_modules: int, log_lines: int, n_streams: int, repeats: int, lsl_delay: float):
    def fake_resolve(*args, **kwargs):
        if lsl_delay:
            time.sleep(lsl_delay)
        return [FakeStreamInfo(i) for i in range(n_streams)]

    pylsl.resolve_streams = fake_resolve

    log_bytes = write_log(Path("dareplane_cr_all.log"), log_lines)
    modules = make_modules(n_modules)

    kwargs = {}
    if "cfg_path" in inspect.signature(build_app).parameters:
        kwargs["cfg_path"] = "configs/example_cfg.toml"

    t0 = time.perf_counter()
    app = build_app(modules, macros=MACROS, **kwargs)
    build_s = time.perf_counter() - t0

    client = app.server.test_client()
    t0 = time.perf_counter()
    layout_resp = client.get("/_dash-layout")
    layout_s = time.perf_counter() - t0
    layout = json.loads(layout_resp.data)

    result = {
        "modules": n_modules,
        "log_lines": log_lines,
        "log_mb": round(log_bytes / 1e6, 2),
        "lsl_delay_s": lsl_delay,
        "build_app_ms": round(build_s * 1e3, 1),
        "layout_ms": round(layout_s * 1e3, 1),
        "layout_kb": round(len(layout_resp.data) / 1e3, 1),
        "layout_components": count_components(layout),
        "callbacks": {},
    }

    for key, cb in interval_callbacks(app).items():
        # "changed": a refresh which has to send new content
        times = []
        for _ in range(repeats):
            dt, data = call(client, key, cb)
            times.append(dt)
        comps = count_components(json.loads(data)) if data else 0

        # "idle": nothing changed since the last refresh of this tab. Outputs
        # which are also read as State are fed back, as the browser would.
        returned = json.loads(data).get("response", {}) if data else {}
        state_values = {
            (cid, prop): val
            for cid, props in returned.items()
            for prop, val in props.items()
        }
        idle_times = []
        for _ in range(repeats):
            dt, idle_data = call(client, key, cb, state_values)
            idle_times.append(dt)

        result["callbacks"][short_name(key)] = {
            "median_ms": round(statistics.median(times) * 1e3, 2),
            "response_kb": round(len(data) / 1e3, 1),
            "components": comps,
            "idle_median_ms": round(statistics.median(idle_times) * 1e3, 2),
            "idle_response_kb": round(len(idle_data) / 1e3, 1),
        }

    result["tick_total_ms"] = round(
        sum(c["median_ms"] for c in result["callbacks"].values()), 2
    )
    result["tick_total_kb"] = round(
        sum(c["response_kb"] for c in result["callbacks"].values()), 1
    )
    log_cb = next(
        c for n, c in result["callbacks"].items() if n.startswith(("log", "stats"))
    )
    result["log_refresh_ms"] = log_cb["median_ms"]
    result["idle_tick_kb"] = round(
        sum(c["idle_response_kb"] for c in result["callbacks"].values()), 1
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--label", default="")
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument("--out", type=Path, help="write the results to this file")
    args = parser.parse_args()

    import control_room

    scenarios = [
        dict(n_modules=4, log_lines=2_000, n_streams=3, lsl_delay=0.0),
        dict(n_modules=4, log_lines=200_000, n_streams=3, lsl_delay=0.0),
        dict(n_modules=12, log_lines=2_000, n_streams=10, lsl_delay=0.0),
        # resolve_streams waits ~1 s by default, which is emulated here
        dict(n_modules=4, log_lines=2_000, n_streams=3, lsl_delay=1.0),
    ]

    with tempfile.TemporaryDirectory() as tmp:
        cwd = os.getcwd()
        os.chdir(tmp)  # the log file is looked up relative to the cwd
        try:
            results = []
            for sc in scenarios:
                reps = 3 if sc["lsl_delay"] else args.repeats
                results.append(run(repeats=reps, **sc))
        finally:
            os.chdir(cwd)

    report = json.dumps(
        {
            "label": args.label,
            "control_room": str(Path(control_room.__file__).parent),
            "results": results,
        },
        indent=2,
    )
    if args.out:
        args.out.write_text(report)
    else:
        print(report)


if __name__ == "__main__":
    main()
