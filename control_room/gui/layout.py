import json
from pathlib import Path

from dash import dcc, html

from control_room.callbacks import is_ao_module
from control_room.utils.logserver import logfile as log_file_path
from control_room.utils.modules import ControlRoomModuleConnection

LOG_LEVEL_OPTIONS = [
    {"label": "All", "value": "ALL"},
    {"label": "Debug", "value": "DEBUG"},
    {"label": "Info", "value": "INFO"},
    {"label": "Warning", "value": "WARNING"},
    {"label": "Error", "value": "ERROR"},
]

LSL_TABLE_COLUMNS = ["Stream", "Type", "Channels", "Rate (Hz)", "Format", "Host"]

# Map launcher classes to the labels shown in the module details dropdown.
# Matched by name, so this module does not need to import all launchers.
_LAUNCHER_KIND_LABELS = {
    "PythonLauncher": "python",
    "ExeLauncher": "exe",
    "NoopLauncher": "connection only",
}


def get_layout(
    modules: list[ControlRoomModuleConnection],
    macros: dict | None,
    cfg_path: str | Path | None = None,
) -> html.Div:
    """
    Generate the layout for the control room application.

    The page consists of a top bar with the module status (details in a
    dropdown), the log and the LSL streams on the left, and the macros and
    module commands on the right.

    Parameters
    ----------
    modules : list[ControlRoomModuleConnection]
        A list of ControlRoomModuleConnection objects representing the modules to be included
        in the application.
    macros : dict | None
        A dictionary containing macro definitions to be used in the application.
        If None, no macros are used.
    cfg_path : str | Path | None
        Path of the loaded config file, shown in the top bar if given.

    Returns
    -------
    html.Div
        A Dash HTML Div containing the entire layout of the control room application.
    """
    logfile = log_file_path.stem + log_file_path.suffix

    command_tiles = [] if macros is None else [create_macro_tile(macros)]
    command_tiles.append(create_module_commands_section(modules))

    return html.Div(
        id="control_room_app",
        children=[
            create_top_bar(modules, cfg_path),
            html.Div(
                id="control_room_body",
                className="cr_body",
                children=[
                    html.Div(
                        id="lsl_and_log_div",
                        className="cr_column",
                        children=[
                            get_log_stream_tile(logfile),
                            get_lsl_streams_tile(),
                        ],
                    ),
                    html.Div(
                        id="module_tile_div",
                        className="cr_column",
                        children=command_tiles,
                    ),
                    # A timer for the log reading, the lsl fetch and the module status
                    dcc.Interval(id="interval_3s", interval=3 * 1000, n_intervals=0),
                    # what was last sent to this browser tab, to skip unchanged refreshes
                    dcc.Store(id="log_signature"),
                    dcc.Store(id="lsl_signature"),
                ],
            ),
            html.Div(id="last_pcomm_sent_div", className="hidden_div"),
            html.Div(id="last_macro_sent_div", className="hidden_div"),
        ],
    )


def get_module_kind(module: ControlRoomModuleConnection) -> str:
    """Label describing how a module is launched."""
    launcher_name = type(getattr(module, "launcher", None)).__name__
    return _LAUNCHER_KIND_LABELS.get(launcher_name, launcher_name)


def get_module_address(module: ControlRoomModuleConnection) -> str:
    """Label describing how the control room is connected to a module."""
    communicator = getattr(module, "communicator", None)
    if communicator is None:
        return "no connection"
    ip = getattr(communicator, "ip", None)
    port = getattr(communicator, "port", None)
    if ip is not None and port is not None:
        return f"{ip}:{port}"
    return type(communicator).__name__


def create_top_bar(
    modules: list[ControlRoomModuleConnection], cfg_path: str | Path | None
) -> html.Header:
    """Top bar with the title, the config file and the module status dropdown."""
    cfg_chip = (
        [html.Span(str(cfg_path), id="cfg_path_chip", className="chip mono")]
        if cfg_path is not None
        else []
    )

    return html.Header(
        id="header_row",
        children=[
            html.Div(
                className="brand",
                children=[
                    html.Img(
                        src="assets/images/connection-box-chart-svgrepo-com.svg",
                        id="control_room_icon",
                        className="header_icon",
                        alt="",
                    ),
                    html.Div(
                        id="control_room_title",
                        children=[
                            html.Span("Dareplane", className="brand_name"),
                            html.Span(" Control Room", className="brand_suffix"),
                        ],
                    ),
                ],
            ),
            *cfg_chip,
            html.Div(className="spacer"),
            create_module_status(modules),
        ],
    )


