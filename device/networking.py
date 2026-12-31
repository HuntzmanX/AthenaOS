import gc
import time
import ujson

try:
    import usocket as socket
except ImportError:
    import socket

from urllib import urequest

import config
import inky_helper as ih

try:
    from secrets import (
        WIFI_PASSWORD,
        WIFI_SSID,
        ATHENA_API_BASE,
        ATHENA_API_TOKEN,
        ATHENA_DEVICE_ID,
    )
except ImportError:
    raise RuntimeError("Copy secrets.example.py to secrets.py and configure it")


def _api_host_port():
    """Return the mailbox host and port without depending on urllib.parse."""
    base = str(ATHENA_API_BASE).strip()
    secure = base.lower().startswith("https://")
    authority = base.split("://", 1)[-1].split("/", 1)[0]

    if ":" in authority:
        host, raw_port = authority.rsplit(":", 1)
        try:
            return host, int(raw_port)
        except ValueError:
            pass

    return authority, 443 if secure else 80


def _error_code(exc):
    try:
        return int(exc.args[0])
    except Exception:
        try:
            return int(exc)
        except Exception:
            return None


def _is_dns_error(exc):
    code = _error_code(exc)
    return code is not None and code < 0


def _sleep_ms(milliseconds):
    try:
        time.sleep_ms(milliseconds)
    except AttributeError:
        time.sleep(milliseconds / 1000)


def _network_config(wlan):
    try:
        return wlan.ifconfig()
    except Exception:
        return None


def _has_ipv4(config_values):
    if not config_values:
        return False
    try:
        address = str(config_values[0])
    except Exception:
        return False
    return bool(address and address != "0.0.0.0")


def _wifi_status(wlan):
    try:
        return wlan.status()
    except Exception:
        return None


def _wait_for_ipv4(wlan, attempts=20, delay_ms=500):
    """Wait for DHCP to assign a usable IPv4 address."""
    last_config = None

    for attempt in range(1, attempts + 1):
        last_config = _network_config(wlan)
        if _has_ipv4(last_config):
            print("Network config:", last_config)
            return last_config

        print(
            "Waiting for DHCP...",
            attempt,
            "/",
            attempts,
            "status",
            _wifi_status(wlan),
        )
        _sleep_ms(delay_ms)

    raise RuntimeError(
        "DHCP lease not acquired; last config=" + str(last_config)
    )


def _reconnect_station(wlan):
    """Cycle the station interface once if association completed without DHCP."""
    print("Cycling Wi-Fi interface for DHCP retry")

    try:
        wlan.disconnect()
    except Exception:
        pass

    _sleep_ms(250)

    try:
        wlan.active(False)
        _sleep_ms(500)
        wlan.active(True)
        _sleep_ms(250)
    except Exception as exc:
        print("Wi-Fi interface cycle warning:", exc)

    wlan.connect(WIFI_SSID, WIFI_PASSWORD)


def _wait_for_dns(attempts=8, delay_ms=500):
    """Wait briefly for DNS to become usable after Wi-Fi association/DHCP."""
    host, port = _api_host_port()
    if not host:
        raise ValueError("ATHENA_API_BASE has no hostname")

    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            info = socket.getaddrinfo(host, port)
            if info:
                address = info[0][-1][0]
                print("DNS ready:", host, "->", address)
                return address
        except OSError as exc:
            last_error = exc
            if not _is_dns_error(exc):
                raise

        print("Waiting for DNS...", attempt, "/", attempts)
        _sleep_ms(delay_ms)

    if last_error is not None:
        raise last_error
    raise OSError(-2)


def connect():
    print("Connecting to", WIFI_SSID)
    ih.network_connect(WIFI_SSID, WIFI_PASSWORD)
    print("Wi-Fi associated")

    # Pimoroni's older helper can report Wi-Fi as connected while DHCP still
    # shows 0.0.0.0. DNS/HTTP cannot work until the station owns a real address.
    try:
        import network

        wlan = network.WLAN(network.STA_IF)

        try:
            _wait_for_ipv4(wlan, attempts=20, delay_ms=500)
        except Exception as first_exc:
            print("DHCP not ready after helper:", first_exc)
            _reconnect_station(wlan)
            _wait_for_ipv4(wlan, attempts=40, delay_ms=500)

    except ImportError:
        # Extremely old/trimmed firmware: keep the previous behaviour and let
        # the explicit DNS test below provide the useful failure.
        print("network module unavailable; skipping DHCP diagnostics")

    print("Wi-Fi ready")
    _wait_for_dns()


