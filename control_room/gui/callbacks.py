import ast
import json
import re
from pathlib import Path
from time import sleep

import pylsl
try:
    from pylsl.lib import fmt2string
except ImportError:  # pragma: no cover - older pylsl versions
    from pylsl.pylsl import fmt2string
from dash import Dash, ctx, html, no_update
from dash.dependencies import Input, Output, State

from control_room.utils.logging import logger
from control_room.utils.logserver import logfile as log_file_path
from control_room.utils.modules import ControlRoomModuleConnection


def is_ao_module(module_name: str) -> bool:
    """
    Helper function for as long as there is a special treatment for the AO modules
    ie. until the TCP servers are built properly.

    Have a separate function as this logic might be extended
    """

    return "dp-ao-comm" in module_name


class PayloadError(KeyError):
    pass


def get_module_endpoint(module: ControlRoomModuleConnection) -> str:
    """Format a stable module endpoint string for logs."""

    communicator = getattr(module, "communicator", None)
    ip = getattr(communicator, "ip", "?")
    port = getattr(communicator, "port", "?")
    return f"{module.name}@{ip}:{port}"


def add_callbacks(
    app: Dash, modules: list[ControlRoomModuleConnection], macros: dict | None = None
) -> Dash:
    """Add callbacks to a given app"""
    logfile = log_file_path

    # Periodic refreshes of the log content, lsl streams and module states.
    # Separate callbacks, so a slow LSL resolve does not delay the others.
    app = add_log_update(app, logfile)
    app = add_lsl_update(app)
    app = add_module_status_update(app, modules)
    app = add_module_dropdown_toggle(app)
    app = add_json_verification_cb(app, modules=modules, macros=macros)
    app = add_pcomm_sender(app, modules)

    if macros is not None:
        app = add_macros_sender(app, modules, macros)
        logger.debug("Added macros callback")
        # macro_buttons = {f"{mc['name']}":
        #                  Input(f"{mc['name']}|button", 'n_clicks')
        #                  for mc in macros.values()}

        # print(f"{macro_buttons=}")

    return app


def add_json_verification_cb(
    app: Dash, modules: list[ControlRoomModuleConnection], macros: dict | None
) -> Dash:
    """
    Add a callback to the Dash app to verify JSON strings in input fields.

    This function sets up a callback that checks whether the input values in specified
    input fields are valid JSON strings. It updates the class names of the input fields
    based on the validity of the JSON, which should result in a color change.

    Parameters
    ----------
    app : Dash
        The Dash application to which the callback will be added.
    modules : list[ControlRoomModuleConnection]
        A list of ControlRoomModuleConnection objects representing the modules to be included
        in the application.
    macros : dict | None
        A dictionary containing macro definitions to be used in the application.
        If None, no macros are used.

    Returns
    -------
    Dash
        The Dash application with the added callback.
    """
    model_input_ids = []
    for m in modules:
        for pcomm in m.gui_pcomms:
            model_input_ids.append(f"{m.name}|{pcomm}|input")

    if macros is not None:
        macros_input_ids = [
            f"{mc['name']}|input" for k, mc in macros.items() if k != "globals"
        ]
        all_ids = model_input_ids + macros_input_ids
    else:
        all_ids = model_input_ids

    outputs = [Output(op, "className") for op in all_ids]
    inputs = [Input(op, "value") for op in all_ids]
    states = [State(op, "className") for op in all_ids]

    @app.callback(output=outputs, inputs=inputs, state=states)
    def check_jsonifyable(*args):
        rets = [v for v in ctx.states.values()]  # states

        # Only check the triggering input
        inp_name = ctx.triggered[0]["prop_id"]
        inp = ctx.inputs.get(inp_name, None)

        if inp is None:
            return rets

        # get the index of the changing also in the output - only possible
        # as inputs and outputs are generated with the same order
        idxinp = list(ctx.inputs.keys()).index(inp_name)

        if inp is not None and inp != "":
            try:
                json.loads(str(inp))
                rets[idxinp] = "valid_json_input"
                # logger.debug(f"{inp=} is valid")
            # except Exception as e:
            # print(f">>>>> {e=}")
            except json.JSONDecodeError:
                rets[idxinp] = "invalid_json_input"
                # logger.debug(f"{inp=} is invalid")

        return rets

    return app


