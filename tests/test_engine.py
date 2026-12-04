import subprocess
import pytest
from mirage_link.engine import Engine, MirageError, Device
from mirage_link.cli import build_parser


class Result:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode


def fake_tool(tmp_path, name):
    path = tmp_path / name
    path.write_text("test executable", encoding="utf-8")
    return str(path)


def test_devices_parses_states(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    def runner(args, **kwargs):
        return Result("List of devices attached\nABC123 device product:test model:Phone\nXYZ unauthorized usb:1\n")
    engine = Engine(adb_path=adb, scrcpy_path=fake_tool(tmp_path, "scrcpy"), runner=runner)
    assert engine.devices() == [
        Device("ABC123", "device", "product:test model:Phone"),
        Device("XYZ", "unauthorized", "usb:1"),
    ]


def test_mdns_services_discovers_wifi_pairing_and_connect_endpoints(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    def runner(args, **kwargs):
        seen.append(args)
        return Result(
            "List of discovered mdns services\n"
            "adb-123 _adb-tls-pairing._tcp. 192.168.43.1:37123\n"
            "adb-123 _adb-tls-connect._tcp. 192.168.43.1:42111\n"
            "unrelated _other._tcp. 192.168.43.1:80\n"
        )
    engine = Engine(adb_path=adb, runner=runner)
    assert engine.mdns_services() == {
        "pairing": ["192.168.43.1:37123"],
        "connect": ["192.168.43.1:42111"],
    }
    assert seen[0] == [adb, "mdns", "services"]


def test_mdns_services_returns_empty_lists_when_phone_not_advertising(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    engine = Engine(adb_path=adb, runner=lambda *a, **k: Result("List of discovered mdns services\n"))
    assert engine.mdns_services() == {"pairing": [], "connect": []}


def test_pair_validates_endpoint_and_code(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    engine = Engine(adb_path=adb, runner=lambda *a, **k: Result("paired"))
    with pytest.raises(MirageError):
        engine.pair("192.168.1.2:abc", "123456")
    with pytest.raises(MirageError):
        engine.pair("192.168.1.2:37123", "abc")
    with pytest.raises(MirageError):
        engine.pair("192.168.1.2:37123", "²²²²")
    assert engine.pair("192.168.1.2:37123", "123456") == "paired"


@pytest.mark.parametrize(("code", "expected"), [
    ("١٢٣٤٥٦", "123456"),
    ("۱۲۳۴۵۶", "123456"),
    (" ١٢٣٤٥٦ ", "123456"),
    ("\u200f١٢٣٤٥٦\u200e", "123456"),
    ("\u2067۱۲۳۴۵۶\u2069", "123456"),
])
def test_pair_normalizes_arabic_and_persian_digits(tmp_path, code, expected):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        seen.append((args, kwargs))
        return Result("Successfully paired")

    engine = Engine(adb_path=adb, runner=runner)
    assert engine.pair("192.168.1.2:37123", code) == "Successfully paired"
    assert seen[0][0] == [adb, "pair", "192.168.1.2:37123"]
    assert seen[0][1]["input"] == expected + "\n"
    assert expected not in seen[0][0]


def test_connect_rejects_public_endpoint_before_invoking_adb(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        seen.append(args)
        return Result("connected")

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="نطاقات الشبكات المحلية"):
        engine.connect("8.8.8.8:5555")

    assert seen == []


def test_connect_uses_argument_array_not_shell(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    def runner(args, **kwargs):
        seen.append((args, kwargs))
        return Result("connected")
    engine = Engine(adb_path=adb, runner=runner)
    engine.connect("192.168.1.10:5555")
    assert seen[0][0] == [adb, "connect", "192.168.1.10:5555"]


@pytest.mark.parametrize("endpoint", [
    "999.1.1.1:5555", "192.168.1.1:0", "192.168.1.1:65536", "192.168.1.1:٤٢٧٣٦",
    "phone.local:5555", "192.168.1.1", "192.168.1.1:abc",
    "0.0.0.0:5555", "127.0.0.1:5555",
    "224.0.0.251:5353", "255.255.255.255:5555",
    "8.8.8.8:5555", "1.1.1.1:5555",
])
def test_endpoint_validation_rejects_invalid_ipv4_or_port(endpoint):
    with pytest.raises(MirageError):
        Engine._validate_endpoint(endpoint)


def test_endpoint_validation_allows_hotspot_private_shared_and_link_local_ranges():
    # Android hotspots commonly use RFC1918 IPv4; some tethering environments
    # may use RFC6598 shared space or IPv4 link-local.
    for endpoint in (
        "10.0.0.2:42736",
        "172.20.10.1:42736",
        "192.168.43.1:42736",
        "100.64.0.2:42736",
        "169.254.43.1:42736",
    ):
        Engine._validate_endpoint(endpoint)


def test_mdns_services_skips_non_local_or_non_unicast_endpoints(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    output = (
        "List of discovered mdns services\n"
        "bad-zero _adb-tls-connect._tcp. 0.0.0.0:42736\n"
        "bad-loopback _adb-tls-connect._tcp. 127.0.0.1:42737\n"
        "bad-multicast _adb-tls-connect._tcp. 224.0.0.251:42738\n"
        "bad-public _adb-tls-connect._tcp. 8.8.8.8:42739\n"
        "good-hotspot _adb-tls-connect._tcp. 192.168.43.1:42740\n"
    )
    engine = Engine(adb_path=adb, runner=lambda *a, **k: Result(output))
    assert engine.mdns_services()["connect"] == ["192.168.43.1:42740"]


def test_wifi_discover_connects_dynamic_endpoint_and_filters_usb(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:43821\n"
            )
        if command == ["connect", "192.168.43.1:43821"]:
            return Result("connected")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "USB123 device product:test model:Phone\n"
                "192.168.43.1:43821 device product:test model:Phone\n"
            )
        return Result()

    engine = Engine(adb_path=adb, runner=runner)
    services, devices, errors = engine.wifi_discover()
    assert services["connect"] == ["192.168.43.1:43821"]
    assert [device.serial for device in devices] == ["192.168.43.1:43821"]
    assert errors == []
    assert ["connect", "192.168.43.1:43821"] in seen



def test_wifi_discover_retries_once_after_transient_connection_refusal(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    connect_attempts = 0

    def runner(args, **kwargs):
        nonlocal connect_attempts
        command = args[1:]
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:43821\n"
            )
        if command == ["connect", "192.168.43.1:43821"]:
            connect_attempts += 1
            if connect_attempts == 1:
                return Result(stderr="failed to connect: Connection refused", returncode=1)
            return Result("connected")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "192.168.43.1:43821 device model:Phone\n"
            )
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services["connect"] == ["192.168.43.1:43821"]
    assert connect_attempts == 2
    assert [device.serial for device in devices] == ["192.168.43.1:43821"]
    assert errors == []


def test_wifi_discover_does_not_retry_non_transient_connection_error(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    connect_attempts = 0

    def runner(args, **kwargs):
        nonlocal connect_attempts
        command = args[1:]
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:43821\n"
            )
        if command == ["connect", "192.168.43.1:43821"]:
            connect_attempts += 1
            return Result(stderr="error: device unauthorized", returncode=1)
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services["connect"] == ["192.168.43.1:43821"]
    assert connect_attempts == 1
    assert devices == []
    assert errors == ["error: device unauthorized"]


def test_wifi_discover_does_not_connect_to_other_phone_when_pairing_host_differs(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "phone-a _adb-tls-pairing._tcp. 192.168.43.2:36127\n"
                "phone-b _adb-tls-connect._tcp. 192.168.43.1:42736\n"
            )
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "192.168.43.1:42736 device model:OtherPhone\n"
            )
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services["pairing"] == ["192.168.43.2:36127"]
    assert services["connect"] == ["192.168.43.1:42736"]
    assert devices == []
    assert any("عنواني IP مختلفين" in error for error in errors)
    assert not any(command and command[0] == "connect" for command in seen)


def test_wifi_discover_does_not_connect_to_multiple_paired_phones_automatically(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "phone-a _adb-tls-connect._tcp. 192.168.43.1:42736\n"
                "phone-b _adb-tls-connect._tcp. 192.168.43.2:42737\n"
            )
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services["connect"] == ["192.168.43.1:42736", "192.168.43.2:42737"]
    assert devices == []
    assert len(errors) == 1
    assert "أكثر من خدمة اتصال" in errors[0]
    assert not any(command and command[0] == "connect" for command in seen)


def test_wifi_discover_keeps_existing_wireless_device_when_mdns_fails(tmp_path):
    adb = fake_tool(tmp_path, "adb")

    def runner(args, **kwargs):
        command = args[1:]
        if command == ["mdns", "services"]:
            return Result(stderr="mDNS discovery is disabled", returncode=1)
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp device model:Phone\n"
                "USB123 device usb:1 model:Phone\n"
            )
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services == {"pairing": [], "connect": []}
    assert [device.serial for device in devices] == [
        "adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp"
    ]
    assert errors == ["mDNS discovery is disabled"]


def test_wifi_pair_and_connect_uses_advertised_dynamic_ports(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    pair_inputs = []
    mdns_calls = 0

    def runner(args, **kwargs):
        nonlocal mdns_calls
        command = args[1:]
        seen.append(command)
        if command and command[0] == "pair":
            pair_inputs.append(kwargs.get("input"))
        if command == ["mdns", "services"]:
            mdns_calls += 1
            if mdns_calls == 1:
                return Result(
                    "List of discovered mdns services\n"
                    "adb-phone _adb-tls-pairing._tcp. 192.168.43.1:36127\n"
                )
            return Result(
                "List of discovered mdns services\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:42736\n"
            )
        if command[0] == "pair":
            return Result("Successfully paired")
        if command[0] == "connect":
            return Result("connected")
        if command == ["devices", "-l"]:
            if mdns_calls < 2:
                return Result("List of devices attached\n")
            return Result(
                "List of devices attached\n"
                "192.168.43.1:42736 device product:test model:Phone\n"
            )
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    engine = Engine(adb_path=adb, runner=runner)
    devices = engine.wifi_pair_and_connect("123456", retries=2, retry_interval=0)
    assert [device.serial for device in devices] == ["192.168.43.1:42736"]
    assert ["pair", "192.168.43.1:36127"] in seen
    assert pair_inputs == ["123456\n"]
    assert ["connect", "192.168.43.1:42736"] in seen


def test_wifi_pair_and_connect_pins_retries_to_the_pairing_phone(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    mdns_calls = 0

    def runner(args, **kwargs):
        nonlocal mdns_calls
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            mdns_calls += 1
            if mdns_calls == 1:
                return Result(
                    "List of discovered mdns services\n"
                    "phone-a _adb-tls-pairing._tcp. 192.168.43.2:36127\n"
                    "phone-b _adb-tls-connect._tcp. 192.168.43.1:42736\n"
                )
            if mdns_calls == 2:
                return Result(
                    "List of discovered mdns services\n"
                    "phone-b _adb-tls-connect._tcp. 192.168.43.1:42736\n"
                )
            return Result(
                "List of discovered mdns services\n"
                "phone-a _adb-tls-connect._tcp. 192.168.43.2:43821\n"
                "phone-b _adb-tls-connect._tcp. 192.168.43.1:42736\n"
            )
        if command and command[0] == "pair":
            return Result("Successfully paired")
        if command == ["connect", "192.168.43.2:43821"]:
            return Result("connected")
        if command == ["connect", "192.168.43.1:42736"]:
            return Result("connected")
        if command == ["devices", "-l"]:
            if mdns_calls >= 3:
                return Result(
                    "List of devices attached\n"
                    "192.168.43.1:42736 device model:OtherPhone\n"
                    "192.168.43.2:43821 device model:TargetPhone\n"
                )
            return Result(
                "List of devices attached\n"
                "192.168.43.1:42736 device model:OtherPhone\n"
            )
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    devices = Engine(adb_path=adb, runner=runner).wifi_pair_and_connect(
        "123456", retries=2, retry_interval=0
    )

    assert [device.serial for device in devices] == ["192.168.43.2:43821"]
    assert ["pair", "192.168.43.2:36127"] in seen
    assert ["connect", "192.168.43.2:43821"] in seen
    assert ["connect", "192.168.43.1:42736"] not in seen


def test_wifi_pair_refuses_ambiguous_pairing_services_without_sending_code(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "adb-phone-a _adb-tls-pairing._tcp. 192.168.43.1:36127\n"
                "adb-phone-b _adb-tls-pairing._tcp. 192.168.43.2:36227\n"
                "adb-phone-c _adb-tls-connect._tcp. 192.168.43.3:42736\n"
            )
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="أكثر من خدمة اقتران"):
        engine.wifi_pair_and_connect("123456", retries=1, retry_interval=0)

    assert not any(command and command[0] == "pair" for command in seen)
    assert not any(command and command[0] == "connect" for command in seen)


def test_wifi_pair_requires_android_pairing_service(tmp_path):
    adb = fake_tool(tmp_path, "adb")

    def runner(args, **kwargs):
        if args[1:] == ["mdns", "services"]:
            return Result("List of discovered mdns services\n")
        if args[1:] == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="لم تظهر خدمة الاقتران"):
        engine.wifi_pair_and_connect("123456", retries=1, retry_interval=0)


def test_stream_defaults_to_native_capture_and_balanced_high_quality(tmp_path):
    scrcpy = fake_tool(tmp_path, "scrcpy")
    seen = []
    class Proc:
        pid = 42
    def popen(args, **kwargs):
        seen.append((args, kwargs))
        return Proc()
    engine = Engine(scrcpy_path=scrcpy, popen=popen)
    proc = engine.stream("ABC")
    assert proc.pid == 42
    assert seen[0][0] == [
        scrcpy, "--serial", "ABC", "--video-codec", "h264",
        "--max-fps", "60", "--video-bit-rate", "40M", "--stay-awake"
    ]
    assert "--max-size" not in seen[0][0]
    assert seen[0][1]["shell"] is False


def test_stream_allows_explicit_source_size_cap_when_requested(tmp_path):
    scrcpy = fake_tool(tmp_path, "scrcpy")
    seen = []
    engine = Engine(scrcpy_path=scrcpy, popen=lambda args, **kwargs: seen.append(args))
    engine.stream(max_size=1920)
    assert "--max-size" in seen[0]
    assert seen[0][seen[0].index("--max-size") + 1] == "1920"


def test_cli_stream_defaults_are_quality_preserving():
    args = build_parser().parse_args(["stream"])
    assert args.codec == "h264"
    assert args.max_fps == 60
    assert args.bit_rate == "40M"
    assert args.max_size is None


@pytest.mark.parametrize("kwargs", [
    {"codec": "bad"}, {"max_fps": 0}, {"max_fps": 241},
    {"bit_rate": "16 M"}, {"max_size": 100}
])
def test_stream_rejects_invalid_options(tmp_path, kwargs):
    engine = Engine(scrcpy_path=fake_tool(tmp_path, "scrcpy"), popen=lambda *a, **k: None)
    with pytest.raises(MirageError):
        engine.stream(**kwargs)


def test_missing_adb_is_actionable():
    engine = Engine(adb_path="/definitely/missing/adb")
    with pytest.raises(MirageError, match="ADB"):
        engine.devices()


def test_stream_latency_buffer_and_fps_diagnostics(tmp_path):
    scrcpy = fake_tool(tmp_path, "scrcpy")
    seen = []
    engine = Engine(scrcpy_path=scrcpy, popen=lambda args, **kwargs: seen.append(args))
    engine.stream("ABC", video_buffer_ms=25, print_fps=True)
    assert "--video-buffer" in seen[0]
    assert seen[0][seen[0].index("--video-buffer") + 1] == "25"
    assert "--print-fps" in seen[0]


def test_stream_rejects_invalid_video_buffer(tmp_path):
    engine = Engine(scrcpy_path=fake_tool(tmp_path, "scrcpy"), popen=lambda *a, **k: None)
    with pytest.raises(MirageError):
        engine.stream(video_buffer_ms=501)

def test_cli_exposes_buffer_and_fps_switches():
    args = build_parser().parse_args(["stream", "--video-buffer-ms", "25", "--print-fps"])
    assert args.video_buffer_ms == 25
    assert args.print_fps is True


@pytest.mark.parametrize("kwargs", [
    {"bit_rate": "abc"}, {"bit_rate": "40 M"}, {"max_size": 0}
])
def test_stream_rejects_malformed_bitrate_and_size(tmp_path, kwargs):
    engine = Engine(scrcpy_path=fake_tool(tmp_path, "scrcpy"), popen=lambda *a, **k: None)
    with pytest.raises(MirageError):
        engine.stream(**kwargs)

def test_stream_forwards_diagnostic_log_handles(tmp_path):
    scrcpy = fake_tool(tmp_path, "scrcpy")
    output = object()
    error = object()
    seen = {}
    def popen(args, **kwargs):
        seen.update(kwargs)
        return object()
    Engine(scrcpy_path=scrcpy, popen=popen).stream(
        "ABC", print_fps=True, stdout=output, stderr=error
    )
    assert seen["stdout"] is output
    assert seen["stderr"] is error

@pytest.mark.parametrize(("serial", "expected"), [
    ("192.168.43.1:42736", True),
    ("169.254.43.1:42736", True),
    ("adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp", True),
    ("USB-adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp", False),
    ("adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp-extra", False),
    ("adb-CP36T1043200729._adb-tls-connect._tcp", False),
    ("CP36T1043200729", False),
    ("USB123", False),
    ("USB:SERIAL", False),
    ("ABC:123", False),
    ("192.168.43.1:notaport", False),
    ("127.0.0.1:5555", False),
    ("8.8.8.8:5555", False),
])
def test_wireless_device_recognizes_tcp_and_mdns_serials(serial, expected):
    assert Engine.is_wireless_device(Device(serial, "device")) is expected


def test_wifi_discover_keeps_mDNS_serials_and_excludes_usb(tmp_path):
    adb = fake_tool(tmp_path, "adb")

    def runner(args, **kwargs):
        command = args[1:]
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:42736\n"
            )
        if command == ["connect", "192.168.43.1:42736"]:
            return Result("connected to 192.168.43.1:42736")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp device product:test model:Phone\n"
                "CP36T1043200729 device usb:1 product:test model:Phone\n"
            )
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()
    assert services["connect"] == ["192.168.43.1:42736"]
    assert [device.serial for device in devices] == [
        "adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp"
    ]
    assert errors == []

