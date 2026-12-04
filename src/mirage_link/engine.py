"""Safe subprocess orchestration for ADB and scrcpy.

No shell is used. The streaming implementation is delegated to scrcpy's
Android MediaCodec capture/encode and desktop decode pipeline.
"""
from __future__ import annotations

import ipaddress
import os
import re
import time
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


# Android Wireless Debugging is a LAN feature. Accept common hotspot/LAN
# ranges, including RFC1918, IPv4 link-local, and RFC6598 shared space.
_WIFI_ENDPOINT_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("100.64.0.0/10"),
)


class MirageError(RuntimeError):
    """Expected, user-facing MIRAGE LINK error."""


@dataclass(frozen=True)
class Device:
    serial: str
    state: str
    details: str = ""


@dataclass(frozen=True)
class ToolPaths:
    adb: str
    scrcpy: str


def resolve_tool(name: str, explicit: str | None = None) -> str | None:
    candidates = [explicit, os.environ.get("MIRAGE_ADB" if name == "adb" else "MIRAGE_SCRCPY")]
    executable = "adb.exe" if name == "adb" and os.name == "nt" else name
    executable_scrcpy = "scrcpy.exe" if name == "scrcpy" and os.name == "nt" else name
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    return shutil.which(executable) or shutil.which(executable_scrcpy)