def add_macros_sender(
    app: Dash,
    modules: list[ControlRoomModuleConnection],
    macros: dict,
) -> Dash:
    """
    Add a callbacks to dynamically to macro sections on a Dash app.

    As macros are defined in the config file used to run the app, we do
    not know their names and dash elements a priori. This function loops
    over all macro sections and given their configs, add the appropriate
    callback to execute the macro commands.


    Parameters
    ----------
    app : Dash
        The Dash application to which the callback will be added.
    modules : list[ControlRoomModuleConnection]
        A list of ControlRoomModuleConnection objects representing the modules to be included
        in the application.
    macros : dict
        A dictionary containing macro definitions to be used in the application.

    Returns
    -------
    Dash
        The Dash application with the added callback.
    """
    modules_dict = {module.name: module for module in modules}
    macro_name_key_map = {v["name"]: k for k, v in macros.items() if k != "globals"}
    macro_buttons = {
        f"{mc['name']}": Input(f"{mc['name']}|button", "n_clicks")
        for k, mc in macros.items()
        if k != "globals"
    }

    globals = macros.get("globals", None)
    sleep_s = globals.get("sleep_s", None) if globals else None

    logger.debug(f"{macro_buttons=}")

    @app.callback(
        output=Output("last_macro_sent_div", "children"),
        inputs={"all_buttons": macro_buttons},
        state={
            "all_states": {
                f"{mc['name']}": State(f"{mc['name']}|input", "value")
                for k, mc in macros.items()
                if k != "globals"
            }
        },
    )
    def send_macro(all_buttons, all_states):
        logger.debug(f"Send macro activated: {all_buttons=}")
        button_id = ctx.triggered_id if not None else "No clicks yet"
        msgs = ""

        if ctx.triggered_id is not None:
            m_name, _ = button_id.split("|")
            mc = macros[macro_name_key_map[m_name]]
            if "delay_s" in mc.keys():
                sleep(mc["delay_s"])

            if all_states[m_name] != "":
                json_dict = ast.literal_eval(all_states[m_name])
                m_kwargs = evaluate_templates(json_dict)
            else:
                m_kwargs = {}

            logger.debug(f"Macro details: {m_name=}, {mc=}, {m_kwargs=}")

            for cmn, cm_list in mc["cmds"].items():
                if sleep_s:
                    logger.debug(f"Sleeping for {sleep_s=}")
                    sleep(sleep_s)

                module = modules_dict[cm_list[0]]

                msg = cm_list[1]

                json_payload = {}
                for mapping in cm_list[2:]:
                    k2, k1 = mapping.split("=")
                    if k1 not in m_kwargs.keys():
                        error_msg = f"Key '{k1}' not in provided payload"
                        logger.error(error_msg)
                        raise PayloadError(error_msg)

                    json_payload[k2] = m_kwargs[k1]

                if json_payload != {}:
                    payload_str = json.dumps(json_payload).replace("'", '"')

                    # TODO: Properly refactor the AO module that this extra
                    # handling is no longer needed!
                    if json_payload is not None and is_ao_module(module.name):
                        payload_str = make_ao_payload_from_json(payload_str)

                    msg = msg + "|" + payload_str

                logger.debug(f"Sending {msg=} to {get_module_endpoint(module)}")
                if ";" in msg:
                    logger.error(
                        f"Found a semi-colon in {msg=} - this is a reserved character please use characters other than `;`"
                    )
                if is_ao_module(module.name):
                    # keep the old message structure until the AO module
                    # is properly integrated
                    module.send_message(msg.encode())
                    msg = msg + ";"
                else:
                    msg = msg + ";"  # add semi-colon to separate commands
                    module.send_message(msg.encode())

                msgs += msg

        return msgs

    return app