def test_wifi_pair_and_connect_reports_last_adb_connection_error(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    mdns_calls = 0

    def runner(args, **kwargs):
        nonlocal mdns_calls
        command = args[1:]
        if command == ["mdns", "services"]:
            mdns_calls += 1
            if mdns_calls == 1:
                return Result(
                    "List of discovered mdns services\n"
                    "adb-phone _adb-tls-pairing._tcp. 192.168.43.1:36127\n"
                )
            return Result(
                "List of discovered mdns services\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:42736\n"
            )
        if command[0] == "pair":
            return Result("Successfully paired")
        if command[0] == "connect":
            return Result(stderr="failed to connect: Connection refused", returncode=1)
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="Connection refused"):
        engine.wifi_pair_and_connect("123456", retries=2, retry_interval=0)

def test_wifi_pair_and_connect_preserves_mdns_discovery_error(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        seen.append(args[1:])
        if args[1:] == ["mdns", "services"]:
            return Result(stderr="mDNS discovery unavailable: network browse failed", returncode=1)
        if args[1:] == ["devices", "-l"]:
            return Result("List of devices attached\n")
        if args[1:2] == ["pair"]:
            pytest.fail("pair must not run when no pairing service was discovered")
        return Result()

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="mDNS discovery unavailable: network browse failed"):
        engine.wifi_pair_and_connect("123456")
    assert ["pair", "192.168.43.1:37123"] not in seen