def _base_url(path):
    return ATHENA_API_BASE.rstrip("/") + path


def _quote_query(value):
    """Percent-encode UTF-8 query values without urllib.parse on MicroPython."""
    safe = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    return "".join(
        chr(byte) if byte in safe else "%%%02X" % byte
        for byte in str(value).encode("utf-8")
    )


def _with_auth(url):
    separator = "&" if "?" in url else "?"
    return (
        url
        + separator
        + "device="
        + _quote_query(ATHENA_DEVICE_ID)
        + "&token="
        + _quote_query(ATHENA_API_TOKEN)
    )


def _open_url(url):
    """Open a URL with one bounded DNS recovery pass."""
    try:
        return urequest.urlopen(url)
    except OSError as exc:
        if not _is_dns_error(exc):
            raise

        # Do not print request URLs or credentials.
        print("DNS lookup failed during request, retrying")
        _wait_for_dns()
        return urequest.urlopen(url)


def _check_response(response):
    """urequest variants expose HTTP status under different attributes."""
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(response, "status", None)
    if status is None:
        return
    try:
        code = int(str(status).split()[0])
    except (ValueError, TypeError, IndexError):
        return
    if code == 401 or code == 403:
        raise RuntimeError("Athena mailbox authentication failed (HTTP %d); check secrets.py" % code)
    if code < 200 or code >= 300:
        raise RuntimeError("Athena mailbox returned HTTP %d" % code)


def _validate_scene(scene):
    # Some urequest builds return the JSON body even for HTTP errors.
    # An error body must never be drawn or committed as a scene.
    if not isinstance(scene, dict):
        raise ValueError("Mailbox response is not a scene")
    if "error" in scene:
        error = str(scene["error"]).lower()
        if "unauthor" in error or "authenticat" in error or "forbidden" in error:
            raise RuntimeError("Athena mailbox authentication failed; check secrets.py")
        raise RuntimeError("Mailbox returned an error instead of a scene")
    revision = scene.get("revision")
    if not isinstance(revision, str) or not revision.strip():
        raise ValueError("Mailbox response has no valid revision")
    kind = scene.get("type")
    if kind not in ("text", "notice", "markdown", "agenda", "tasks", "image"):
        raise ValueError("Mailbox response has unsupported scene type")
    if kind == "image" and not scene.get("asset"):
        raise ValueError("Mailbox image is missing an asset")
    return scene


def fetch_current():
    url = _with_auth(_base_url("/current"))
    print("Checking Athena mailbox (device:", ATHENA_DEVICE_ID, ")")

    response = _open_url(url)
    try:
        _check_response(response)
        scene = _validate_scene(ujson.load(response))
    finally:
        response.close()

    gc.collect()
    print("Mailbox revision:", scene["revision"], "type:", scene["type"])
    return scene


def asset_url(asset):
    # Never send the mailbox credential to an arbitrary external host.
    base = ATHENA_API_BASE.rstrip("/")
    if asset.startswith(base + "/assets/"):
        url = asset
    elif asset.startswith("/assets/"):
        url = base + asset
    elif asset.startswith("assets/"):
        url = base + "/" + asset
    else:
        raise ValueError("Invalid Athena mailbox asset path")
    return _with_auth(url)


def download_asset(asset, destination, max_bytes=None):
    if max_bytes is None:
        max_bytes = config.MAX_ASSET_BYTES

    url = asset_url(asset)
    print("Downloading asset")
    response = _open_url(url)
    buffer = bytearray(config.DOWNLOAD_CHUNK_BYTES)
    view = memoryview(buffer)
    total = 0

    try:
        _check_response(response)
        with open(destination, "wb") as handle:
            while True:
                count = response.readinto(buffer)
                if not count:
                    break

                total += count
                if total > max_bytes:
                    raise ValueError("Asset exceeds MAX_ASSET_BYTES")

                handle.write(view[:count])
    finally:
        response.close()

    del view
    del buffer
    gc.collect()
    print("Downloaded", total, "bytes")
    return total


def release():
    """Shut networking down and reclaim as much heap as possible before JPEG decode."""
    try:
        import network

        wlan = network.WLAN(network.STA_IF)
        try:
            wlan.disconnect()
        except Exception:
            pass
        try:
            wlan.active(False)
        except Exception:
            pass
    except Exception as exc:
        print("Wi-Fi release warning:", exc)

    gc.collect()
    try:
        print("RAM after Wi-Fi release:", gc.mem_free())
    except Exception:
        pass