def create_module_status(modules: list[ControlRoomModuleConnection]) -> html.Div:
    """
    Summary button showing how many modules are up, with the details of each
    module in a dropdown that opens on click.
    """
    return html.Div(
        id="module_status",
        children=[
            html.Button(
                id="module_status_button",
                className="status_button",
                n_clicks=0,
                **{"aria-haspopup": "true"},
                children=[
                    html.Span(id="module_status_dot", className="status_dot"),
                    html.Span(
                        f"0 of {len(modules)} modules up", id="module_status_summary"
                    ),
                    html.Span(className="chevron", **{"aria-hidden": "true"}),
                ],
            ),
            html.Div(
                id="module_status_dropdown",
                className="module_dropdown",
                role="dialog",
                **{"aria-label": "Module details"},
                children=[
                    html.Div(
                        className="dropdown_header",
                        children=[
                            html.Span("Modules", className="dropdown_title"),
                            html.Div(className="spacer"),
                            html.Button(
                                "×",
                                id="module_status_close",
                                className="icon_button",
                                n_clicks=0,
                                **{"aria-label": "Close module details"},
                            ),
                        ],
                    ),
                    *[create_module_server_info(m) for m in modules],
                ],
            ),
        ],
    )


def create_module_server_info(module: ControlRoomModuleConnection) -> html.Div:
    """One row in the module details dropdown."""
    return html.Div(
        className="module_row",
        children=[
            html.Span(id=f"{module.name}_check_box", className="status_dot"),
            html.Div(
                className="module_row_text",
                children=[
                    html.Div(module.name, className="module_row_name"),
                    html.Div(get_module_address(module), className="module_row_addr mono"),
                ],
            ),
            html.Span(get_module_kind(module), className="badge"),
            html.Span(
                "Down", id=f"{module.name}_status_text", className="module_row_status"
            ),
        ],
    )


def create_macro_tile(macros: dict) -> html.Section:
    """
    Create a tile containing a button and a JSON payload input for each macro.

    Parameters
    ----------
    macros : dict
        A dictionary containing macro definitions. Each key-value pair in the dictionary
        represents a macro, where the key is the macro name and the value is a dictionary
        containing macro-specific configurations.

    Returns
    -------
    html.Section
        A Dash HTML Section containing a tile with a row for each macro.
    """
    return html.Section(
        id="macros_div",
        className="tile",
        children=[
            html.Div(
                className="tile_header",
                children=[
                    html.H2("Macros"),
                    html.P(
                        "Run a sequence of commands across modules",
                        className="tile_subtitle",
                    ),
                ],
            ),
            *[get_macro_button_input_pair(mc) for k, mc in macros.items() if k != "globals"],
        ],
    )


def get_macro_button_input_pair(mc: dict) -> html.Div:
    """
    Create a macro button and input pair for a given macro configuration.

    The button is labeled with the macro's name, and the input field is
    pre-filled with the default JSON value if provided in the macro
    configuration. The commands of the macro are shown as small chips.

    Parameters
    ----------
    mc : dict
        A dictionary containing the macro configuration with at least a
        `name`, and optionally `description`, `default_json` and `cmds`.

    Returns
    -------
    html.Div
        A Dash HTML Div containing the macro button, its details and its input.
    """
    default_input = ""
    if "default_json" in mc.keys():
        default_input = json.dumps(mc["default_json"])

    steps = [
        html.Span(f"{cmd[0]} → {cmd[1]}", className="step_chip mono")
        for cmd in mc.get("cmds", {}).values()
        if isinstance(cmd, (list, tuple)) and len(cmd) >= 2
    ]

    return html.Div(
        id=f"{mc['name']}|button_input_div",
        className="macro_row",
        children=[
            html.Div(
                className="macro_row_top",
                children=[
                    html.Button(
                        f"{mc['name']}",
                        id=f"{mc['name']}|button",
                        className="macro_button",
                        n_clicks=0,
                    ),
                    html.Div(
                        className="macro_details",
                        children=[
                            html.Span(mc.get("description", ""), className="macro_description"),
                            *steps,
                        ],
                    ),
                ],
            ),
            dcc.Textarea(
                id=f"{mc['name']}|input",
                value=default_input,
                placeholder='{"key": "value"}',
                title=f"Payload for {mc['name']}",
            ),
        ],
    )


