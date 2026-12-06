"""ASUSFanControlEnhanced - Dynamic fan control for ASUS laptops."""

# ---------------------------------------------------------------------------
# Early console hide -- runs before heavy imports so the inherited console
# window is hidden within milliseconds of process start.  Only activates
# when tray mode is enabled and console_visible_on_start is false.
# ---------------------------------------------------------------------------
def _early_console_hide() -> None:
    import sys, os, json                           # noqa: E401 (fast stdlib)
    if sys.platform != "win32" or "--no-tray" in sys.argv:
        return
    try:
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
        cfg: dict = {}
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            pass
        if not cfg.get("enable_tray", True) or cfg.get("console_visible_on_start", False):
            return
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 6)   # SW_MINIMIZE
            ctypes.windll.user32.ShowWindow(hwnd, 0)   # SW_HIDE
    except Exception:
        pass

_early_console_hide()
del _early_console_hide
# ---------------------------------------------------------------------------

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Default configuration & preset profiles
# ---------------------------------------------------------------------------

APP_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG: Dict[str, Any] = {
    "runtime_dir": "runtime",
    "tool_executable": "runtime/bin/AsusFanControl.exe",
    "low_temp": 20,
    "high_temp": 60,
    "min_speed": 70,
    "max_speed": 100,
    "log_file": "runtime/logs/fan_control.log",
    "log_max_bytes": 200000,
    "log_backup_count": 1,
    "subprocess_timeout": 10,
    "hysteresis_degrees": 3,
    "smoothing_window": 5,
    "spike_threshold": 15,
    "max_consecutive_failures": 10,
    "driver_check_interval_seconds": 60,
    "fan_heartbeat_seconds": 30,
    "adaptive_sleep_error_seconds": 3,
    "adaptive_sleep_cool_seconds": 10,
    "adaptive_sleep_warm_seconds": 5,
    "adaptive_sleep_hot_seconds": 3,
    "adaptive_sleep_cool_margin": 10,
    "tray_icon_update_interval_seconds": 2,
    "dashboard_refresh_interval_ms": 1000,
    "dashboard_width": 520,
    "dashboard_height": 360,
    "dashboard_min_width": 460,
    "dashboard_min_height": 320,
    "dashboard_margin": 14,
    "dashboard_bottom_offset": 56,
    "profile": "balanced",
    "curve": None,
    "console_visible_on_start": False,
    "console_maximized": True,
    "auto_rollback_driver": True,
    "enable_tray": True,
    "enable_notifications": False,
}

# Preset fan-curve profiles (E4).
# Each profile is a list of (temperature_C, fan_speed_%) waypoints.
PROFILES: Dict[str, List[Tuple[int, int]]] = {
    "silent": [
        (0, 0), (35, 5), (45, 15), (55, 35), (65, 55), (75, 80), (85, 100),
    ],
    "balanced": [
        (0, 10), (30, 10), (40, 25), (50, 50), (60, 75), (70, 100),
    ],
    "performance": [
        (0, 20), (25, 30), (35, 50), (45, 70), (55, 90), (65, 100),
    ],
}

# ASUS System Control Interface driver.  Versions beyond 3.1.38.0 break the
# AsusFanControl.exe CLI (temperature reads return 0).
COMPATIBLE_DRIVER_VERSION: Tuple[int, ...] = (3, 1, 38, 0)
DRIVER_DEVICE_ID_PATTERN = "*ASUS2018*"
_UNSET = object()


def _parse_version(version_str: str) -> Tuple[int, ...]:
    """Parse a dotted version string into a comparable tuple of ints."""
    try:
        return tuple(int(x) for x in version_str.strip().split("."))
    except (ValueError, AttributeError):
        return (0,)


def _resolve_app_path(path_value: str) -> Path:
    """Resolve path relative to app directory when not absolute."""
    path_obj = Path(path_value)
    if path_obj.is_absolute():
        return path_obj
    return APP_DIR / path_obj