def evaluate_templates(d: dict) -> dict:
    """
    If a dictionary contains $<some_name> templates in its values,
    replace them with the variable
    """
    for k, v in d.items():
        if isinstance(v, str):
            keys = re.findall(r"\$<([^>]*)>", v)

            for kk in keys:
                v = v.replace(f"$<{kk}>", str(d[kk]))

            d[k] = v

    return d


def add_pcomm_sender(app: Dash, modules: list[ControlRoomModuleConnection]) -> Dash:
    """
    Add a callback to the Dash app to send pcomm commands to modules.

    This function sets up a callback that sends pcomm commands to specified modules
    based on user interactions. It handles the evaluation of pcomm templates and
    sends the appropriate commands to the modules.

    Parameters
    ----------
    app : Dash
        The Dash application to which the callback will be added.
    modules : list[ControlRoomModuleConnection]
        A list of ControlRoomModuleConnection objects representing the modules to be included
        in the application.

    Returns
    -------
    Dash
        The Dash application with the added callback.
    """
    modules_dict = {module.name: module for module in modules}

    @app.callback(
        output=Output("last_pcomm_sent_div", "children"),
        inputs={
            "all_buttons": {
                f"{mconn.name}|{pcomm}": Input(
                    f"{mconn.name}|{pcomm}|button", "n_clicks"
                )
                for mconn in modules
                for pcomm in mconn.gui_pcomms
            }
        },
        state={
            "all_states": {
                f"{mconn.name}|{pcomm}": State(f"{mconn.name}|{pcomm}|input", "value")
                for mconn in modules
                for pcomm in mconn.gui_pcomms
            }
        },
    )
    def send_pcomm(all_buttons, all_states):
        button_id = (
            ctx.triggered_id if ctx.triggered_id is not None else "No clicks yet"
        )
        msg = ""

        if ctx.triggered_id is not None:
            logger.debug(f"Send pcomm activated: {all_buttons=}")
            try:
                mod_name, pcomm_name, _ = button_id.split("|")
            except ValueError:
                logger.error(f"Unexpected triggered button id format: {button_id!r}")
                return msg

            module = modules_dict[mod_name]
            msg = pcomm_name

            logger.debug("ctx triggered_id: " + str(ctx.triggered_id))
            logger.debug(f"mod_name: {mod_name}, pcomm_name: {pcomm_name}")
            logger.debug(f"module: {module}")
            logger.debug(f"messages to send: {msg=}")

            logger.debug(f"All states: {all_states=}")
            # TODO - think of a way to validate the string (potentially a different callback) which is triggered upon entering the text values # noqa
            json_payload = all_states[f"{mod_name}|{pcomm_name}"]
            logger.debug(f"module button {json_payload=}")

            if json_payload is not None and is_ao_module(module.name):
                json_payload = make_ao_payload_from_json(json_payload)
                # import pdb
                # pdb.set_trace()

            if json_payload:
                msg = msg + "|" + json_payload

            logger.debug(f"Sending {msg=} to {get_module_endpoint(module)}")
            module.send_message(msg.encode())

        return msg

    return app


# Number of log lines shown in the GUI and the amount of bytes read from the
# end of the log file to find them. Only the tail is read, so the cost of a
# refresh does not grow with the size of the log file.
LOG_TAIL_LINES = 100
LOG_TAIL_BYTES = 256 * 1024

LOG_LINE_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2} (?P<time>\d{2}:\d{2}:\d{2})(?:[,.]\d+)?"
    r" - (?P<source>.*?) - (?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL) - ?(?P<msg>.*)$"
)

LOG_LEVEL_CSS = {"CRITICAL": "ERROR"}


