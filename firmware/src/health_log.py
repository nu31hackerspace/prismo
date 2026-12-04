"""
health_log.py – Device health snapshot logger.

Logs are written in JSON Lines format (one JSON object per line),
compatible with Caddy / Loki / any log shipper.

Usage:
    from src import health_log

    # Write one snapshot to the log file (call this periodically):
    health_log.write_log()

    # Collect a raw snapshot dict (without writing to disk):
    snapshot = health_log.collect()

Log file: health.log (in the root of the device filesystem)
Rotation: when the file exceeds MAX_LOG_BYTES, it is renamed to
          health.log.1 and a fresh health.log is started.
          Only one backup file is kept to limit flash usage.
"""

import gc
import os
import machine
import network
import utime
import ubinascii
import json
import _thread
from src import console

# Serialises the uptime accumulator and log-file writes now that the MQTT
# worker thread logs concurrently with the reader thread. Held only for the
# brief mutation/append, never across a socket op.
_log_lock = _thread.allocate_lock()

# ------------------------------------------------------------------ #
# Configuration                                                        #
# ------------------------------------------------------------------ #

LOG_FILE      = "health.log"
BACKUP_FILE   = "health.log.1"
MAX_LOG_BYTES = 32 * 1024   # 32 KB per file; two files = 64 KB max

LOG_VERSION   = "1"

# ------------------------------------------------------------------ #
# Reset cause labels (ESP32 / MicroPython)                            #
#   2 = WDT is the most important: it means the device was frozen     #
# ------------------------------------------------------------------ #
_RESET_LABELS = {
    1: "PWRON",
    2: "WDT",
    3: "SOFT",
    4: "DEEPSLEEP",
    5: "HARD",
}

# Uptime accumulator. utime.ticks_ms() wraps (~12 days on this port) and
# ticks_diff is only valid for deltas under half that, so uptime is summed
# across calls instead of diffed against boot once. Every log write, health
# snapshot and heartbeat advances it, keeping successive diffs tiny.
_uptime_last_ticks_ms = utime.ticks_ms()
_uptime_ms = 0

# GC run counter – incremented by gc_collect() below
_gc_runs = 0


# ------------------------------------------------------------------ #
# Internal helpers                                                     #
# ------------------------------------------------------------------ #

def gc_collect():
    """Call gc.collect() and track how many times it has run."""
    global _gc_runs
    gc.collect()
    _gc_runs += 1


def _uptime_now_ms():
    global _uptime_last_ticks_ms, _uptime_ms
    with _log_lock:
        now = utime.ticks_ms()
        _uptime_ms += utime.ticks_diff(now, _uptime_last_ticks_ms)
        _uptime_last_ticks_ms = now
        return _uptime_ms


def uptime_s():
    """Seconds since boot. Sent in the MQTT heartbeat so the server (and the
    e2e tests) can tell a runtime reconnect apart from a reboot."""
    return _uptime_now_ms() // 1000


def _file_size(path):
    try:
        return os.stat(path)[6]
    except OSError:
        return 0


def _rotate():
    """Rotate log file if it has grown past MAX_LOG_BYTES."""
    if _file_size(LOG_FILE) < MAX_LOG_BYTES:
        return
    try:
        os.remove(BACKUP_FILE)
    except OSError:
        pass
    try:
        os.rename(LOG_FILE, BACKUP_FILE)
    except OSError:
        # rename may not be available on all ports; fall back to delete
        try:
            os.remove(LOG_FILE)
        except OSError:
            pass


def _get_wifi_info():
    info = {
        "wifi_mode": "NONE",
        "wifi_connected": False,
        "wifi_rssi_dbm": None,
        "wifi_ip": None,
    }
    try:
        sta = network.WLAN(network.STA_IF)
        if sta.active() and sta.isconnected():
            info["wifi_mode"] = "STA"
            info["wifi_connected"] = True
            info["wifi_ip"] = sta.ifconfig()[0]
            try:
                info["wifi_rssi_dbm"] = sta.status("rssi")
            except Exception:
                pass
            return info
        ap = network.WLAN(network.AP_IF)
        if ap.active():
            info["wifi_mode"] = "AP"
            info["wifi_ip"] = ap.ifconfig()[0]
    except Exception:
        pass
    return info


def _get_fs_info():
    info = {"fs_total_kb": None, "fs_free_kb": None}
    try:
        st = os.statvfs("/")
        bsize = st[0]
        info["fs_total_kb"] = (bsize * st[2]) // 1024
        info["fs_free_kb"]  = (bsize * st[3]) // 1024
    except Exception:
        pass
    return info


def _get_firmware_label():
    try:
        return os.uname().version
    except Exception:
        return "unknown"


def get_git_commit():
    """Source commit the firmware was built from.

    build.sh writes src/build_info.py with the short hash; locally it can be
    set in config_dev.py. Falls back to "dev" when build_info is missing.
    Imported lazily to avoid a circular import (config imports health_log).
    """
    try:
        from src import config
        return config.get_git_commit()
    except Exception:
        return "unknown"