def _prepare_runtime_paths(config: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve and create runtime-related paths from config values."""
    runtime_dir = _resolve_app_path(str(config.get("runtime_dir", "runtime")))
    runtime_bin_dir = runtime_dir / "bin"
    runtime_logs_dir = runtime_dir / "logs"

    configured_log_file = str(config.get("log_file", DEFAULT_CONFIG["log_file"]))
    configured_tool_executable = str(config.get("tool_executable", DEFAULT_CONFIG["tool_executable"]))

    log_file_path = _resolve_app_path(configured_log_file)
    tool_executable_path = _resolve_app_path(configured_tool_executable)

    runtime_bin_dir.mkdir(parents=True, exist_ok=True)
    runtime_logs_dir.mkdir(parents=True, exist_ok=True)
    log_file_path.parent.mkdir(parents=True, exist_ok=True)

    config["runtime_dir"] = str(runtime_dir)
    config["log_file"] = str(log_file_path)
    config["tool_executable"] = str(tool_executable_path)
    return config


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def load_config(config_path: str = "config.json") -> Dict[str, Any]:
    """Load configuration from a JSON file, falling back to defaults.

    Priority: config file values override DEFAULT_CONFIG values.
    """
    config = DEFAULT_CONFIG.copy()
    path = _resolve_app_path(config_path)
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                user_config = json.load(f)
            config.update(user_config)
        except (json.JSONDecodeError, OSError) as e:
            print(f"Warning: could not load config from {path}: {e}. Using defaults.")
    return _prepare_runtime_paths(config)


def _is_interactive_user_session() -> bool:
    """Return True when a desktop/user session is available for tray UI.

    Some scheduled-task logon launches have an empty SESSIONNAME even though
    they are interactive. To avoid false negatives, fall back to Windows
    session-id detection: session 0 is non-interactive service context.
    """
    if sys.platform != "win32":
        return True

    # In startup tasks running before login this is commonly "Services".
    session_name = os.environ.get("SESSIONNAME", "").strip().lower()
    if session_name == "services":
        return False
    if session_name.startswith("console") or session_name.startswith("rdp-"):
        return True

    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        process_id = kernel32.GetCurrentProcessId()
        session_id = ctypes.c_uint()
        ok = kernel32.ProcessIdToSessionId(process_id, ctypes.byref(session_id))
        if ok:
            return session_id.value != 0
    except Exception:
        pass

    # If we cannot determine reliably, prefer allowing tray startup.
    return True


def _enable_ansi_colors() -> bool:
    """Enable ANSI escape-code processing on the Windows console."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        kernel32.GetConsoleMode(handle, ctypes.byref(mode))
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        return True
    except Exception:
        return False


def _temp_to_ansi(temp: int) -> str:
    """Map a temperature to an ANSI RGB foreground escape sequence.

    Produces a smooth green -> yellow -> orange -> red gradient:
        < 35 C  bright green
        35-50 C  green to yellow
        50-65 C  yellow to orange-red
        > 65 C  bright red
    """
    temp = max(30, min(80, temp))
    if temp <= 50:
        # Green (70,210,70) -> Yellow (255,210,0)
        t = (temp - 30) / 20.0
        r, g, b = int(70 + 185 * t), int(210), int(70 * (1 - t))
    else:
        # Yellow (255,210,0) -> Red (255,55,55)
        t = (temp - 50) / 30.0
        r, g, b = 255, int(210 - 155 * t), int(55 * t)
    return f"\033[38;2;{r};{g};{b}m"


_ANSI_RESET = "\033[0m"
_ANSI_YELLOW = "\033[93m"
_ANSI_RED = "\033[91m"
_ANSI_BOLD_RED = "\033[1;91m"

# Pre-compiled pattern to find "CPU Temp: NNC" in log messages
_TEMP_RE = re.compile(r"CPU Temp: (\d+)C")


class ColoredFormatter(logging.Formatter):
    """Logging formatter that colour-codes console output.

    * WARNING  -> yellow
    * ERROR    -> red
    * CRITICAL -> bold red
    * INFO lines containing a temperature -> green/yellow/red gradient
    """

    _LEVEL_COLOURS = {
        logging.WARNING: _ANSI_YELLOW,
        logging.ERROR: _ANSI_RED,
        logging.CRITICAL: _ANSI_BOLD_RED,
    }

    def format(self, record: logging.LogRecord) -> str:
        msg = super().format(record)

        # Level-based colouring takes precedence
        colour = self._LEVEL_COLOURS.get(record.levelno)
        if colour:
            return f"{colour}{msg}{_ANSI_RESET}"

        # For INFO, try to colour by temperature
        if record.levelno == logging.INFO:
            m = _TEMP_RE.search(record.getMessage())
            if m:
                temp = int(m.group(1))
                return f"{_temp_to_ansi(temp)}{msg}{_ANSI_RESET}"

        return msg


class SafeRotatingFileHandler(RotatingFileHandler):
    """Rotating file handler that gracefully skips rollover on Windows locks.

    When two processes briefly touch the same log file, a rollover rename can
    fail with WinError 32 (file in use). Instead of printing a logging
    traceback, this handler keeps the current log file open and continues.
    """

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except PermissionError:
            # Another process is using the log during rename. Skip rotation.
            try:
                if self.stream is None:
                    self.stream = self._open()
            except Exception:
                pass


def setup_logger(
    log_file: str = "runtime/logs/fan_control.log",
    max_bytes: int = 200000,
    backup_count: int = 1,
    console_output: bool = True,
) -> logging.Logger:
    """Create a named logger with rotating file handler and optional console output (C4, C5)."""
    logger = logging.getLogger("fan_control")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt_str = "%(asctime)s - %(levelname)s - %(message)s"

    # Rotating file handler (keeps log size bounded) -- no colours in log file
    file_handler = SafeRotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=backup_count)
    file_handler.setFormatter(logging.Formatter(fmt_str))
    logger.addHandler(file_handler)

    # Console handler with colour-coded output (C5)
    if console_output:
        ansi_ok = _enable_ansi_colors()
        console_handler = logging.StreamHandler(sys.stdout)
        if ansi_ok:
            console_handler.setFormatter(ColoredFormatter(fmt_str))
        else:
            console_handler.setFormatter(logging.Formatter(fmt_str))
        logger.addHandler(console_handler)

    return logger


def validate_config(config: Dict[str, Any], logger: logging.Logger) -> None:
    """Log non-fatal config validation warnings."""
    unknown_keys = sorted(set(config.keys()) - set(DEFAULT_CONFIG.keys()))
    if unknown_keys:
        logger.warning(f"Unknown config keys ignored: {', '.join(unknown_keys)}")

    if config.get("high_temp", 60) <= config.get("low_temp", 20):
        logger.warning("Invalid temp thresholds: high_temp should be greater than low_temp.")

    if config.get("max_speed", 100) < config.get("min_speed", 10):
        logger.warning("Invalid speed thresholds: max_speed should be >= min_speed.")


def send_notification(title: str, message: str) -> None:
    """Send a Windows toast notification if winotify is installed (F2)."""
    try:
        from winotify import Notification  # type: ignore[import-untyped]

        toast = Notification(
            app_id="ASUS Fan Control Enhanced",
            title=title,
            msg=message,
        )
        toast.show()
    except ImportError:
        pass  # Notifications not available
    except Exception:
        pass  # Silently ignore notification failures


