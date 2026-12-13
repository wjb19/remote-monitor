#!/usr/bin/env python3
"""Show a Wyze Cam v3 setup code, then talk to the camera if it appears on the LAN.

The Cam v3 reads Wi-Fi settings from a QR code. Its USB port is power only.
Stock firmware does not offer a local video port after it joins; this program
opens an RTSP stream when the camera is actually serving one.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import ctypes
import io
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
from datetime import datetime

from PIL import Image, ImageDraw

# Fixed obfuscation string used by the Cam v2/v3 setup code. Not a secret.
_PASSWORD_KEY = b"Wfb86GZX82JbwzWkkPZBzkwgqtpswmlqqytjfrfxjzccjsyyaylbbdmzspxymdwz"

# IEEE assignments registered to Wyze Labs.
WYZE_OUIS = frozenset(
    {
        "2c:aa:8e",
        "7c:78:b2",
        "80:48:2c",
        "d0:3f:27",
        "f0:c8:8b",
    }
)

RTSP_CANDIDATES = (
    (554, "/live"),
    (8554, "/unicast"),
    (8554, "/video1_unicast"),
)

class QRcode(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_int),
        ("width", ctypes.c_int),
        ("data", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def encode_password(password: str) -> str:
    raw = password.encode("utf-8")
    mixed = bytes(byte ^ _PASSWORD_KEY[index % len(_PASSWORD_KEY)] for index, byte in enumerate(raw))
    return base64.b64encode(mixed).decode("ascii")


def random_bind_token() -> str:
    return f"{secrets.token_hex(4)}-{secrets.token_hex(2)}-{secrets.token_hex(1)}"


def local_timezone_offset() -> str:
    hours = datetime.now().astimezone().utcoffset().total_seconds() / 3600
    if hours == int(hours):
        return str(int(hours))
    return str(hours)


def setup_payload(ssid: str, password: str, timezone: str, region: str, bind_token: str) -> str:
    ssid_b64 = base64.b64encode(ssid.encode("utf-8")).decode("ascii")
    return "&".join(
        (
            f"b={bind_token}",
            f"s={ssid_b64}",
            f"p={encode_password(password)}",
            f"t={timezone}",
            f"r={region}",
            "ty=1",
        )
    )


def _qr_library():
    lib = ctypes.CDLL("libqrencode.so.4")
    lib.QRcode_encodeString8bit.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
    lib.QRcode_encodeString8bit.restype = ctypes.POINTER(QRcode)
    lib.QRcode_free.argtypes = [ctypes.POINTER(QRcode)]
    return lib


def encode_qr_modules(payload: str) -> list[list[bool]]:
    lib = _qr_library()
    # version 0 = automatic, error-correction M = 1
    qr = lib.QRcode_encodeString8bit(payload.encode("utf-8"), 0, 1)
    if not qr:
        raise RuntimeError("libqrencode could not encode the setup code")
    try:
        width = qr.contents.width
        raw = qr.contents.data
        modules = []
        for y in range(width):
            row = []
            for x in range(width):
                row.append(bool(raw[y * width + x] & 0x01))
            modules.append(row)
        return modules
    finally:
        lib.QRcode_free(qr)


def render_setup_image(modules: list[list[bool]]) -> Image.Image:
    quiet = 4
    count = len(modules) + quiet * 2
    scale = max(10, min(16, 880 // count))
    code_px = count * scale
    image = Image.new("RGB", (code_px, code_px), "white")
    draw = ImageDraw.Draw(image)
    for y, row in enumerate(modules):
        for x, black in enumerate(row):
            if not black:
                continue
            left = (x + quiet) * scale
            top = (y + quiet) * scale
            draw.rectangle((left, top, left + scale - 1, top + scale - 1), fill="black")
    return image


def password_from_connection(name: str) -> str:
    result = subprocess.run(
        ["nmcli", "-s", "-g", "802-11-wireless-security.psk", "connection", "show", name],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"could not read a saved passphrase for {name}"
        raise SystemExit(detail)
    secret = result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout
    if not secret:
        raise SystemExit(f"No saved passphrase for {name}")
    return secret


def default_route() -> tuple[str, str, str]:
    route = subprocess.check_output(["ip", "-4", "route", "show", "default"], text=True)
    device = re.search(r"\bdev\s+(\S+)", route)
    source = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", route)
    if not device or not source:
        raise SystemExit("No IPv4 default route. Connect this computer to the same LAN first.")
    addr = subprocess.check_output(["ip", "-4", "addr", "show", "dev", device.group(1)], text=True)
    mask = re.search(rf"inet {re.escape(source.group(1))}/(\d+)", addr)
    prefix = int(mask.group(1)) if mask else 24
    return device.group(1), source.group(1), str(prefix)


def hosts_in_subnet(ip: str, prefix: int) -> list[str]:
    if prefix < 16 or prefix > 30:
        raise SystemExit(f"Refusing to scan a /{prefix} network. Pass a smaller LAN.")
    width = 32 - prefix
    base = struct_unpack_ip(ip) & ((0xFFFFFFFF << width) & 0xFFFFFFFF)
    count = (1 << width) - 2
    if count > 1024:
        raise SystemExit(f"Refusing to scan {count} addresses.")
    hosts = []
    for offset in range(1, count + 1):
        packed = base + offset
        text = socket.inet_ntoa(packed.to_bytes(4, "big"))
        if text != ip:
            hosts.append(text)
    return hosts


def struct_unpack_ip(ip: str) -> int:
    return int.from_bytes(socket.inet_aton(ip), "big")


def read_neighbors(device: str) -> dict[str, str]:
    output = subprocess.check_output(["ip", "-4", "neigh", "show", "dev", device], text=True)
    found = {}
    for line in output.splitlines():
        match = re.search(r"^(\d+\.\d+\.\d+\.\d+)\s+.*\blladdr\s+([0-9a-f:]{17})", line, re.I)
        if match:
            found[match.group(1)] = match.group(2).lower()
    return found


def refresh_neighbors(device: str, hosts: list[str]) -> dict[str, str]:
    def ping(host: str) -> None:
        subprocess.run(
            ["ping", "-c", "1", "-W", "1", "-n", host],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        list(pool.map(ping, hosts))
    return read_neighbors(device)


def is_wyze(mac: str) -> bool:
    return mac[:8] in WYZE_OUIS


def port_open(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), 1.5):
            return True
    except OSError:
        return False


def stream_ok(url: str) -> bool:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-rtsp_transport",
                "tcp",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                "-i",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def find_stream(ip: str) -> str | None:
    open_ports: dict[int, bool] = {}
    for port, path in RTSP_CANDIDATES:
        if port not in open_ports:
            open_ports[port] = port_open(ip, port)
        if not open_ports[port]:
            continue
        url = f"rtsp://{ip}:{port}{path}"
        if stream_ok(url):
            return url
    return None


def play_stream(url: str) -> None:
    subprocess.Popen(
        ["ffplay", "-rtsp_transport", "tcp", "-loglevel", "error", "-window_title", "Wyze camera", url],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def watch_lan(
    device: str,
    own_ip: str,
    prefix: int,
    hosts: list[str],
    messages: queue.Queue,
    stop: threading.Event,
    play: bool,
) -> None:
    seen_streams: set[str] = set()
    announced: set[str] = set()
    last = None

    def say(text: str) -> None:
        nonlocal last
        if text != last:
            last = text
            messages.put(text)

    while not stop.is_set():
        try:
            neighbors = refresh_neighbors(device, hosts)
        except Exception as exc:
            say(f"Network check failed: {exc}")
            if stop.wait(5):
                return
            continue
        wyze = {ip: mac for ip, mac in neighbors.items() if is_wyze(mac)}
        if not wyze:
            say(f"Watching {own_ip.rsplit('.', 1)[0]}.0/{prefix}. No Wyze camera yet.")
        for ip, mac in sorted(wyze.items()):
            if ip in announced:
                continue
            announced.add(ip)
            say(f"Found a Wyze device at {ip} ({mac}). Checking for a stream.")
            url = find_stream(ip)
            if url is None:
                say(
                    f"{ip} is on the network. It is not serving RTSP. "
                    "Stock firmware only streams through Wyze after the phone app finishes pairing."
                )
                continue
            say(f"Stream is up at {url}")
            if play and url not in seen_streams:
                seen_streams.add(url)
                play_stream(url)
        if stop.wait(8):
            return


def show_window(image: Image.Image, messages: queue.Queue, stop: threading.Event) -> None:
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(buffer.getvalue())
    loader.close()
    pixbuf = loader.get_pixbuf()

    screen = Gdk.Screen.get_default()
    if screen is not None:
        max_side = int(min(screen.get_width(), screen.get_height()) * 0.62)
        if pixbuf.get_width() > max_side:
            pixbuf = pixbuf.scale_simple(max_side, max_side, GdkPixbuf.InterpType.NEAREST)

    window = Gtk.Window(title="Wyze camera setup")
    window.fullscreen()
    window.set_keep_above(True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.set_margin_top(24)
    box.set_margin_bottom(24)
    box.set_margin_start(24)
    box.set_margin_end(24)
    picture = Gtk.Image.new_from_pixbuf(pixbuf)
    picture.set_halign(Gtk.Align.CENTER)
    instructions = Gtk.Label(
        label="Press SETUP until the camera says it is ready, then hold the lens so this whole square is in frame."
    )
    instructions.set_halign(Gtk.Align.CENTER)
    status = Gtk.Label(label="Looking for the camera on this network…")
    status.set_halign(Gtk.Align.CENTER)
    status.set_line_wrap(True)
    box.pack_start(picture, True, True, 0)
    box.pack_start(instructions, False, False, 0)
    box.pack_start(status, False, False, 0)
    window.add(box)

    def on_key(_widget, event):
        if event.keyval == Gdk.KEY_Escape:
            window.close()

    def on_destroy(_widget):
        stop.set()
        Gtk.main_quit()

    def pump_messages():
        latest = None
        try:
            while True:
                latest = messages.get_nowait()
                print(latest, flush=True)
        except queue.Empty:
            pass
        if latest:
            status.set_text(latest)
        return not stop.is_set()

    window.connect("key-press-event", on_key)
    window.connect("destroy", on_destroy)
    GLib.timeout_add(400, pump_messages)
    window.show_all()
    Gtk.main()


def decode_qr_for_test(image: Image.Image) -> str:
    lib = ctypes.CDLL("libzbar.so.0")
    lib.zbar_image_scanner_create.restype = ctypes.c_void_p
    lib.zbar_image_create.restype = ctypes.c_void_p
    lib.zbar_image_scanner_destroy.argtypes = [ctypes.c_void_p]
    lib.zbar_image_destroy.argtypes = [ctypes.c_void_p]
    lib.zbar_image_set_format.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.zbar_image_set_size.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    lib.zbar_image_set_data.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
    lib.zbar_scan_image.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.zbar_scan_image.restype = ctypes.c_int
    lib.zbar_image_first_symbol.argtypes = [ctypes.c_void_p]
    lib.zbar_image_first_symbol.restype = ctypes.c_void_p
    lib.zbar_symbol_get_data.argtypes = [ctypes.c_void_p]
    lib.zbar_symbol_get_data.restype = ctypes.c_char_p

    gray = image.convert("L")
    raw = gray.tobytes()
    holder = ctypes.create_string_buffer(raw)
    width, height = gray.size
    scanner = lib.zbar_image_scanner_create()
    zimage = lib.zbar_image_create()
    try:
        lib.zbar_image_set_format(zimage, int.from_bytes(b"Y800", "little"))
        lib.zbar_image_set_size(zimage, width, height)
        lib.zbar_image_set_data(zimage, ctypes.cast(holder, ctypes.c_void_p), len(raw), None)
        if lib.zbar_scan_image(scanner, zimage) < 1:
            raise AssertionError("setup image did not scan as a QR code")
        symbol = lib.zbar_image_first_symbol(zimage)
        data = lib.zbar_symbol_get_data(symbol)
        if not data:
            raise AssertionError("QR code had no payload")
        return data.decode("utf-8")
    finally:
        lib.zbar_image_destroy(zimage)
        lib.zbar_image_scanner_destroy(scanner)


def self_test() -> None:
    samples = {
        "a": "Ng==",
        "aa": "Ngc=",
        "aaa": "NgcD",
    }
    for password, encoded in samples.items():
        got = encode_password(password)
        if got != encoded:
            raise AssertionError(f"password encoding mismatch for {password!r}: {got} != {encoded}")
    if base64.b64encode(b"ssid").decode("ascii") != "c3NpZA==":
        raise AssertionError("ssid encoding mismatch")

    payload = setup_payload("ssid", "a", "-6", "USA", "deadbeef-d00d-99")
    expected = "b=deadbeef-d00d-99&s=c3NpZA==&p=Ng==&t=-6&r=USA&ty=1"
    if payload != expected:
        raise AssertionError("setup payload mismatch")

    modules = encode_qr_modules(payload)
    if len(modules) < 21 or any(len(row) != len(modules) for row in modules):
        raise AssertionError(f"unexpected QR size {len(modules)}")
    image = render_setup_image(modules)
    hosts = hosts_in_subnet("192.168.1.47", 24)
    if len(hosts) != 253 or "192.168.1.1" not in hosts or "192.168.1.47" in hosts or "192.168.1.255" in hosts:
        raise AssertionError("subnet host list is wrong")
    if not is_wyze("2c:aa:8e:01:02:03") or is_wyze("00:11:22:33:44:55"):
        raise AssertionError("Wyze MAC check is wrong")
    scanned = decode_qr_for_test(image)
    if scanned != payload:
        raise AssertionError("decoded setup code does not match the payload")
    print("self-test ok")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Put a Wyze Cam v3 on Wi-Fi and look for it on the LAN.")
    parser.add_argument("--ssid", default="NETGEAR41", help="2.4 GHz network name (default: NETGEAR41)")
    parser.add_argument(
        "--password-from-connection",
        default=None,
        help="NetworkManager profile to read the passphrase from. Defaults to --ssid.",
    )
    parser.add_argument("--ask", action="store_true", help="Prompt for the passphrase instead of reading a saved one.")
    parser.add_argument("--bind-token", default=None, help="Binding token from a Wyze account. A random one is used otherwise.")
    parser.add_argument("--region", default="USA")
    parser.add_argument("--timezone", default=None, help="UTC offset, for example -6. Defaults to this computer's zone.")
    parser.add_argument("--no-play", action="store_true", help="Do not open a stream window if RTSP answers.")
    parser.add_argument("--self-test", action="store_true", help="Check the setup-code encoding and exit.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.self_test:
        self_test()
        return

    if args.ask:
        import getpass

        password = getpass.getpass(f"Passphrase for {args.ssid}: ")
        if not password:
            raise SystemExit("No passphrase entered.")
    else:
        profile = args.password_from_connection or args.ssid
        password = password_from_connection(profile)

    timezone = args.timezone if args.timezone is not None else local_timezone_offset()
    token = args.bind_token or random_bind_token()
    payload = setup_payload(args.ssid, password, timezone, args.region, token)
    del password

    image = render_setup_image(encode_qr_modules(payload))
    del payload

    device, own_ip, prefix_text = default_route()
    prefix = int(prefix_text)
    hosts = hosts_in_subnet(own_ip, prefix)
    messages: queue.Queue[str] = queue.Queue()
    stop = threading.Event()
    messages.put(
        f"Code is for {args.ssid}. Watching {own_ip.rsplit('.', 1)[0]}.0/{prefix} for a Wyze camera."
    )
    print(
        f"Showing a setup code for {args.ssid}.\n"
        "Press SETUP on the camera until it says it is ready to connect,\n"
        "then hold the lens so the whole square is in the picture.\n"
        "Escape closes this window. The passphrase is not written to disk.\n"
        "Stock firmware still finishes pairing in the Wyze app. This window\n"
        "opens a picture only if the camera is serving a local RTSP stream.",
        flush=True,
    )
    worker = threading.Thread(
        target=watch_lan,
        args=(device, own_ip, prefix, hosts, messages, stop, not args.no_play),
        daemon=True,
    )
    worker.start()
    try:
        show_window(image, messages, stop)
    finally:
        stop.set()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