class Engine:
    def __init__(self, adb_path: str | None = None, scrcpy_path: str | None = None,
                 runner=subprocess.run, popen=subprocess.Popen):
        self.adb = resolve_tool("adb", adb_path)
        self.scrcpy = resolve_tool("scrcpy", scrcpy_path)
        self._run = runner
        self._popen = popen

    def _require(self, value: str | None, name: str) -> str:
        if not value:
            raise MirageError(f"لم يتم العثور على {name}. ثبّته أو عيّن مساره في PATH أو متغير البيئة.")
        return value

    def command(self, args: Sequence[str], timeout: int = 20,
                input_text: str | None = None) -> str:
        adb = self._require(self.adb, "ADB")
        run_kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "check": False,
        }
        if input_text is not None:
            run_kwargs["input"] = input_text
        try:
            result = self._run([adb, *args], **run_kwargs)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MirageError(f"تعذر تنفيذ ADB: {exc}") from exc
        output = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            raise MirageError(output.strip() or f"فشل ADB برمز {result.returncode}")
        return output.strip()

    def devices(self) -> list[Device]:
        output = self.command(["devices", "-l"])
        found: list[Device] = []
        for line in output.splitlines()[1:]:
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] != "*":
                found.append(Device(parts[0], parts[1], " ".join(parts[2:])))
        return found

    def mdns_services(self) -> dict[str, list[str]]:
        """Discover Android 11+ wireless debugging endpoints advertised on the LAN."""
        output = self.command(["mdns", "services"], timeout=15)
        services: dict[str, list[str]] = {"pairing": [], "connect": []}
        for line in output.splitlines():
            match = re.search(
                r"(_adb-tls-(pairing|connect)\._tcp\.?)\s+((?:\d{1,3}\.){3}\d{1,3}:\d{1,5})",
                line,
                re.IGNORECASE,
            )
            if match:
                kind = "pairing" if match.group(2).lower() == "pairing" else "connect"
                endpoint = match.group(3)
                try:
                    self._validate_endpoint(endpoint)
                except MirageError:
                    continue
                if endpoint not in services[kind]:
                    services[kind].append(endpoint)
        return services

    def pair(self, endpoint: str, code: str) -> str:
        self._validate_endpoint(endpoint)
        normalized_code = self._normalize_pairing_code(code)
        # ADB supports an interactive pairing prompt. Send the temporary code
        # through stdin instead of exposing it in the process command line.
        return self.command(
            ["pair", endpoint],
            timeout=45,
            input_text=f"{normalized_code}\n",
        )

    def connect(self, endpoint: str) -> str:
        self._validate_endpoint(endpoint)
        return self.command(["connect", endpoint], timeout=30)

    @staticmethod
    def _endpoint_host(endpoint: str) -> str | None:
        """Return the IPv4 host part of an ADB endpoint or serial."""
        if not isinstance(endpoint, str) or endpoint.count(":") != 1:
            return None
        return endpoint.rsplit(":", 1)[0]

    @staticmethod
    def is_wireless_device(device: Device) -> bool:
        """Recognize validated IP:port serials and ADB's mDNS TLS service serials."""
        serial = device.serial.lower()
        # ADB mDNS serials have a generated "adb-<device>-<instance>" prefix
        # and the service suffix. Match the complete form so an unrelated
        # USB serial containing this text cannot be classified as wireless.
        if re.fullmatch(r"adb-[^\s]+-[^\s]+\._adb-tls-connect\._tcp", serial):
            return True
        try:
            Engine._validate_endpoint(device.serial)
        except MirageError:
            return False
        return True

    @staticmethod
    def _is_transient_wifi_connect_error(error: MirageError) -> bool:
        """Return whether an ADB connect failure is likely caused by timing/network readiness."""
        message = str(error).casefold()
        return any(
            marker in message
            for marker in (
                "connection refused",
                "actively refused",
                "timed out",
                "timeout",
                "no route to host",
                "network is unreachable",
                "host is unreachable",
                "temporary failure",
            )
        )

    def _connect_discovered_endpoint(self, endpoint: str) -> str:
        """Retry one transient connection failure for a single mDNS-selected phone."""
        try:
            return self.connect(endpoint)
        except MirageError as first_error:
            if not self._is_transient_wifi_connect_error(first_error):
                raise
            time.sleep(0.35)
            try:
                return self.connect(endpoint)
            except MirageError as retry_error:
                raise MirageError(
                    f"{retry_error}؛ فشلت إعادة المحاولة مرة واحدة بعد الخطأ الأول: {first_error}"
                ) from retry_error

    def wifi_discover(
        self, *, diagnose_empty: bool = True, diagnose_failure: bool = True,
        expected_host: str | None = None,
    ) -> tuple[dict[str, list[str]], list[Device], list[str]]:
        """Discover and connect Android wireless-debugging devices without USB."""
        errors: list[str] = []
        try:
            services = self.mdns_services()
        except MirageError as exc:
            # An already paired wireless device may remain available in ADB
            # even when mDNS browsing is unavailable on this Windows/network setup.
            services = {"pairing": [], "connect": []}
            if diagnose_failure:
                # Check the local ADB mDNS backend after a failed browse. During
                # short pairing polls, defer this extra process until the final
                # attempt so repeated discovery failures do not add avoidable delay.
                try:
                    mdns_status = self.command(["mdns", "check"], timeout=5)
                except MirageError as check_exc:
                    errors.append(
                        f"{exc}؛ تعذر فحص مكوّن mDNS في ADB: {check_exc}"
                    )
                else:
                    if mdns_status:
                        backend_line = mdns_status.splitlines()[0][:160]
                        errors.append(
                            f"{exc}؛ حالة مكوّن mDNS في ADB: {backend_line}"
                        )
                    else:
                        errors.append(str(exc))
            else:
                errors.append(str(exc))
        else:
            # A successful browse with zero services is different from a failed
            # ADB command. Check the local backend once so the UI can distinguish
            # "ADB mDNS is unavailable" from "no phone service reached this PC".
            if diagnose_empty and not services["pairing"] and not services["connect"]:
                try:
                    mdns_status = self.command(["mdns", "check"], timeout=5)
                except MirageError as check_exc:
                    errors.append(
                        "لم يُعلن mDNS أي خدمة، وتعذر فحص مكوّن mDNS المحلي في ADB: "
                        f"{check_exc}"
                    )
                else:
                    backend_line = mdns_status.splitlines()[0][:160] if mdns_status else ""
                    if backend_line:
                        errors.append(
                            "لم تصل أي خدمة Android عبر mDNS رغم استجابة مكوّن ADB المحلي "
                            f"({backend_line}). تأكد من تفعيل «تصحيح أخطاء Wi-Fi»، "
                            "وافتح نافذة «الإقران باستخدام رمز» في المرة الأولى. "
                            "إذا استمر غياب الخدمات فقد تمنع نقطة الاتصال تبادل mDNS بين الأجهزة."
                        )
                    else:
                        errors.append(
                            "لم يُعلن mDNS أي خدمة Android، كما لم يُرجع فحص المكوّن المحلي معلومات."
                        )
        pairing_services = services["pairing"]
        ambiguous_pairing = expected_host is None and len(pairing_services) > 1
        target_host = expected_host
        target_connect_endpoint: str | None = None
        if target_host is None and len(pairing_services) == 1:
            target_host = self._endpoint_host(pairing_services[0])

        if ambiguous_pairing:
            errors.append(
                "اكتُشفت أكثر من خدمة اقتران على الشبكة؛ لم يُنشأ اتصال تلقائي "
                "ولم تُعرض أجهزة أخرى حتى لا يُختار هاتف غير مقصود. "
                "أغلق نوافذ الاقتران على الهواتف الأخرى ثم أعد الاكتشاف."
            )
        elif target_host is not None:
            # A visible pairing window identifies the intended phone. Keep
            # discovery pinned to that IP so another paired phone cannot be
            # connected just because it is the only connect service advertised.
            matching_connect = [
                endpoint for endpoint in services["connect"]
                if self._endpoint_host(endpoint) == target_host
            ]
            if len(matching_connect) == 1:
                target_connect_endpoint = matching_connect[0]
                try:
                    self._connect_discovered_endpoint(target_connect_endpoint)
                except MirageError as exc:
                    errors.append(str(exc))
            elif len(matching_connect) > 1:
                errors.append(
                    "اكتُشفت أكثر من خدمة اتصال على عنوان الهاتف المستهدف؛ "
                    "لم ينفذ اتصال تلقائي لتجنب اختيار منفذ غير مقصود."
                )
            elif services["connect"]:
                errors.append(
                    "ظهرت خدمة الاقتران وخدمة الاتصال على عنواني IP مختلفين. "
                    "لم يتصل MIRAGE LINK بالهاتف الآخر تلقائياً."
                )
        elif len(services["connect"]) == 1:
            # With no active pairing target, a single advertised connect
            # service is an unambiguous wireless target.
            try:
                self._connect_discovered_endpoint(services["connect"][0])
            except MirageError as exc:
                errors.append(str(exc))
        elif len(services["connect"]) > 1:
            errors.append(
                "اكتُشفت أكثر من خدمة اتصال لهواتف مقترنة على الشبكة. "
                "لم يُنشأ اتصال تلقائي بأي هاتف لتجنب الاتصال بأجهزة غير مقصودة. "
                "أوقف تصحيح الأخطاء اللاسلكي مؤقتاً على الهواتف الأخرى، "
                "واترك الهاتف المطلوب فقط ثم أعد الاكتشاف."
            )
        devices = [
            device for device in self.devices()
            if device.state == "device" and self.is_wireless_device(device)
        ]
        if ambiguous_pairing:
            devices = []
        elif target_host is not None:
            # ADB may expose a paired Wi-Fi device under its mDNS TLS serial
            # instead of IP:port. When exactly one connect service was selected
            # for the pairing host, that service is the safe correlation key.
            devices = [
                device for device in devices
                if self._endpoint_host(device.serial) == target_host
                or (
                    target_connect_endpoint is not None
                    and re.fullmatch(
                        r"adb-[^\\s]+-[^\\s]+\\._adb-tls-connect\\._tcp",
                        device.serial,
                        re.IGNORECASE,
                    )
                )
            ]
        return services, devices, errors

    def wifi_connect_manual(
        self,
        connect_endpoint: str,
        *,
        pairing_endpoint: str | None = None,
        code: str | None = None,
    ) -> list[Device]:
        """Use Android-displayed dynamic endpoints only as an explicit mDNS fallback."""
        # Android settings may display digits using the Arabic or Persian
        # numeral systems. Normalize only user-entered endpoints before
        # validation and ADB invocation; discovered ADB output is unchanged.
        if isinstance(connect_endpoint, str):
            connect_endpoint = self._normalize_localized_digits(connect_endpoint)
        if isinstance(pairing_endpoint, str):
            pairing_endpoint = self._normalize_localized_digits(pairing_endpoint)
        self._validate_endpoint(connect_endpoint)
        if (pairing_endpoint is None) != (code is None):
            raise MirageError(
                "للاقتران الأول، أدخل عنوان الاقتران ورمز Android معاً؛ "
                "أما الهاتف المقترن سابقاً فلا يحتاج إلى رمز."
            )

        if pairing_endpoint is not None:
            self._validate_endpoint(pairing_endpoint)
            pairing_host = pairing_endpoint.rsplit(":", 1)[0]
            connect_host = connect_endpoint.rsplit(":", 1)[0]
            if pairing_host != connect_host:
                raise MirageError(
                    "يجب أن يشير عنوانا الاقتران والاتصال إلى عنوان IP نفسه للهاتف."
                )
            self.pair(pairing_endpoint, code or "")

        self._connect_discovered_endpoint(connect_endpoint)
        devices = [
            device
            for device in self.devices()
            if device.state == "device"
            and device.serial == connect_endpoint
            and self.is_wireless_device(device)
        ]
        if not devices:
            raise MirageError(
                "أرسل ADB أمر الاتصال إلى العنوان المحدد، لكن الهاتف لم يظهر كجهاز جاهز. "
                "تحقق من عنوان الاتصال والمنفذ الظاهرين في Android ثم أعد المحاولة."
            )
        return devices

    def wifi_pair_and_connect(
        self, code: str, retries: int = 16, retry_interval: float = 0.5
    ) -> list[Device]:
        """Pair once using Android's temporary code, then discover its dynamic connect port."""
        normalized_code = self._normalize_pairing_code(code)
        if not isinstance(retries, int) or not 1 <= retries <= 60:
            raise MirageError("عدد محاولات الاتصال يجب أن يكون بين 1 و60.")
        if not isinstance(retry_interval, (int, float)) or not 0 <= retry_interval <= 5:
            raise MirageError("فاصل المحاولات يجب أن يكون بين 0 و5 ثوانٍ.")

        services, devices, errors = self.wifi_discover()
        if len(services["pairing"]) > 1:
            raise MirageError(
                "اكتُشفت أكثر من خدمة اقتران على الشبكة. حفاظاً على أمان رمز Android، "
                "لم يُرسل الرمز لأي جهاز. أغلق نافذة الإقران على الأجهزة الأخرى، "
                "واترك نافذة الهاتف المطلوب مفتوحة، ثم أعد المحاولة."
            )
        if not services["pairing"]:
            if devices:
                return devices
            message = (
                "لم تظهر خدمة الاقتران. فعّل «تصحيح أخطاء USB اللاسلكي» "
                "وافتح «الإقران باستخدام رمز» على الهاتف، ثم أعد المحاولة."
            )
            if errors:
                # Preserve the underlying ADB/mDNS diagnostic so the user can
                # distinguish a network discovery failure from a closed pairing screen.
                detail = errors[-1].strip()
                if detail:
                    message += f"\nتفاصيل اكتشاف mDNS: {detail[:300]}"
            raise MirageError(message)

        pairing_endpoint = services["pairing"][0]
        pairing_host = self._endpoint_host(pairing_endpoint)
        if devices:
            return devices

        last_errors = errors
        self.pair(pairing_endpoint, normalized_code)
        for attempt in range(retries):
            time.sleep(retry_interval)
            # Avoid spawning an extra ADB process on every short retry. If the
            # device still has not appeared, diagnose an empty browse once at
            # the final attempt so the user receives a useful last explanation.
            _services, devices, errors = self.wifi_discover(
                diagnose_empty=(attempt == retries - 1),
                diagnose_failure=(attempt == retries - 1),
                expected_host=pairing_host,
            )
            if devices:
                return devices
            if errors:
                last_errors = errors

        detail = f" آخر تفاصيل ADB: {last_errors[-1]}" if last_errors else ""
        raise MirageError(
            "تم إرسال طلب الاقتران، لكن لم يظهر اتصال الهاتف. "
            "ارجع إلى شاشة «تصحيح أخطاء USB اللاسلكي» الرئيسية، "
            "وتأكد أن الهاتف والكمبيوتر على الشبكة نفسها."
            f"{detail}"
        )

    def tcpip(self, port: int = 5555, serial: str | None = None) -> str:
        if not 1024 <= port <= 65535:
            raise MirageError("رقم المنفذ يجب أن يكون بين 1024 و65535.")
        args = (["-s", serial] if serial else []) + ["tcpip", str(port)]
        return self.command(args, timeout=30)

    @staticmethod
    def _normalize_localized_digits(value: str) -> str:
        """Normalize localized numerals and invisible RTL marks in copied text."""
        digit_translation = str.maketrans(
            "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹",
            "01234567890123456789",
        )
        # Arabic/RTL interfaces may surround copied endpoints or pairing codes
        # with directional formatting marks. Remove only these known controls;
        # the endpoint validator and pairing-code format check remain strict.
        bidi_controls = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        return value.translate(str.maketrans("", "", bidi_controls)).strip().translate(digit_translation)

    @staticmethod
    def _normalize_pairing_code(code: str) -> str:
        """Normalize localized digits and reject invalid codes before network activity."""
        normalized = Engine._normalize_localized_digits(code) if isinstance(code, str) else ""
        if not re.fullmatch(r"[0-9]{4,12}", normalized):
            raise MirageError("رمز الاقتران يجب أن يكون من 4 إلى 12 رقماً كما يظهر على الهاتف.")
        return normalized

    @staticmethod
    def _validate_endpoint(endpoint: str) -> None:
        if not isinstance(endpoint, str) or endpoint.count(":") != 1:
            raise MirageError("عنوان الهاتف المكتشف غير صالح.")
        host, port = endpoint.rsplit(":", 1)
        try:
            address = ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError as exc:
            raise MirageError("عنوان IP المكتشف غير صالح.") from exc
        # Wireless debugging is a local-network feature. Accept private,
        # link-local, and shared hotspot ranges, but never let an mDNS
        # advertisement direct ADB to a public Internet address.
        if (
            address.is_unspecified
            or address.is_loopback
            or address.is_multicast
            or address == ipaddress.IPv4Address("255.255.255.255")
            or not any(address in network for network in _WIFI_ENDPOINT_NETWORKS)
        ):
            raise MirageError("عنوان IP المكتشف ليس ضمن نطاقات الشبكات المحلية المسموح بها.")
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise MirageError("رقم المنفذ المكتشف غير صالح.")

    def stream(self, serial: str | None = None, codec: str = "h264",
               max_fps: int = 60, bit_rate: str = "40M",
               fullscreen: bool = False, max_size: int | None = None,
               video_buffer_ms: int = 0, print_fps: bool = False,
               stdout=None, stderr=None, extra_args: Sequence[str] = ()) -> subprocess.Popen:
        """Start a source-resolution stream with a high-quality bitrate with additional compression headroom.

        max_size is intentionally omitted by default: scrcpy then captures the
        device's native display size. Upscaling the desktop window cannot create
        additional source detail, so MIRAGE LINK does not mislabel it as 4K/8K.
        """
        scrcpy = self._require(self.scrcpy, "scrcpy")
        if codec not in {"auto", "h264", "h265"}:
            raise MirageError("الترميز المتاح: auto أو h264 أو h265.")
        if not 1 <= max_fps <= 240:
            raise MirageError("معدل الإطارات يجب أن يكون بين 1 و240.")
        if not isinstance(bit_rate, str) or not re.fullmatch(r"[1-9][0-9]*(?:[KMG])?", bit_rate, re.IGNORECASE):
            raise MirageError("قيمة معدل البت غير صالحة، مثال: 40M أو 24000K.")
        if not 0 <= video_buffer_ms <= 500:
            raise MirageError("مخزن الفيديو يجب أن يكون بين 0 و500 مللي ثانية.")
        args: list[str] = []
        if serial:
            args += ["--serial", serial]
        if codec != "auto":
            args += ["--video-codec", codec]
        args += ["--max-fps", str(max_fps), "--video-bit-rate", bit_rate, "--stay-awake"]
        if fullscreen:
            args.append("--fullscreen")
        if video_buffer_ms:
            args += ["--video-buffer", str(video_buffer_ms)]
        if print_fps:
            args.append("--print-fps")
        if max_size is not None:
            if not 240 <= max_size <= 8192:
                raise MirageError("الحد الأقصى للحجم يجب أن يكون بين 240 و8192.")
            args += ["--max-size", str(max_size)]
        args.extend(extra_args)
        try:
            return self._popen([scrcpy, *args], shell=False, stdout=stdout, stderr=stderr)
        except OSError as exc:
            raise MirageError(f"تعذر تشغيل scrcpy: {exc}") from exc

    def doctor(self) -> dict[str, str]:
        report = {
            "ADB": self.adb or "غير موجود",
            "scrcpy": self.scrcpy or "غير موجود",
        }
        if self.adb:
            try:
                report["إصدار ADB"] = self.command(["version"]).splitlines()[0]
                report["الأجهزة"] = str(len(self.devices()))
            except MirageError as exc:
                report["فحص ADB"] = str(exc)
        if self.scrcpy:
            try:
                result = self._run([self.scrcpy, "--version"], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=10, check=False)
                report["إصدار scrcpy"] = ((result.stdout or result.stderr).strip().splitlines() or ["غير معروف"])[0]
            except (OSError, subprocess.TimeoutExpired) as exc:
                report["فحص scrcpy"] = str(exc)
        return report