def read_log_tail(
    logfile: Path, max_lines: int = LOG_TAIL_LINES, max_bytes: int = LOG_TAIL_BYTES
) -> list[str]:
    """Read the last `max_lines` lines of a file without reading all of it."""
    with open(logfile, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        start = max(0, size - max_bytes)
        f.seek(start)
        data = f.read()

    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # the first line is most likely cut off

    return lines[-max_lines:] if max_lines else lines


def parse_log_lines(lines: list[str]) -> list[dict]:
    """
    Split log lines into time, level, source and message.

    Lines which do not match the log format (e.g. tracebacks) are kept as
    message only and inherit the level of the previous line.
    """
    parsed = []
    level = "DEBUG"
    for line in lines:
        m = LOG_LINE_PATTERN.match(line)
        if m:
            level = m.group("level")
            parsed.append(
                {
                    "time": m.group("time"),
                    "level": level,
                    "source": m.group("source"),
                    "msg": m.group("msg"),
                }
            )
        else:
            parsed.append({"time": "", "level": level, "source": "", "msg": line})
    return parsed


def filter_log_lines(entries: list[dict], level: str | None, search: str | None) -> list[dict]:
    """Keep entries matching the selected level and containing the search text."""
    if level and level != "ALL":
        accepted = {"ERROR", "CRITICAL"} if level == "ERROR" else {level}
        entries = [e for e in entries if e["level"] in accepted]

    if search:
        needle = search.lower()
        entries = [
            e
            for e in entries
            if needle in e["msg"].lower() or needle in e["source"].lower()
        ]

    return entries


# Width of the time, level and source columns of a rendered log line. Lines
# are single text components aligned by padding in a monospace font, which
# keeps the payload of a refresh small. Wrapped lines are indented to the
# message column via CSS (see .log_line).
LOG_SOURCE_WIDTH = 16


def render_log_line(entry: dict) -> html.Div:
    level = entry["level"]
    source = entry["source"]
    if len(source) > LOG_SOURCE_WIDTH:
        source = source[: LOG_SOURCE_WIDTH - 1] + "…"

    if entry["time"]:
        prefix = f"{entry['time']:<8}  {level:<7}  {source:<{LOG_SOURCE_WIDTH}}  "
    else:  # continuation line, e.g. of a traceback
        prefix = " " * (8 + 2 + 7 + 2 + LOG_SOURCE_WIDTH + 2)

    css_level = LOG_LEVEL_CSS.get(level, level)
    return html.Div(prefix + entry["msg"], className=f"log_line {css_level}")


def add_log_update(app: Dash, logfile: Path) -> Dash:
    """
    Refresh the log tile on every interval and whenever a filter changes.

    Nothing is sent to the browser if neither the log file nor the filters
    changed since the last refresh of that browser tab.
    """

    @app.callback(
        Output("logfile_data", "children"),
        Output("log_signature", "data"),
        Input("interval_3s", "n_intervals"),
        Input("log_level_filter", "value"),
        Input("log_search", "value"),
        State("log_signature", "data"),
    )
    def update_log(n, level, search, last_signature):
        if not logfile.exists():
            return html.Div(f"No logfile at {logfile}", className="log_line"), None

        try:
            stat = logfile.stat()
            signature = [stat.st_size, stat.st_mtime_ns, level, search]
            if signature == last_signature:
                return no_update, no_update

            filtered = (level and level != "ALL") or search
            # without filters only the lines which are shown need parsing
            lines = read_log_tail(logfile, max_lines=0 if filtered else LOG_TAIL_LINES)
        except OSError as e:
            msg = f"Cannot read {logfile}: {e}"
            return html.Div(msg, className="log_line ERROR"), None

        entries = filter_log_lines(parse_log_lines(lines), level, search)
        entries = entries[-LOG_TAIL_LINES:]
        if not entries:
            return html.Div("No matching log lines", className="log_line log_empty"), signature

        # newest first, the container uses `column-reverse` so the newest line
        # is shown at the bottom and the scroll position sticks to it
        return [render_log_line(e) for e in reversed(entries)], signature

    return app


def format_lsl_rate(srate: float) -> str:
    if not srate:
        return "irregular"
    return f"{srate:g}"


def format_lsl_channel_format(stream) -> str:
    try:
        return fmt2string[stream.channel_format()]
    except (IndexError, TypeError):
        return str(stream.channel_format())


def add_lsl_update(app: Dash) -> Dash:
    """Refresh the table of LSL streams which are visible on the network."""

    @app.callback(
        Output("lsl_streams_list", "children"),
        Output("lsl_streams_count", "children"),
        Output("lsl_signature", "data"),
        Input("interval_3s", "n_intervals"),
        State("lsl_signature", "data"),
    )
    def update_lsl(n, last_signature):
        streams = pylsl.resolve_streams()
        infos = sorted(
            [
                s.name(),
                s.type(),
                s.channel_count(),
                format_lsl_rate(s.nominal_srate()),
                format_lsl_channel_format(s),
                s.hostname(),
            ]
            for s in streams
        )
        # nothing to send if the same streams are still available
        if infos == last_signature:
            return no_update, no_update, no_update

        if not infos:
            empty = html.Tr(
                html.Td("No streams found", colSpan=6, className="table_empty")
            )
            return [empty], "none available · refreshed every 3 s", infos

        rows = [
            html.Tr(
                [
                    html.Th(name, scope="row"),
                    html.Td(stype),
                    html.Td(n_chan, className="num mono"),
                    html.Td(rate, className="num mono"),
                    html.Td(fmt, className="mono"),
                    html.Td(host),
                ]
            )
            for name, stype, n_chan, rate, fmt, host in infos
        ]
        return rows, f"{len(infos)} available · refreshed every 3 s", infos

    return app


def add_module_status_update(
    app: Dash, modules: list[ControlRoomModuleConnection]
) -> Dash:
    """Refresh the up state of all modules in the top bar, dropdown and tiles."""
    tile_names = [
        m.name for m in modules if m.communicator is not None or m.gui_pcomms
    ]

    outputs = [
        Output("module_status_summary", "children"),
        Output("module_status_dot", "className"),
    ]
    for m in modules:
        outputs.append(Output(f"{m.name}_check_box", "className"))
        outputs.append(Output(f"{m.name}_status_text", "children"))
    outputs += [Output(f"{name}_tile_dot", "className") for name in tile_names]

    @app.callback(outputs, Input("interval_3s", "n_intervals"))
    def update_module_status(n):
        # a module which does not reply to `UP` in time is considered down
        up = {m.name: m.is_up() for m in modules}
        n_up = sum(up.values())

        dot = {True: "status_dot up", False: "status_dot down"}
        summary_dot = (
            "status_dot up" if n_up == len(modules) else "status_dot partial"
        )
        if n_up == 0:
            summary_dot = "status_dot down"

        rets = [f"{n_up} of {len(modules)} modules up", summary_dot]
        for m in modules:
            rets.append(dot[up[m.name]])
            rets.append("Up" if up[m.name] else "Down")
        rets += [dot[up[name]] for name in tile_names]
        return rets

    return app


def add_module_dropdown_toggle(app: Dash) -> Dash:
    """Open and close the module details dropdown in the browser."""
    app.clientside_callback(
        """
        function(nOpen, nClose, dropdownClass) {
            const ctx = window.dash_clientside.callback_context;
            const trigger = ctx.triggered.length ? ctx.triggered[0].prop_id : "";
            const isOpen = (dropdownClass || "").includes("open");
            const open = trigger.startsWith("module_status_button") ? !isOpen : false;
            return [
                open ? "module_dropdown open" : "module_dropdown",
                open ? "status_button open" : "status_button",
            ];
        }
        """,
        Output("module_status_dropdown", "className"),
        Output("module_status_button", "className"),
        Input("module_status_button", "n_clicks"),
        Input("module_status_close", "n_clicks"),
        State("module_status_dropdown", "className"),
        prevent_initial_call=True,
    )
    return app


def make_ao_payload_from_json(json_payload: str | None) -> str | None:
    """Transform a json string to pipe separated list of values only"""

    if json_payload is None or json_payload == "":
        return None

    d = json.loads(json_payload)
    lstr = (
        str(list(d.values()))
        .replace("'", "")
        .replace(",", "|")
        .replace(" ", "")
        .replace("[", "")
        .replace("]", "")
    )

    # For the json to be valid, we need double backslashes, for AO however, it needs to be single
    lstr = lstr.replace("\\\\", "\\")

    return lstr