def get_log_stream_tile(logfile_name: str) -> html.Section:
    """
    Create the tile showing the last lines of the log file, with filters
    for the log level and a free text search
    """
    return html.Section(
        id="log_stream_tile",
        className="tile",
        children=[
            html.Div(
                id="log_stream_tile_header",
                className="tile_header tile_header_row",
                children=[
                    html.H2("Log"),
                    html.Span(logfile_name, id="logfile_title", className="tile_meta mono"),
                    html.Div(className="spacer"),
                    dcc.RadioItems(
                        id="log_level_filter",
                        options=LOG_LEVEL_OPTIONS,
                        value="ALL",
                        inline=True,
                        className="chip_group",
                        labelClassName="chip_option",
                        inputClassName="chip_input",
                    ),
                    html.Label(
                        [
                            html.Span("Filter log lines", className="visually_hidden"),
                            dcc.Input(
                                id="log_search",
                                type="search",
                                placeholder="Filter…",
                                debounce=0.3,
                                className="search_input",
                            ),
                        ]
                    ),
                ],
            ),
            html.Div(id="logfile_data", className="mono"),
        ],
    )


def get_lsl_streams_tile() -> html.Section:
    """
    Create the tile showing the LSL streams available on the network
    """
    return html.Section(
        id="lsl_stream_tile",
        className="tile",
        children=[
            html.Div(
                id="lsl_tile_header",
                className="tile_header tile_header_row",
                children=[
                    html.H2("LSL streams", id="lsl_streams_title"),
                    html.Span(
                        "searching…", id="lsl_streams_count", className="tile_meta"
                    ),
                ],
            ),
            html.Div(
                className="table_scroll",
                children=html.Table(
                    id="lsl_streams_table",
                    className="data_table",
                    children=[
                        html.Thead(
                            html.Tr([html.Th(c, scope="col") for c in LSL_TABLE_COLUMNS])
                        ),
                        html.Tbody(id="lsl_streams_list"),
                    ],
                ),
            ),
        ],
    )


def create_module_commands_section(
    modules: list[ControlRoomModuleConnection],
) -> html.Section:
    """Section with one tile per module that can receive commands."""
    tiles = [
        get_module_tile_layout(mod)
        for mod in modules
        # modules without a connection can never receive commands, they are
        # only listed in the module details dropdown
        if mod.communicator is not None or mod.gui_pcomms
    ]
    return html.Section(
        id="module_commands",
        children=[
            html.H2("Module commands", className="section_title"),
            html.Div(className="module_grid", children=tiles),
        ],
    )


def get_module_tile_layout(module: ControlRoomModuleConnection) -> html.Article:
    """
    Create the tile showing the individual modules
    """
    pcomm_rows = [
        get_pcomm_button_input_pair(pc, module.name, module) for pc in module.gui_pcomms
    ]
    if not pcomm_rows:
        pcomm_rows = [
            html.P(
                "No commands available. Commands appear once the module reports them.",
                className="module_note",
            )
        ]

    return html.Article(
        id=f"{module.name}_tile",
        className="module_tile tile",
        children=[
            html.Div(
                className="module_tile_header",
                children=[
                    html.Span(id=f"{module.name}_tile_dot", className="status_dot"),
                    html.Div(module.name, className="module_name"),
                ],
            ),
            *pcomm_rows,
        ],
    )


def get_pcomm_button_input_pair(
    pcomm_name: str, mod_name: str, conn: ControlRoomModuleConnection
) -> html.Div:
    """
    Create pairs of buttons and inputs for each pcommand
    """
    defaults = ""
    if is_ao_module(mod_name) and conn.pcomms_defaults:
        defaults = conn.pcomms_defaults.get(pcomm_name, "")

    return html.Div(
        id=f"{mod_name}|{pcomm_name}|button_input_div",
        className="pcomm_button_input_row",
        children=[
            html.Button(
                f"{pcomm_name}",
                id=f"{mod_name}|{pcomm_name}|button",
                className="pcomm_button mono",
                n_clicks=0,
            ),
            dcc.Textarea(
                id=f"{mod_name}|{pcomm_name}|input",
                value=defaults,
                placeholder='{"key": "value"}',
                title=f"Payload for {pcomm_name} of {mod_name}",
            ),
        ],
    )
