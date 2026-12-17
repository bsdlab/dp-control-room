import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dareplane_utils.module_handling.communication import SocketCommunicator
from dareplane_utils.module_handling.launcher import (
    ExeLauncher,
    PythonLauncher,
    Launcher,
)
from dareplane_utils.module_handling.module_connection import ModuleConnection

from control_room.utils.logging import logger

# infrastructure pcomms reported by every module, but not meant to be
# triggered manually from the GUI
GUI_HIDDEN_PCOMMS = frozenset({"GET_PCOMMS", "UP"})


class NoopLauncher(Launcher):
    process: None = None  # TODO this should be part of the Launcher ABC (or use protocols all together), additionaly the NoopLauncher should be intergrated with the dareplane_utils for backwards compatibility

    def launch(self, relaunch: bool = False, **kwargs):
        pass

    def terminate(self):
        pass


@dataclass
class ControlRoomModuleConnection(ModuleConnection):
    """ModuleConection subclass that adds dp-specific functions such as getting pcomms."""

    pcomms: list[str] = field(default_factory=list)
    pcomms_defaults: dict | None = None  # PCOMMS stemming from the config

    # time of the last `UP` acknowledgement, set by the CallbackBroker which
    # reads from the same socket as `is_up`
    last_up_ack: float = 0.0

    @property
    def gui_pcomms(self) -> list[str]:
        """Pcomms which should be exposed as buttons in the GUI.

        `GET_PCOMMS` and `UP` are part of every module's primary command set,
        but they are infrastructure commands used by the control room itself
        and are therefore not shown to the user.
        """
        return [pc for pc in self.pcomms if pc not in GUI_HIDDEN_PCOMMS]

    def get_pcommands(self) -> None:
        """Populate `self.pcomms`.

        PCOMMS defined in the config (`[modules.<name>.pcomms]`) take
        precedence. This allows modules which do not implement `GET_PCOMMS`
        (e.g. compiled `kind='exe'` modules) to expose their commands in the
        GUI. Only if no PCOMMS are configured, the module server is queried.
        """
        if self.pcomms_defaults:
            self.pcomms = list(self.pcomms_defaults.keys())
            return

        try:
            if not self.communicator:
                logger.warning(
                    f"Cannot get pcomms for {self.name} because it has no communicator"
                )
                return
            self.communicator.send(b"GET_PCOMMS;")
            time.sleep(0.1)
            msg = self.communicator.receive(2048 * 8)
            decoded = msg.decode().strip()
            if decoded:
                self.pcomms = decoded.split("|")
        except TimeoutError:
            logger.warning(f"Timeout while getting pcomms for {self.name}")
        except UnicodeDecodeError:
            logger.error(f"Failed to decode pcomms response for {self.name}")
        except Exception as e:
            logger.error(f"Failed to get pcomms for {self.name}: {e}")

    def is_up(self, timeout_s: float = 0.1) -> bool:
        """
        Check whether the module's server is responsive.

        Sends the `UP` command and waits for the module's `1` acknowledgement.
        The reply is not read here directly: while the CallbackBroker is running
        it reads from the same socket, so the acknowledgement is recorded by the
        broker via `last_up_ack`. If no broker is running, the reply is read
        from the socket instead. A missing acknowledgement within `timeout_s`
        is interpreted as the module being down.

        Parameters
        ----------
        timeout_s : float
            Time to wait for the acknowledgement before considering the module down.

        Returns
        -------
        bool
            True if the module acknowledged the `UP` command.
        """
        if not self.communicator:
            return False

        try:
            sent_at = time.time()
            self.send_message(b"UP")

            deadline = sent_at + timeout_s
            while time.time() < deadline:
                if self.last_up_ack >= sent_at:
                    return True

                # no broker consuming the socket -> read the reply ourselves
                try:
                    if b"1" in self.communicator.receive(16):
                        return True
                except Exception:
                    pass

                time.sleep(0.005)

            return False
        except Exception as e:
            logger.debug(f"Module {self.name} did not respond to UP: {e}")
            return False

    def __post_init__(self):
        # Populate the pcommands with what we get from the server
        self.get_pcommands()


# Needed for connections which are not managing any processes but are network conncetions only
@dataclass
class ControlRoomModuleConnectionConnectOnly(ControlRoomModuleConnection):
    def get_pcommands(self):
        self.pcomms = list((self.pcomms_defaults or {}).keys())

    def is_up(self, timeout_s: float = 2):
        return True


# Value of the `type` key which marks a module as spawn only
SPAWN_ONLY_TYPE = "spawn_only"


@dataclass
class ControlRoomModuleSpawnOnly(ControlRoomModuleConnection):
    """Module whose process is only spawned and terminated with the control room.

    No connection is created for these modules. They therefore expose no
    pcomms, and their up state is derived from the process itself instead of
    the `UP` command.
    """

    def get_pcommands(self) -> None:
        self.pcomms = []

    def is_up(self, timeout_s: float = 0.1) -> bool:
        process = getattr(self.launcher, "process", None)
        return process is not None and process.poll() is None


def _resolve_cfg_path(path_value: str, cfg_file: Path) -> Path:
    path = Path(path_value).expanduser()
    if path.is_absolute():
        return path.resolve()

    cfg_relative = (cfg_file.parent / path).resolve()
    if cfg_relative.exists():
        return cfg_relative

    cwd_relative = (Path.cwd() / path).resolve()
    if cwd_relative.exists():
        return cwd_relative

    raise FileNotFoundError(
        f"Cannot resolve path '{path_value}' in config file '{cfg_file}'. "
    )