# ---------------------------------------------------------------------------
# Automatic driver rollback (Win32 SetupAPI + newdev.dll)
# ---------------------------------------------------------------------------


def _rollback_asus_driver(logger: logging.Logger) -> Tuple[bool, str, bool]:
    """Attempt to auto-rollback the ASUS System Control Interface driver.

    Uses SetupAPI to locate the device by hardware-ID pattern ``*ASUS2018*``
    and ``DiRollbackDriver`` from ``newdev.dll`` to restore the previous
    driver.  Requires Administrator privileges.

    Returns:
        (success, message, needs_reboot)
    """
    if sys.platform != "win32":
        return False, "Driver rollback is only supported on Windows.", False

    try:
        import ctypes
        from ctypes import wintypes

        # -- ctypes structures -------------------------------------------------

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("ClassGuid", _GUID),
                ("DevInst", wintypes.DWORD),
                ("Reserved", ctypes.c_void_p),   # ULONG_PTR
            ]

        # -- Load DLLs (use_last_error so we can read GetLastError) -----------

        setupapi = ctypes.WinDLL("setupapi.dll", use_last_error=True)
        newdev = ctypes.WinDLL("newdev.dll", use_last_error=True)

        # -- Constants ---------------------------------------------------------

        DIGCF_ALLCLASSES = 0x00000004
        DIGCF_PRESENT = 0x00000002
        SPDRP_HARDWAREID = 0x00000001
        ROLLBACK_FLAG_NO_UI = 0x00000001
        INVALID_HANDLE = ctypes.c_void_p(-1).value

        # -- Function signatures -----------------------------------------------

        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(_GUID), wintypes.LPCWSTR,
            wintypes.HWND, wintypes.DWORD,
        ]
        setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p

        setupapi.SetupDiEnumDeviceInfo.argtypes = [
            ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(_SP_DEVINFO_DATA),
        ]
        setupapi.SetupDiEnumDeviceInfo.restype = wintypes.BOOL

        setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA),
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        setupapi.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL

        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

        newdev.DiRollbackDriver.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA),
            wintypes.HWND, wintypes.DWORD, ctypes.POINTER(wintypes.BOOL),
        ]
        newdev.DiRollbackDriver.restype = wintypes.BOOL

        # -- Enumerate devices and find ASUS2018 --------------------------------

        dev_info = setupapi.SetupDiGetClassDevsW(
            None, None, None, DIGCF_ALLCLASSES | DIGCF_PRESENT,
        )
        if not dev_info or dev_info == INVALID_HANDLE:
            return False, "Failed to enumerate system devices.", False

        try:
            dev_data = _SP_DEVINFO_DATA()
            dev_data.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            found = False
            idx = 0

            while setupapi.SetupDiEnumDeviceInfo(dev_info, idx, ctypes.byref(dev_data)):
                required = wintypes.DWORD(0)
                setupapi.SetupDiGetDeviceRegistryPropertyW(
                    dev_info, ctypes.byref(dev_data), SPDRP_HARDWAREID,
                    None, None, 0, ctypes.byref(required),
                )
                if required.value > 0:
                    buf = ctypes.create_string_buffer(required.value)
                    if setupapi.SetupDiGetDeviceRegistryPropertyW(
                        dev_info, ctypes.byref(dev_data), SPDRP_HARDWAREID,
                        None, buf, required.value, None,
                    ):
                        hw_ids = buf.raw.decode("utf-16-le", errors="ignore").upper()
                        if "ASUS2018" in hw_ids:
                            found = True
                            break

                idx += 1
                dev_data = _SP_DEVINFO_DATA()
                dev_data.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)

            if not found:
                return False, "ASUS System Control Interface device not found.", False

            # -- Call DiRollbackDriver -----------------------------------------

            need_reboot = wintypes.BOOL(False)
            ok = newdev.DiRollbackDriver(
                dev_info, ctypes.byref(dev_data),
                None, ROLLBACK_FLAG_NO_UI,
                ctypes.byref(need_reboot),
            )

            if ok:
                reboot = bool(need_reboot.value)
                msg = (
                    "Driver rolled back successfully. Reboot required to complete."
                    if reboot
                    else "Driver rolled back successfully."
                )
                return True, msg, reboot

            err = ctypes.get_last_error()
            if err == 5:        # ERROR_ACCESS_DENIED
                return False, "Rollback failed: administrator privileges required.", False
            if err == 259:      # ERROR_NO_MORE_ITEMS
                return False, "Rollback failed: no backup driver available.", False
            return False, f"Rollback failed (Windows error {err}).", False
        finally:
            setupapi.SetupDiDestroyDeviceInfoList(dev_info)

    except OSError as exc:
        return False, f"Rollback unavailable: {exc}", False
    except Exception as exc:
        return False, f"Rollback attempt failed: {exc}", False


# ---------------------------------------------------------------------------
# FanController
# ---------------------------------------------------------------------------