def test_wifi_discover_reports_adb_mdns_backend_when_browsing_fails(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result(stderr="mDNS discovery unavailable: network browse failed", returncode=1)
        if command == ["mdns", "check"]:
            return Result("mdns daemon version [Openscreen discovery 0.0.0]")
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services == {"pairing": [], "connect": []}
    assert devices == []
    assert len(errors) == 1
    assert "network browse failed" in errors[0]
    assert "mdns daemon version [Openscreen discovery 0.0.0]" in errors[0]
    assert seen[:3] == [["mdns", "services"], ["mdns", "check"], ["devices", "-l"]]


def test_wifi_discover_diagnoses_successful_empty_mdns_browse(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result("List of discovered mdns services\n")
        if command == ["mdns", "check"]:
            return Result("mdns daemon version [Openscreen discovery 0.0.0]")
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover()

    assert services == {"pairing": [], "connect": []}
    assert devices == []
    assert len(errors) == 1
    assert "لم تصل أي خدمة Android عبر mDNS" in errors[0]
    assert "mdns daemon version [Openscreen discovery 0.0.0]" in errors[0]
    assert seen == [["mdns", "services"], ["mdns", "check"], ["devices", "-l"]]


def test_wifi_pair_retry_checks_empty_mdns_backend_only_on_final_attempt(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    mdns_calls = 0

    def runner(args, **kwargs):
        nonlocal mdns_calls
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            mdns_calls += 1
            if mdns_calls == 1:
                return Result(
                    "List of discovered mdns services\n"
                    "adb-phone _adb-tls-pairing._tcp. 192.168.43.1:36127\n"
                )
            return Result("List of discovered mdns services\n")
        if command[0] == "pair":
            return Result("Successfully paired")
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        if command == ["mdns", "check"]:
            return Result("mdns daemon version [Openscreen discovery 0.0.0]")
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="لم تصل أي خدمة Android عبر mDNS"):
        engine.wifi_pair_and_connect("123456", retries=2, retry_interval=0)

    assert seen.count(["mdns", "check"]) == 1
    assert seen.count(["mdns", "services"]) == 3

def test_wifi_pair_retry_defers_failed_mdns_backend_check_until_final_attempt(tmp_path, monkeypatch):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    mdns_calls = 0

    def runner(args, **kwargs):
        nonlocal mdns_calls
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            mdns_calls += 1
            if mdns_calls == 1:
                return Result(
                    "List of discovered mdns services\n"
                    "adb-phone _adb-tls-pairing._tcp. 192.168.43.1:36127\n"
                )
            return Result(stderr="mDNS discovery unavailable: network browse failed", returncode=1)
        if command[0] == "pair":
            return Result("Successfully paired")
        if command == ["mdns", "check"]:
            return Result("mdns daemon version [Openscreen discovery 0.0.0]")
        if command == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    monkeypatch.setattr("mirage_link.engine.time.sleep", lambda _seconds: None)
    engine = Engine(adb_path=adb, runner=runner)

    with pytest.raises(MirageError, match="network browse failed") as exc_info:
        engine.wifi_pair_and_connect("123456", retries=2, retry_interval=0)

    assert seen.count(["mdns", "services"]) == 3
    assert seen.count(["mdns", "check"]) == 1
    # The backend diagnostic is deferred until after the final failed browse.
    service_positions = [i for i, command in enumerate(seen) if command == ["mdns", "services"]]
    assert seen.index(["mdns", "check"]) > service_positions[-1]
    assert "mdns daemon version [Openscreen discovery 0.0.0]" in str(exc_info.value)


def test_wifi_manual_connect_uses_android_dynamic_endpoint_without_pairing(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append((command, kwargs))
        if command == ["connect", "192.168.43.1:42736"]:
            return Result("connected to 192.168.43.1:42736")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "192.168.43.1:42736 device model:Phone\n"
            )
        return Result()

    devices = Engine(adb_path=adb, runner=runner).wifi_connect_manual(
        "192.168.43.1:42736"
    )

    assert [device.serial for device in devices] == ["192.168.43.1:42736"]
    assert [item[0] for item in seen] == [
        ["connect", "192.168.43.1:42736"],
        ["devices", "-l"],
    ]


def test_wifi_manual_first_pair_uses_dynamic_endpoints_and_stdin_code(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append((command, kwargs))
        if command[0] == "pair":
            return Result("Successfully paired")
        if command == ["connect", "192.168.43.1:42736"]:
            return Result("connected to 192.168.43.1:42736")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "192.168.43.1:42736 device model:Phone\n"
            )
        return Result()

    devices = Engine(adb_path=adb, runner=runner).wifi_connect_manual(
        "١٩٢.١٦٨.٤٣.١:٤٢٧٣٦",
        pairing_endpoint="١٩٢.١٦٨.٤٣.١:٣٦١٢٧",
        code="١٢٣٤٥٦",
    )

    assert [device.serial for device in devices] == ["192.168.43.1:42736"]
    pair_call = next(item for item in seen if item[0][0] == "pair")
    assert pair_call[0] == ["pair", "192.168.43.1:36127"]
    assert pair_call[1]["input"] == "123456\n"
    assert "123456" not in pair_call[0]
    assert ["connect", "192.168.43.1:42736"] in [item[0] for item in seen]


@pytest.mark.parametrize("digits", ["٠١٢٣٤٥٦٧٨٩", "۰۱۲۳۴۵۶۷۸۹"])
def test_wifi_manual_connect_normalizes_arabic_and_persian_endpoint_digits(
    tmp_path, digits
):
    adb = fake_tool(tmp_path, "adb")
    seen = []
    endpoint = "\u200f" + "192.168.43.1:42736".translate(str.maketrans("0123456789", digits)) + "\u200e"

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["connect", "192.168.43.1:42736"]:
            return Result("connected to 192.168.43.1:42736")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\n"
                "192.168.43.1:42736 device model:Phone\n"
            )
        return Result()

    devices = Engine(adb_path=adb, runner=runner).wifi_connect_manual(endpoint)

    assert [device.serial for device in devices] == ["192.168.43.1:42736"]
    assert seen == [
        ["connect", "192.168.43.1:42736"],
        ["devices", "-l"],
    ]


def test_wifi_manual_pair_rejects_different_phone_addresses_before_adb(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        seen.append(args[1:])
        return Result("unexpected")

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="عنوان IP نفسه"):
        engine.wifi_connect_manual(
            "192.168.43.1:42736",
            pairing_endpoint="192.168.43.2:36127",
            code="123456",
        )

    assert seen == []


@pytest.mark.parametrize(
    ("pairing_endpoint", "code"),
    [
        ("192.168.43.1:36127", None),
        (None, "123456"),
    ],
)
def test_wifi_manual_pair_requires_endpoint_and_code_together(
    tmp_path, pairing_endpoint, code
):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        seen.append(args[1:])
        return Result("unexpected")

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="عنوان الاقتران ورمز Android معاً"):
        engine.wifi_connect_manual(
            "192.168.43.1:42736",
            pairing_endpoint=pairing_endpoint,
            code=code,
        )

    assert seen == []