def _get_required_field(dict, key) -> Any:
    if key not in dict:
        raise KeyError(f"Missing required key '{key}' in {dict}")
    return dict[key]


def initialize_modules(
    cfg: dict[str, Any], cfg_file: Path
) -> list[ControlRoomModuleConnection]:
    connections: list[ControlRoomModuleConnection] = []

    modules_cfg = cfg.get("modules", {})
    if not isinstance(modules_cfg, dict):
        raise TypeError("Config key 'modules' must be a table/object")

    modules_root = modules_cfg.get("modules_root", None)
    modules = [m for m in modules_cfg.items() if isinstance(m[1], dict)]  # type: ignore

    for module_key, module_cfg in modules:
        module_kind = _get_required_field(module_cfg, "kind").strip().lower()
        name = module_key  # for now always keep this equal to the key -> potentially allow for an overwrite later after checking that there is not interference with callbacks

        # Only `spawn_only` has a meaning for `type`. Other values are ignored,
        # as legacy configs used `type` as free form meta information.
        module_type = str(module_cfg.get("type", "")).strip().lower()
        spawn_only = module_type == SPAWN_ONLY_TYPE
        if spawn_only and module_kind == "conn_only":
            raise ValueError(
                f"modules.{module_key} cannot be both a connection only module "
                f"and of type='{SPAWN_ONLY_TYPE}'."
            )

        if module_kind == "python":
            entry_point = str(module_cfg.get("custom_entry_point", "api.server"))

            if "cwd" in module_cfg:
                cwd = _resolve_cfg_path(str(module_cfg["cwd"]), cfg_file)
            elif modules_root:
                cwd = _resolve_cfg_path(
                    str(Path(str(modules_root)) / module_key), cfg_file
                )
            else:
                raise KeyError(
                    f"Missing 'cwd' for modules.{module_key}. "
                    "Either set module-specific 'cwd' or global 'modules.modules_root'."
                )

            launch_kwargs = dict(module_cfg.get("kwargs", {}))
            for k in ["ip", "port"]:
                if k in module_cfg.keys():
                    launch_kwargs[k] = module_cfg[k]

            launcher = PythonLauncher(
                entry_point=entry_point,
                cwd=cwd,
                executable=str(module_cfg.get("python_executable", sys.executable)),
                args=list(module_cfg.get("args", [])),
                kwargs=launch_kwargs,
            )
        elif module_kind == "exe":
            exe_path = _resolve_cfg_path(
                _get_required_field(module_cfg, "path"), cfg_file
            )
            exe_cwd = (
                _resolve_cfg_path(str(module_cfg["cwd"]), cfg_file)
                if "cwd" in module_cfg
                else None
            )

            launcher = ExeLauncher(
                exe_path=exe_path,
                args=list(module_cfg.get("args", [])),
                cwd=exe_cwd,
            )
        elif module_kind == "conn_only":
            logger.debug(
                f"{name} is a connection only module. Not lauching any process."
            )
            launcher: Launcher = NoopLauncher()
        else:
            raise ValueError(
                f"Unsupported kind '{module_kind}' for modules.{module_key}. "
                "Supported kinds: 'python', 'exe'."
            )

        # For simplicity and backwards compatibility, we assume that a socket
        # connection should be created when a module is configured with an
        # ip and port.
        conn_ip = module_cfg.get("ip", None)
        conn_port = module_cfg.get("port", None)
        if spawn_only:
            if conn_ip is not None or conn_port is not None:
                logger.warning(
                    f"modules.{module_key} is of type='{SPAWN_ONLY_TYPE}', no "
                    "connection is created and 'ip'/'port' are not used to connect."
                )
            communicator = None
        elif conn_ip is not None and conn_port is not None:
            connection_cfg = module_cfg
            ip = str(conn_ip)
            port = int(conn_port)
            retry_after_s = float(connection_cfg.get("retry_after_s", 1.0))
            max_connect_retries = int(connection_cfg.get("max_connect_retries", 3))
            communicator = SocketCommunicator(
                ip=ip,
                port=port,
                name=name,
                retry_after_s=retry_after_s,
                max_connect_retries=max_connect_retries,
                logger=logger,
            )
        elif (conn_ip is None and conn_port is not None) or (
            conn_ip is not None and conn_port is None
        ):
            raise ValueError(
                f"If either 'ip' or 'port' is set, both must be set. Got {conn_ip=}, {conn_port=}."
            )
        else:
            raise ValueError(
                f"Unsupported connection type for modules.{module_key}. "
                "Currently only 'socket' connection is supported: set 'ip' and "
                f"'port', or set type='{SPAWN_ONLY_TYPE}' to only manage the "
                "process lifetime without a connection."
            )

        cfg_pcomms = module_cfg.get("pcomms", None)
        # to use default values is provided in the config

        if spawn_only:
            connection = ControlRoomModuleSpawnOnly(
                name=name,
                launcher=launcher,
                communicator=None,
                pcomms_defaults=cfg_pcomms,
            )

        elif module_kind == "conn_only":
            connection = ControlRoomModuleConnectionConnectOnly(
                name=name,
                launcher=launcher,
                communicator=communicator,
                pcomms_defaults=cfg_pcomms,
            )

        else:
            connection = ControlRoomModuleConnection(
                name=name,
                launcher=launcher,
                communicator=communicator,
                pcomms_defaults=cfg_pcomms,
            )

        connections.append(connection)

    return connections


if __name__ == "__main__":
    pass