# ------------------------------------------------------------------ #
# Optional MQTT log forwarder                                          #
# Set via set_mqtt_publisher() after MQTT connects to avoid circular  #
# import (mqtt_client already imports health_log).                    #
# ------------------------------------------------------------------ #

_mqtt_publisher = None

def set_mqtt_publisher(fn):
    """Register a callable(entry_dict) that forwards log entries to MQTT."""
    global _mqtt_publisher
    _mqtt_publisher = fn


# ------------------------------------------------------------------ #
# Public API                                                           #
# ------------------------------------------------------------------ #

def collect():
    """
    Gather a device health snapshot.
    Returns a dict – serialise with json.dumps() when needed.
    Calls gc.collect() first so heap numbers are accurate.
    """
    gc_collect()

    reset_cause = machine.reset_cause()
    heap_free   = gc.mem_free()
    heap_alloc  = gc.mem_alloc()
    uptime_ms   = _uptime_now_ms()
    device_id   = ubinascii.hexlify(machine.unique_id()).decode().upper()[-6:]

    nfc_ok = None
    try:
        from src import reader as _reader
        nfc_ok = _reader.reader_ok
    except Exception:
        pass

    mqtt_connected = False
    try:
        from src import state as _state
        mqtt_connected = _state.is_connected
    except Exception:
        pass

    snapshot = {
        "log_version":       LOG_VERSION,
        "device_id":         device_id,
        "firmware":          _get_firmware_label(),
        "git_commit":        get_git_commit(),
        "uptime_s":          uptime_ms // 1000,
        "timestamp_ms":      uptime_ms,
        "reset_cause":       reset_cause,
        "reset_cause_label": _RESET_LABELS.get(reset_cause, "UNKNOWN_{}".format(reset_cause)),
        "heap_free_bytes":   heap_free,
        "heap_alloc_bytes":  heap_alloc,
        "heap_total_bytes":  heap_free + heap_alloc,
        "cpu_freq_mhz":      machine.freq() // 1_000_000,
        "nfc_reader_ok":     nfc_ok,
        "mqtt_connected":    mqtt_connected,
        "gc_runs":           _gc_runs,
    }
    snapshot.update(_get_wifi_info())
    snapshot.update(_get_fs_info())
    return snapshot


def write_log():
    """
    Collect a health snapshot and append it as a single JSON line
    to health.log. Rotates the file when it exceeds MAX_LOG_BYTES.

    Call this from a machine.Timer callback or a background thread.
    """
    try:
        line = json.dumps(collect()) + "\n"  # collect() locks internally
        with _log_lock:
            _rotate()
            with open(LOG_FILE, "a") as f:
                f.write(line)
    except Exception as e:
        # Never let logging crash the device
        print("[health_log] write error:", e)


def write_event(level, msg, **kwargs):
    """
    Write a one-off structured event to health.log AND print to serial.

    level : "INFO" | "WARN" | "ERROR"
    msg   : short human-readable description
    kwargs: any extra key=value pairs to include in the JSON

    Examples:
        health_log.write_event("INFO",  "WiFi connected", ip="192.168.1.5")
        health_log.write_event("WARN",  "PN532 retry", attempt=3)
        health_log.write_event("ERROR", "WiFi connect failed", ssid=ssid)
    """
    uptime_ms = _uptime_now_ms()
    device_id = ubinascii.hexlify(machine.unique_id()).decode().upper()[-6:]

    entry = {
        "log_version": LOG_VERSION,
        "type":        "event",
        "level":       level,
        "msg":         msg,
        "device_id":   device_id,
        "uptime_s":    uptime_ms // 1000,
        "timestamp_ms": uptime_ms,
    }
    entry.update(kwargs)

    # Always echo to serial so a connected developer can see it live
    if kwargs:
        console.write("[{}] {} {}\n".format(level, msg, kwargs))
    else:
        console.write("[{}] {}\n".format(level, msg))

    line = json.dumps(entry) + "\n"
    try:
        with _log_lock:
            _rotate()
            with open(LOG_FILE, "a") as f:
                f.write(line)
    except Exception as e:
        print("[health_log] write_event error:", e)

def write_debug(msg, **kwargs):
    """Echo a high-frequency event to serial only, never to flash.

    On the single-core ESP32-C3 every flash write suspends the WiFi and lwIP
    tasks while it runs, and littlefs appends periodically trigger a sector
    erase. Logging every card read to flash stalled MQTT uplink for seconds
    while a card was held, so per-read chatter stays off the log file.
    """
    if kwargs:
        console.write("[DEBUG] {} {}\n".format(msg, kwargs))
    else:
        console.write("[DEBUG] {}\n".format(msg))

# Convenience shorthands
def write_info(msg, **kw):  write_event("INFO",  msg, **kw)
def write_warn(msg, **kw):  write_event("WARN",  msg, **kw)
def write_error(msg, **kw): write_event("ERROR", msg, **kw)