def test_wifi_manual_connect_requires_selected_endpoint_to_be_ready(tmp_path):
    adb = fake_tool(tmp_path, "adb")

    def runner(args, **kwargs):
        if args[1:] == ["connect", "192.168.43.1:42736"]:
            return Result("connected to 192.168.43.1:42736")
        if args[1:] == ["devices", "-l"]:
            return Result("List of devices attached\n")
        return Result()

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="لم يظهر كجهاز جاهز"):
        engine.wifi_connect_manual("192.168.43.1:42736")

@pytest.mark.parametrize("code", ["12a456", "123", "1234567890123", "１２３４５６"])
def test_wifi_pair_and_connect_rejects_invalid_code_before_network_commands(tmp_path, code):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        seen.append(args[1:])
        return Result("unexpected command")

    engine = Engine(adb_path=adb, runner=runner)
    with pytest.raises(MirageError, match="رمز الاقتران"):
        engine.wifi_pair_and_connect(code, retries=1, retry_interval=0)

    assert seen == []



def test_wifi_discover_keeps_selected_phone_when_adb_uses_mdns_serial(tmp_path):
    adb = fake_tool(tmp_path, "adb")
    seen = []

    def runner(args, **kwargs):
        command = args[1:]
        seen.append(command)
        if command == ["mdns", "services"]:
            return Result(
                "List of discovered mdns services\\n"
                "adb-phone _adb-tls-pairing._tcp. 192.168.43.1:36127\\n"
                "adb-phone _adb-tls-connect._tcp. 192.168.43.1:42736\\n"
            )
        if command == ["connect", "192.168.43.1:42736"]:
            return Result("connected to 192.168.43.1:42736")
        if command == ["devices", "-l"]:
            return Result(
                "List of devices attached\\n"
                "adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp "
                "device product:test model:Phone\\n"
                "USB123 device usb:1 product:test model:Phone\\n"
            )
        return Result()

    services, devices, errors = Engine(adb_path=adb, runner=runner).wifi_discover(
        expected_host="192.168.43.1"
    )

    assert services["pairing"] == ["192.168.43.1:36127"]
    assert services["connect"] == ["192.168.43.1:42736"]
    assert [device.serial for device in devices] == [
        "adb-CP36T1043200729-QXjCrW._adb-tls-connect._tcp"
    ]
    assert ["connect", "192.168.43.1:42736"] in seen
    assert errors == []