class FanController:
    """Controls ASUS laptop fan speeds based on CPU temperature (C1)."""

    def __init__(self, config: Dict[str, Any], logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger

        # State
        self.current_set_fan_percentage: Optional[int] = None
        self.previous_temp: Optional[int] = None
        self.consecutive_failures: int = 0
        self.temp_history: deque[int] = deque(maxlen=config.get("smoothing_window", 5))
        self.running: bool = False

        # Driver check state (throttled to avoid spamming PowerShell)
        self._last_driver_check: float = 0.0
        self._driver_incompatible: Optional[bool] = None  # None = not yet checked
        self._cached_driver_version: Optional[str] = None
        self._driver_rollback_attempted: bool = False
        self._driver_rollback_pending_reboot: bool = False

        # Runtime snapshot for tray/dashboard UI.
        self._state_lock = threading.Lock()
        self.last_raw_temp: Optional[int] = None
        self.last_smoothed_temp: Optional[int] = None
        self.last_reported_fan_speeds: Optional[str] = None
        self.last_target_fan_speed: Optional[int] = None
        self.last_status_message: str = "Initializing..."
        self.last_updated_ts: float = time.time()

        self._configured_executable_path = Path(
            str(self.config.get("tool_executable", DEFAULT_CONFIG["tool_executable"]))
        )
        self.executable_invocation = self._resolve_executable_invocation()

        # Resolve the active fan curve
        self._fan_curve: List[Tuple[int, int]] = self._resolve_fan_curve()

    # -- Fan curve resolution ------------------------------------------------

    def _resolve_fan_curve(self) -> List[Tuple[int, int]]:
        """Resolve the fan curve: custom curve > profile > linear fallback (E3, E4)."""
        # 1. Explicit custom curve in config
        custom_curve = self.config.get("curve")
        if custom_curve:
            return sorted([tuple(p) for p in custom_curve], key=lambda x: x[0])

        # 2. Named preset profile
        profile_name = self.config.get("profile", "balanced")
        if profile_name in PROFILES:
            return PROFILES[profile_name]

        # 3. Fallback: build a simple linear ramp from legacy thresholds
        self.logger.warning(f"Unknown profile '{profile_name}', building linear curve from thresholds.")
        lo_t = self.config.get("low_temp", 20)
        hi_t = self.config.get("high_temp", 60)
        lo_s = self.config.get("min_speed", 10)
        hi_s = self.config.get("max_speed", 100)
        return [(lo_t, lo_s), (hi_t, hi_s)]

    def set_profile(self, profile_name: str) -> bool:
        """Switch to a named profile at runtime."""
        if profile_name not in PROFILES:
            self.logger.error(f"Unknown profile: {profile_name}")
            return False
        self.config["profile"] = profile_name
        self.config["curve"] = None
        self._fan_curve = PROFILES[profile_name]
        self.current_set_fan_percentage = None  # Force re-set on next cycle
        self._update_runtime_state(status_message=f"Profile changed to {profile_name}.")
        self.logger.info(f"Switched to profile: {profile_name}")
        return True

    def _update_runtime_state(
        self,
        *,
        raw_temp: Any = _UNSET,
        smoothed_temp: Any = _UNSET,
        fan_speeds: Any = _UNSET,
        target_speed: Any = _UNSET,
        status_message: Any = _UNSET,
    ) -> None:
        """Update cached runtime fields for tray/dashboard UI."""
        with self._state_lock:
            if raw_temp is not _UNSET:
                self.last_raw_temp = raw_temp
            if smoothed_temp is not _UNSET:
                self.last_smoothed_temp = smoothed_temp
            if fan_speeds is not _UNSET:
                self.last_reported_fan_speeds = fan_speeds
            if target_speed is not _UNSET:
                self.last_target_fan_speed = target_speed
            if status_message is not _UNSET and status_message:
                self.last_status_message = status_message
            self.last_updated_ts = time.time()

    def get_status_snapshot(self) -> Dict[str, Any]:
        """Return a thread-safe snapshot of current runtime state."""
        with self._state_lock:
            return {
                "raw_temp": self.last_raw_temp,
                "smoothed_temp": self.last_smoothed_temp,
                "fan_speeds": self.last_reported_fan_speeds,
                "target_fan_speed": self.last_target_fan_speed,
                "current_set_fan_percentage": self.current_set_fan_percentage,
                "profile": self.config.get("profile", "balanced"),
                "driver_version": self._cached_driver_version,
                "driver_incompatible": self._driver_incompatible,
                "consecutive_failures": self.consecutive_failures,
                "status_message": self.last_status_message,
                "updated_ts": self.last_updated_ts,
            }

    def _fan_speed_floor(self) -> int:
        """Return the hard minimum fan percentage (config ``min_speed``).

        This is a safety floor: no code path -- not a profile switch, not a
        spike recovery, not a stale curve -- is ever allowed to command a fan
        speed below this value.
        """
        try:
            value = int(self.config.get("min_speed", 0))
        except (TypeError, ValueError):
            value = 0
        return max(0, min(100, value))

    def _fan_speed_ceiling(self) -> int:
        """Return the maximum fan percentage, never below the floor."""
        try:
            value = int(self.config.get("max_speed", 100))
        except (TypeError, ValueError):
            value = 100
        return max(self._fan_speed_floor(), min(100, value))

    def apply_startup_floor(self) -> None:
        """Apply the safety floor as early as possible during startup.

        Called before validation so fans spin up even if the temperature read
        or the driver probe is slow/failing.
        """
        floor = self._fan_speed_floor()
        if floor <= 0:
            return
        if self.set_fan_speed(floor, force=True):
            self.logger.info(f"Startup safety: fan floor applied at {floor}%.")
        else:
            self.logger.error(
                f"Could not apply startup fan floor ({floor}%) -- will keep retrying in the control loop."
            )

    def _resolve_executable_invocation(self) -> str:
        """Resolve which executable path should be used for subprocess calls."""
        if self._configured_executable_path.exists():
            return str(self._configured_executable_path)

        path_fallback = shutil.which("AsusFanControl.exe")
        if path_fallback:
            self.logger.warning(
                f"Configured executable not found at '{self._configured_executable_path}'. "
                "Falling back to PATH lookup."
            )
            return path_fallback

        return str(self._configured_executable_path)

    def _build_exe_command(self, *args: str) -> List[str]:
        """Build command list for AsusFanControl executable."""
        return [self.executable_invocation, *args]

    # -- Startup validation --------------------------------------------------

    def validate_exe(self) -> bool:
        """Check that AsusFanControl.exe exists and responds (B1)."""
        invocation_path = Path(self.executable_invocation)
        if invocation_path.is_absolute() and not invocation_path.exists():
            msg = (
                f"AsusFanControl executable not found at '{invocation_path}'. "
                "Set 'tool_executable' in config.json or install it on PATH."
            )
            self.logger.error(msg)
            send_notification("Startup Error", msg)
            return False

        try:
            result = subprocess.run(
                self._build_exe_command("--get-cpu-temp"),
                capture_output=True, text=True, check=True,
                timeout=self.config.get("subprocess_timeout", 10),
            )
            self.logger.info("AsusFanControl.exe validated successfully.")

            # Check if the exe returned temp 0 (driver issue indicator)
            output = result.stdout.strip()
            try:
                temp_val = int(output.split(": ")[1])
            except (IndexError, ValueError):
                temp_val = -1

            if temp_val == 0:
                self.logger.warning(
                    "AsusFanControl.exe returned temperature 0 -- possible driver issue."
                )
            # Always check driver version proactively on startup.
            self._check_driver_if_needed()

            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
            msg = f"AsusFanControl.exe validation failed: {e}"
            self.logger.error(msg)
            send_notification("Startup Error", msg)
            return False

    # -- Driver version detection --------------------------------------------

    def check_driver_version(self) -> Optional[str]:
        """Query the ASUS System Control Interface v3 driver version via WMI.

        Returns the version string (e.g. '3.1.38.0') or None if the driver
        is not found or the query fails.
        """
        try:
            result = subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_PnPSignedDriver "
                    "| Where-Object {$_.DeviceID -like '"
                    + DRIVER_DEVICE_ID_PATTERN
                    + "'} "
                    "| Select-Object -ExpandProperty DriverVersion",
                ],
                capture_output=True, text=True,
                timeout=15,
            )
            version = result.stdout.strip()
            if version:
                return version
        except Exception as e:
            self.logger.debug(f"Driver version query failed: {e}")
        return None

    def _check_driver_if_needed(self) -> None:
        """Check the ASUS driver version (throttled to once per 60 s).

        When the exe returns temp == 0 this is the most likely cause.
        Sets ``self._driver_incompatible`` and logs an actionable warning.
        """
        now = time.time()
        check_interval = self.config.get("driver_check_interval_seconds", 60)
        if now - self._last_driver_check < check_interval:
            return  # Already checked recently
        self._last_driver_check = now

        version_str = self.check_driver_version()
        self._cached_driver_version = version_str

        if version_str is None:
            self.logger.warning(
                "Could not determine ASUS System Control Interface driver version."
            )
            self._driver_incompatible = None
            return

        current = _parse_version(version_str)
        if current > COMPATIBLE_DRIVER_VERSION:
            self._driver_incompatible = True
            compatible_str = ".".join(str(x) for x in COMPATIBLE_DRIVER_VERSION)

            # --- Auto-rollback (attempted once per session) -------------------
            if (
                self.config.get("auto_rollback_driver", True)
                and not self._driver_rollback_attempted
            ):
                self._driver_rollback_attempted = True
                self.logger.warning(
                    f"Incompatible driver v{version_str} detected. "
                    f"Attempting automatic rollback to v{compatible_str}..."
                )
                success, msg, needs_reboot = _rollback_asus_driver(self.logger)
                if success and not needs_reboot:
                    self.logger.info(f"Auto-rollback complete: {msg}")
                    send_notification("Driver Rolled Back", msg)
                    self._driver_incompatible = None
                    self._last_driver_check = 0  # re-verify on next pass
                    return
                if success and needs_reboot:
                    self._driver_rollback_pending_reboot = True
                    self.logger.warning(f"Auto-rollback complete: {msg}")
                    send_notification("Reboot Required", msg)
                    return  # don't log the scary CRITICAL below
                # Rollback failed -- fall through to manual instructions.
                self.logger.warning(f"Auto-rollback unsuccessful: {msg}")

            # If a rollback is pending reboot, just remind gently once.
            if self._driver_rollback_pending_reboot:
                return

            self.logger.critical(
                f"ASUS System Control Interface driver v{version_str} is INCOMPATIBLE "
                f"(temp reads return 0). Roll back to v{compatible_str} or earlier.  "
                f"Device Manager > System devices > ASUS System Control Interface v3 "
                f"> Driver tab > Roll Back Driver."
            )
            send_notification(
                "Driver Incompatible",
                f"ASUS driver v{version_str} breaks fan control. "
                f"Roll back to v{compatible_str}.",
            )
        else:
            self._driver_incompatible = False
            self.logger.info(
                f"ASUS driver version {version_str} is compatible."
            )

    # -- Subprocess helper (DRY) ---------------------------------------------

    def _run_command(self, args: List[str]) -> Optional[str]:
        """Run a subprocess command with timeout and unified error handling (A3, C2)."""
        timeout = self.config.get("subprocess_timeout", 10)
        cmd = self._build_exe_command(*args)
        try:
            result = subprocess.run(
                cmd,
                capture_output=True, text=True, check=True,
                timeout=timeout,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Command failed [{' '.join(cmd)}]: {e}")
        except subprocess.TimeoutExpired:
            self.logger.error(f"Command timed out after {timeout}s: {' '.join(cmd)}")
        except FileNotFoundError:
            self.logger.error(
                f"AsusFanControl executable not found: '{self.executable_invocation}'. "
                "Set 'tool_executable' in config.json or install it on PATH."
            )
        return None

    # -- Temperature & fan speed I/O -----------------------------------------

    def get_cpu_temp(self) -> Optional[int]:
        """Get the current CPU temperature (C3: type-hinted)."""
        output = self._run_command(["--get-cpu-temp"])
        if output is None:
            return None
        try:
            temp_str = output.split(": ")[1]
            return int(temp_str)
        except (IndexError, ValueError):
            self.logger.error(f"Error parsing CPU temperature from output: '{output}'")
            return None

    def get_current_fan_speeds(self) -> Optional[str]:
        """Get the current fan speeds reported by the hardware."""
        output = self._run_command(["--get-fan-speeds"])
        if output is None:
            return None
        try:
            return output.split(": ")[1]
        except IndexError:
            self.logger.error(f"Error parsing fan speeds from output: '{output}'")
            return None

    def set_fan_speed(self, percentage: int, force: bool = False) -> bool:
        """Set the fan speed. Only issues the command if the value changed (B4).

        The requested value is always clamped to ``[min_speed, max_speed]``.
        ``force=True`` re-sends the command even when the cached value matches,
        which is required to recover fans after an EC reset (sleep/wake, AC
        plug/unplug) or to refresh them periodically as a heartbeat.
        """
        percentage = max(self._fan_speed_floor(), min(self._fan_speed_ceiling(), int(percentage)))

        if not force and self.current_set_fan_percentage == percentage:
            self.logger.info(f"Fan speed already at {percentage}%, no change needed.")
            return True

        output = self._run_command(
            [f"--set-fan-speeds={percentage}"]
        )
        if output is not None:
            self.logger.info(output)
            self.current_set_fan_percentage = percentage
            return True

        self.logger.error(f"Failed to set fan speed to {percentage}%.")
        return False

    # -- Fan speed decision logic --------------------------------------------

    def decide_fan_speed(self, temp: int) -> int:
        """Decide fan speed using the active curve with hysteresis (E1, E3)."""
        curve = self._fan_curve

        # Clamp to curve boundaries
        if temp <= curve[0][0]:
            target = curve[0][1]
        elif temp >= curve[-1][0]:
            target = curve[-1][1]
        else:
            # Linear interpolation between surrounding waypoints
            target = curve[-1][1]
            for i in range(len(curve) - 1):
                t_low, s_low = curve[i]
                t_high, s_high = curve[i + 1]
                if t_low <= temp <= t_high:
                    if t_high == t_low:
                        target = s_high
                    else:
                        fraction = (temp - t_low) / (t_high - t_low)
                        target = round(s_low + fraction * (s_high - s_low))
                    break

        # Hysteresis: resist *decreasing* fan speed unless temp dropped enough (E1)
        hysteresis = self.config.get("hysteresis_degrees", 3)
        if (
            self.current_set_fan_percentage is not None
            and target < self.current_set_fan_percentage
            and self.previous_temp is not None
        ):
            temp_drop = self.previous_temp - temp
            if temp_drop < hysteresis:
                target = self.current_set_fan_percentage

        # Safety floor / ceiling clamp (applies to every profile and curve).
        return max(self._fan_speed_floor(), min(self._fan_speed_ceiling(), target))

    # -- Temperature smoothing & spike detection -----------------------------

    def get_smoothed_temp(self, raw_temp: int) -> int:
        """Return a rolling-average smoothed temperature (E2)."""
        self.temp_history.append(raw_temp)
        return round(sum(self.temp_history) / len(self.temp_history))

    def detect_spike(self, current_temp: int) -> bool:
        """Detect a sudden temperature spike (B2)."""
        threshold = self.config.get("spike_threshold", 15)
        if self.previous_temp is not None:
            delta = current_temp - self.previous_temp
            if delta >= threshold:
                self.logger.warning(
                    f"Temperature spike: {self.previous_temp}C -> {current_temp}C "
                    f"(+{delta}C >= {threshold}C threshold)"
                )
                return True
        return False

    # -- Adaptive sleep ------------------------------------------------------

    def adaptive_sleep(self, temp: Optional[int]) -> int:
        """Return sleep duration in seconds based on current CPU temperature."""
        high = self.config.get("high_temp", 60)
        cool_margin = self.config.get("adaptive_sleep_cool_margin", 10)
        error_sleep = self.config.get("adaptive_sleep_error_seconds", 3)
        cool_sleep = self.config.get("adaptive_sleep_cool_seconds", 10)
        warm_sleep = self.config.get("adaptive_sleep_warm_seconds", 5)
        hot_sleep = self.config.get("adaptive_sleep_hot_seconds", 3)
        if temp is None or temp <= 0:
            return error_sleep  # Short sleep on error
        elif temp < high - cool_margin:
            return cool_sleep  # Cool: long sleep
        elif temp < high:
            return warm_sleep  # Warm: medium sleep
        else:
            return hot_sleep  # Hot: short sleep

    # -- Main control loop ---------------------------------------------------

    def run(self) -> None:
        """Main control loop."""
        max_failures = self.config.get("max_consecutive_failures", 10)
        notify_enabled = self.config.get("enable_notifications", False)
        try:
            heartbeat_seconds = float(self.config.get("fan_heartbeat_seconds", 30))
        except (TypeError, ValueError):
            heartbeat_seconds = 30.0
        self.running = True

        # Wall-clock bookkeeping so we can detect a resume from sleep/hibernate
        # (where the EC commonly forgets our fan setting). Keep this on
        # time.time(): it must observe suspend time.
        last_loop_start = time.time()

        # Heartbeat bookkeeping is on time.monotonic(): it is immune to NTP /
        # manual clock steps. Never mix this with time.time() values.
        last_forced_apply_mono = time.monotonic()

        self.logger.info("Fan control loop started.")
        self._update_runtime_state(status_message="Fan control loop started.")

        while self.running:
            try:
                now = time.time()
                # A normal iteration sleeps at most ~10 s, but a driver probe can
                # add up to ~15 s. A gap well beyond that means the machine was
                # suspended; force everything back on.
                if now - last_loop_start > 45:
                    self.logger.warning(
                        f"Resume detected (loop gap {(now - last_loop_start):.0f}s). "
                        "Re-applying fan floor and resetting temperature history."
                    )
                    self.temp_history.clear()
                    self.previous_temp = None
                    self.current_set_fan_percentage = None
                    self.set_fan_speed(
                        self._fan_speed_floor() or 100, force=True
                    )
                    last_forced_apply_mono = time.monotonic()
                last_loop_start = now

                raw_temp = self.get_cpu_temp()
                smoothed_temp: Optional[int] = None
                status_message = "Running normally."

                if raw_temp is not None and raw_temp > 0:
                    self.consecutive_failures = 0

                    # If temps are back after the driver was flagged incompatible,
                    # force an immediate re-check so the dashboard / cached state
                    # updates to reflect the rollback.
                    if self._driver_incompatible:
                        self._last_driver_check = 0
                        self._check_driver_if_needed()

                    # Spike detection (B2)
                    if self.detect_spike(raw_temp):
                        fan_speed = 100
                        status_message = "Temperature spike detected, forcing fan to 100%."
                        self.logger.warning(f"Spike response: forcing fan to {fan_speed}%.")
                        if notify_enabled:
                            send_notification(
                                "Temperature Spike",
                                f"CPU jumped to {raw_temp}C - fan set to 100%.",
                            )
                    else:
                        smoothed_temp = self.get_smoothed_temp(raw_temp)
                        fan_speed = self.decide_fan_speed(smoothed_temp)
                        status_message = "Running normally."

                    self.previous_temp = raw_temp

                elif raw_temp == 0:
                    # Temp == 0 is a strong signal that the ASUS System Control
                    # Interface driver has been updated to an incompatible version.
                    self.consecutive_failures += 1
                    fan_speed = 100

                    self._check_driver_if_needed()

                    if self._driver_incompatible:
                        if self._driver_rollback_pending_reboot:
                            status_message = "Driver rolled back. Reboot to complete."
                            self.logger.warning(
                                "Temp reads 0 (driver rolled back, reboot pending). "
                                "Fan locked at 100%."
                            )
                        else:
                            status_message = "Driver incompatible: temp reads 0, fan locked at 100%."
                            self.logger.critical(
                                f"Temp reads 0 (driver incompatible). Fan locked at 100%. "
                                f"Roll back the ASUS System Control Interface driver."
                            )
                    else:
                        status_message = "Temp reads 0, safety mode (fan 100%)."
                        self.logger.warning(
                            f"Temp reads 0 ({self.consecutive_failures}/{max_failures}). "
                            f"Safety: fan set to 100%."
                        )

                    if self.consecutive_failures >= max_failures and notify_enabled:
                        send_notification(
                            "Fan Control Error",
                            "Temp stuck at 0. Likely an ASUS driver update. Fan at 100%.",
                        )

                else:
                    # raw_temp is None or negative -- exe failure
                    self.consecutive_failures += 1
                    fan_speed = 100  # Safety: max fan if temp unknown
                    status_message = "Temperature read failed, safety mode (fan 100%)."

                    if self.consecutive_failures >= max_failures:
                        self.logger.critical(
                            f"Temperature reading failed {self.consecutive_failures} times "
                            f"consecutively. Fan locked at 100%. Check AsusFanControl.exe."
                        )
                        if notify_enabled:
                            send_notification(
                                "Fan Control Error",
                                f"Temp reading failed {self.consecutive_failures}x. Fan at 100%.",
                            )
                    else:
                        self.logger.warning(
                            f"Temp read failure ({self.consecutive_failures}/{max_failures}). "
                            f"Safety: fan set to 100%."
                        )

                # Set fan speed and check result (B4).
                # Periodically force a re-apply even if the cached value matches:
                # the EC can silently drop the fan (sleep/wake, AC plug/unplug).
                force_now = (
                    heartbeat_seconds > 0
                    and (time.monotonic() - last_forced_apply_mono) >= heartbeat_seconds
                )
                success = self.set_fan_speed(fan_speed, force=force_now)
                # Only restart the heartbeat clock when the forced command
                # actually succeeded; otherwise retry on the next iteration.
                if force_now and success:
                    last_forced_apply_mono = time.monotonic()
                if not success:
                    self.logger.error("Failed to apply fan speed setting.")

                # Log status
                current_fan_speeds = self.get_current_fan_speeds()

                # Verify the fans are actually spinning. If the EC reset them
                # to 0 RPM while we wanted a non-zero speed, re-apply at once.
                if fan_speed > 0 and current_fan_speeds:
                    rpms = [int(x) for x in re.findall(r"\d+", current_fan_speeds)]
                    if rpms and any(rpm == 0 for rpm in rpms):
                        self.logger.warning(
                            f"Stalled fan detected ({current_fan_speeds}) while target was "
                            f"{fan_speed}%. Re-applying fan speed."
                        )
                        if self.set_fan_speed(fan_speed, force=True):
                            last_forced_apply_mono = time.monotonic()
                        current_fan_speeds = self.get_current_fan_speeds()

                temp_display = f"{raw_temp}C" if raw_temp is not None else "Unknown"
                fan_display = current_fan_speeds if current_fan_speeds else "Unknown"
                self.logger.info(
                    f"CPU Temp: {temp_display}, Fan Speed: {fan_display} (Target: {fan_speed}%)"
                )
                self._update_runtime_state(
                    raw_temp=raw_temp,
                    smoothed_temp=smoothed_temp,
                    fan_speeds=current_fan_speeds,
                    target_speed=fan_speed,
                    status_message=status_message,
                )

                sleep_time = self.adaptive_sleep(raw_temp)
                time.sleep(sleep_time)

            except KeyboardInterrupt:
                self._update_runtime_state(status_message="Stopped by user.")
                self.logger.info("Script terminated by user.")
                break
            except Exception as e:
                self._update_runtime_state(status_message=f"Unexpected error: {e}")
                self.logger.error(f"Unexpected error in control loop: {e}")
                time.sleep(3)

        self.running = False
        self._update_runtime_state(status_message="Fan control loop stopped.")
        self.logger.info("Fan control loop stopped.")

    def stop(self) -> None:
        """Signal the control loop to stop gracefully."""
        self.running = False
        self._update_runtime_state(status_message="Stopping...")


# ---------------------------------------------------------------------------
# CLI argument parsing (D2)
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments. CLI values override config file values."""
    default_config_path = str(APP_DIR / "config.json")
    parser = argparse.ArgumentParser(
        description="ASUSFanControlEnhanced - Dynamic fan control for ASUS laptops.",
    )
    parser.add_argument(
        "--config", type=str, default=default_config_path,
        help=f"Path to configuration JSON file (default: {default_config_path})",
    )
    parser.add_argument(
        "--profile", type=str, choices=list(PROFILES.keys()),
        help="Fan curve profile: silent, balanced, performance",
    )
    parser.add_argument("--low-temp", type=int, help="Low temperature threshold (C)")
    parser.add_argument("--high-temp", type=int, help="High temperature threshold (C)")
    parser.add_argument("--min-speed", type=int, help="Minimum fan speed %%")
    parser.add_argument("--max-speed", type=int, help="Maximum fan speed %%")
    parser.add_argument(
        "--no-console", action="store_true",
        help="Disable console output (log to file only)",
    )
    parser.add_argument("--tray", action="store_true", help="Show system tray icon")
    parser.add_argument(
        "--no-tray", action="store_true",
        help="Disable system tray icon even if enabled in config",
    )
    parser.add_argument(
        "--skip-validation", action="store_true",
        help="Skip AsusFanControl.exe startup validation",
    )
    parser.add_argument(
        "--notifications", action="store_true",
        help="Enable Windows toast notifications for critical events",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    """Entry point: load config, parse args, validate, and run."""
    args = parse_args()

    # Load config from file (D1)
    config = load_config(args.config)

    # CLI args override config file values (D2)
    cli_overrides: Dict[str, Any] = {
        "profile": args.profile,
        "low_temp": args.low_temp,
        "high_temp": args.high_temp,
        "min_speed": args.min_speed,
        "max_speed": args.max_speed,
    }
    for key, value in cli_overrides.items():
        if value is not None:
            config[key] = value
    if args.tray:
        config["enable_tray"] = True
    if args.no_tray:
        config["enable_tray"] = False
    if args.notifications:
        config["enable_notifications"] = True

    console_output = not args.no_console

    # Set up logger (C4: named logger, C5: console output)
    logger = setup_logger(
        log_file=config.get("log_file", "fan_control.log"),
        max_bytes=config.get("log_max_bytes", 5000),
        backup_count=config.get("log_backup_count", 1),
        console_output=console_output,
    )
    validate_config(config, logger)

    curve_source = "custom" if config.get("curve") else config.get("profile", "balanced")
    logger.info(f"Configuration loaded (curve source: {curve_source})")

    # Create controller
    controller = FanController(config, logger)

    # Apply the safety floor *before* validation. Validation performs a
    # temperature read and a driver probe (PowerShell/WMI), which can take up
    # to ~15 s; this laptop needs airflow long before that finishes.
    controller.apply_startup_floor()

    # Startup validation (B1)
    if not args.skip_validation:
        if not controller.validate_exe():
            # Do NOT exit: a transient timeout or a driver hiccup must not leave
            # the fans unmanaged. The control loop keeps retrying and falls back
            # to 100% whenever a temperature read fails.
            logger.critical(
                "Startup validation failed. Continuing in degraded safety mode "
                "(fans will be forced high and commands retried)."
            )
            send_notification(
                "Startup Validation Failed",
                "AsusFanControl.exe did not validate. Running in degraded safety mode.",
            )

    # System tray mode (F1) only works with an interactive desktop.
    tray_requested = bool(config.get("enable_tray"))
    if tray_requested and not _is_interactive_user_session():
        logger.warning(
            "Tray mode requested but no interactive desktop session is available "
            "(startup task before login). Running headless."
        )
        tray_requested = False

    if tray_requested:
        try:
            from tray import run_with_tray  # type: ignore[import-untyped]

            run_with_tray(controller)
        except ImportError:
            logger.warning(
                "System tray dependencies not installed (pystray, Pillow). "
                "Install with: pip install pystray Pillow. Running without tray."
            )
            controller.run()
    else:
        controller.run()


if __name__ == "__main__":
    main()
