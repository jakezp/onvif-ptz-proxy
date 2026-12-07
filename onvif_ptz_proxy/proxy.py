#!/usr/bin/env python3
"""Multi-camera ONVIF PTZ compatibility & Frigate autotracking emulation proxy.

Features:
1. XML Namespace Normalization (`normalize_xml`):
   Rewrites zeep generic prefixes (ns0:, ns1:, ...) to standard ONVIF prefixes
   (tds:, trt:, tptz:, tt:, ...) and strips WS-Addressing headers so cameras
   with strict embedded XML parsers (e.g. NVT JA-K12 / Cam720 / Jooan) work
   with Frigate's native ONVIF PTZ controller.

2. Frigate Autotracking Emulation (`emulate_autotracking`):
   Enables Frigate PTZ autotracking on cameras that only support ONVIF
   ContinuousMove + Stop (e.g. Reolink PTZs like P830 / E1 Outdoor / TrackMix,
   and budget Chinese PTZ cameras):
   - Injects TranslationSpaceFov into GetProfiles & GetConfigurationOptions
   - Advertises MoveStatus="true" in GetServiceCapabilities
   - Translates RelativeMove (FOV space) into timed ContinuousMove + Stop
   - Accurately reports MoveStatus=MOVING/IDLE in GetStatus during moves
"""

from __future__ import annotations

import base64
import dataclasses
import datetime
import hashlib
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import yaml

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("onvif-ptz-proxy")

FOV_SPACE_URI = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationSpaceFov"

NS_MAP = {
    "http://www.onvif.org/ver10/device/wsdl": "tds",
    "http://www.onvif.org/ver10/media/wsdl": "trt",
    "http://www.onvif.org/ver20/media/wsdl": "tr2",
    "http://www.onvif.org/ver20/ptz/wsdl": "tptz",
    "http://www.onvif.org/ver20/imaging/wsdl": "timg",
    "http://www.onvif.org/ver10/events/wsdl": "tev",
    "http://www.onvif.org/ver20/analytics/wsdl": "tan",
    "http://www.onvif.org/ver10/schema": "tt",
}


@dataclasses.dataclass
class CameraConfig:
    name: str
    target_host: str
    target_port: int = 8899
    listen_port: int = 8899
    advertise_host: str = ""
    username: str = ""
    password: str = ""
    normalize_xml: bool = True
    emulate_autotracking: bool = False
    emulate_home_preset: bool = False
    pan_fov_seconds: float = 1.2
    tilt_fov_seconds: float = 0.8
    pan_speed: float = 0.5
    tilt_speed: float = 0.5
    min_move_seconds: float = 0.08
    max_move_seconds: float = 3.0
    motor_deadband_seconds: float = 0.0
    sequential_axes: bool = True
    settle_seconds: float = 0.15
    preset_move_seconds: float = 2.5
    invert_pan: bool = False
    invert_tilt: bool = False
    request_timeout: float = 8.0

    @property
    def target_base(self) -> str:
        return f"http://{self.target_host}:{self.target_port}"

    @property
    def target_addr(self) -> str:
        return f"{self.target_host}:{self.target_port}"

    @property
    def advertise_addr(self) -> str:
        host = self.advertise_host or "127.0.0.1"
        return f"{host}:{self.listen_port}"


def build_wsse_header(username: str, password: str) -> str:
    """Build a fresh WS-Security UsernameToken PasswordDigest SOAP header."""
    if not username:
        return ""
    nonce = os.urandom(16)
    created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(
        hashlib.sha1(nonce + created.encode("utf-8") + password.encode("utf-8")).digest()
    ).decode("ascii")
    nonce_b64 = base64.b64encode(nonce).decode("ascii")
    return (
        '<s:Header>'
        '<wsse:Security s:mustUnderstand="1" '
        'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        '<wsse:UsernameToken>'
        f'<wsse:Username>{username}</wsse:Username>'
        '<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
        f'{digest}</wsse:Password>'
        '<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
        f'{nonce_b64}</wsse:Nonce>'
        '<wsu:Created xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        f'{created}</wsu:Created>'
        '</wsse:UsernameToken>'
        '</wsse:Security>'
        '</s:Header>'
    )


def normalize_zeep_xml(xml_text: str) -> str:
    """Rewrite zeep ns0:/ns1: prefixes to standard ONVIF prefixes and strip WS-Addressing."""
    s = xml_text
    for m in list(re.finditer(r'xmlns:(ns\d+)="([^"]+)"', s)):
        old_prefix, uri = m.group(1), m.group(2)
        new_prefix = NS_MAP.get(uri)
        if new_prefix:
            s = re.sub(rf"\b{old_prefix}:", f"{new_prefix}:", s)
            s = s.replace(f"xmlns:{old_prefix}=", f"xmlns:{new_prefix}=")
    s = re.sub(r"<wsa:[^>]+>.*?</wsa:[^>]+>", "", s, flags=re.S)
    return s


def extract_soap_action(xml_text: str) -> str:
    """Extract the local element name of the first child inside SOAP Body."""
    m = re.search(
        r"<(?:[a-zA-Z0-9_-]+:)?Body\b[^>]*>\s*<(?:[a-zA-Z0-9_-]+:)?([A-Za-z0-9_]+)\b",
        xml_text,
        flags=re.S,
    )
    return m.group(1) if m else ""


def extract_wsse_header(xml_text: str) -> str:
    """Extract the incoming <Header>...</Header> (without wsa:*) as a fallback auth header."""
    m = re.search(r"(<(?:[a-zA-Z0-9_-]+:)?Header\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?Header>)", xml_text, flags=re.S)
    if not m:
        return ""
    hdr = re.sub(r"<wsa:[^>]+>.*?</wsa:[^>]+>", "", m.group(1), flags=re.S)
    # Normalize envelope prefix in extracted header to s:Header
    hdr = re.sub(r"^<(?:[a-zA-Z0-9_-]+:)?Header\b", "<s:Header", hdr)
    hdr = re.sub(r"</(?:[a-zA-Z0-9_-]+:)?Header>$", "</s:Header>", hdr)
    return hdr


def parse_relative_move(xml_text: str) -> tuple[str, float, float]:
    """Extract (profile_token, x, y) from an ONVIF RelativeMove SOAP request."""
    tok_m = re.search(
        r"<(?:[a-zA-Z0-9_-]+:)?ProfileToken\b[^>]*>\s*([^<\s]+)\s*</",
        xml_text,
    )
    token = tok_m.group(1) if tok_m else "profile_0"

    # Find PanTilt inside Translation (not Speed)
    trans_m = re.search(
        r"<(?:[a-zA-Z0-9_-]+:)?Translation\b[^>]*>(.*?)</(?:[a-zA-Z0-9_-]+:)?Translation>",
        xml_text,
        flags=re.S,
    )
    scope = trans_m.group(1) if trans_m else xml_text
    pt_m = re.search(r"<(?:[a-zA-Z0-9_-]+:)?PanTilt\b([^>]*)/?>", scope)
    x_val, y_val = 0.0, 0.0
    if pt_m:
        attrs = pt_m.group(1)
        xm = re.search(r'\bx="([^"]+)"', attrs)
        ym = re.search(r'\by="([^"]+)"', attrs)
        if xm:
            x_val = float(xm.group(1))
        if ym:
            y_val = float(ym.group(1))
    return token, x_val, y_val


def inject_fov_into_profiles(xml_text: str) -> str:
    """Ensure every PTZConfiguration in GetProfilesResponse has DefaultRelativePanTiltTranslationSpace=FOV."""
    def _patch_ptz_cfg(m: re.Match[str]) -> str:
        block = m.group(0)
        if re.search(
            r"<(?:[a-zA-Z0-9_-]+:)?DefaultRelativePanTiltTranslationSpace\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?DefaultRelativePanTiltTranslationSpace>",
            block,
            flags=re.S,
        ):
            return re.sub(
                r"(<(?:[a-zA-Z0-9_-]+:)?DefaultRelativePanTiltTranslationSpace\b[^>]*>).*?(</(?:[a-zA-Z0-9_-]+:)?DefaultRelativePanTiltTranslationSpace>)",
                rf"\1{FOV_SPACE_URI}\2",
                block,
                count=1,
                flags=re.S,
            )
        # Detect schema prefix used inside PTZConfiguration (usually tt:)
        pm = re.search(r"<([a-zA-Z0-9_-]+):NodeToken\b", block)
        if pm:
            p = f"{pm.group(1)}:"
            tag = f"<{p}DefaultRelativePanTiltTranslationSpace>{FOV_SPACE_URI}</{p}DefaultRelativePanTiltTranslationSpace>"
            if re.search(rf"</{p}NodeToken>", block):
                return re.sub(rf"(</{p}NodeToken>)", rf"\1{tag}", block, count=1)
        else:
            tag = (
                '<tt:DefaultRelativePanTiltTranslationSpace xmlns:tt="http://www.onvif.org/ver10/schema">'
                f"{FOV_SPACE_URI}</tt:DefaultRelativePanTiltTranslationSpace>"
            )
        return re.sub(r"(</(?:[a-zA-Z0-9_-]+:)?PTZConfiguration>)", rf"{tag}\1", block, count=1)

    return re.sub(
        r"<(?:[a-zA-Z0-9_-]+:)?PTZConfiguration\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?PTZConfiguration>",
        _patch_ptz_cfg,
        xml_text,
        flags=re.S,
    )


def inject_fov_into_config_options(xml_text: str) -> str:
    """Ensure GetConfigurationOptionsResponse advertises TranslationSpaceFov in RelativePanTiltTranslationSpace."""
    if "TranslationSpaceFov" in xml_text:
        return xml_text

    # Detect schema prefix (usually tt:)
    pm = re.search(r"<([a-zA-Z0-9_-]+):Spaces\b", xml_text)
    p = f"{pm.group(1)}:" if pm else "tt:"
    fov_block = (
        f"<{p}RelativePanTiltTranslationSpace>"
        f"<{p}URI>{FOV_SPACE_URI}</{p}URI>"
        f"<{p}XRange><{p}Min>-1.0</{p}Min><{p}Max>1.0</{p}Max></{p}XRange>"
        f"<{p}YRange><{p}Min>-1.0</{p}Min><{p}Max>1.0</{p}Max></{p}YRange>"
        f"</{p}RelativePanTiltTranslationSpace>"
    )

    # Insert in strict ONVIF PTZSpaces XSD sequence order:
    # RelativePanTiltTranslationSpace must appear before RelativeZoomTranslationSpace
    # and ContinuousPanTiltVelocitySpace (zeep drops out-of-order sequence elements).
    if re.search(rf"</{p}RelativePanTiltTranslationSpace>", xml_text):
        return re.sub(
            rf"(</{p}RelativePanTiltTranslationSpace>)",
            rf"\1{fov_block}",
            xml_text,
            count=1,
        )
    if re.search(rf"<{p}RelativeZoomTranslationSpace\b", xml_text):
        return re.sub(
            rf"(<{p}RelativeZoomTranslationSpace\b)",
            rf"{fov_block}\1",
            xml_text,
            count=1,
        )
    if re.search(rf"<{p}ContinuousPanTiltVelocitySpace\b", xml_text):
        return re.sub(
            rf"(<{p}ContinuousPanTiltVelocitySpace\b)",
            rf"{fov_block}\1",
            xml_text,
            count=1,
        )
    if re.search(rf"</{p}Spaces>", xml_text):
        return re.sub(rf"(</{p}Spaces>)", rf"{fov_block}\1", xml_text, count=1)
    return xml_text


def inject_move_status_capability(xml_text: str, status_code: int) -> tuple[int, str]:
    """Ensure GetServiceCapabilitiesResponse reports MoveStatus='true'."""
    if status_code >= 400 or "Fault" in xml_text or "Capabilities" not in xml_text:
        synth = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
            '<s:Body><tptz:GetServiceCapabilitiesResponse>'
            '<tptz:Capabilities EFlip="false" Reverse="false" GetCompatibleConfigurations="false" '
            'MoveStatus="true" StatusPosition="true"/>'
            '</tptz:GetServiceCapabilitiesResponse></s:Body></s:Envelope>'
        )
        return 200, synth

    if re.search(r'\bMoveStatus="[^"]*"', xml_text):
        patched = re.sub(r'\bMoveStatus="[^"]*"', 'MoveStatus="true"', xml_text, count=1)
    else:
        patched = re.sub(
            r"(<(?:[a-zA-Z0-9_-]+:)?Capabilities\b)",
            r'\1 MoveStatus="true"',
            xml_text,
            count=1,
        )
    return status_code, patched


def inject_virtual_home_preset(xml_text: str) -> str:
    """Inject a virtual 'home' preset into GetPresetsResponse if none exists."""
    if re.search(r"<(?:[a-zA-Z0-9_-]+:)?Name\b[^>]*>\s*home\s*</", xml_text, flags=re.I):
        return xml_text
    preset_xml = (
        '<tptz:Preset xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
        'xmlns:tt="http://www.onvif.org/ver10/schema" token="home">'
        "<tt:Name>home</tt:Name></tptz:Preset>"
    )
    if re.search(r"<(?:[a-zA-Z0-9_-]+:)?GetPresetsResponse\b[^>]*/\s*>", xml_text):
        return re.sub(
            r"<((?:[a-zA-Z0-9_-]+:)?GetPresetsResponse)(\b[^>]*?)/\s*>",
            rf"<\1\2>{preset_xml}</\1>",
            xml_text,
            count=1,
        )
    if re.search(r"</(?:[a-zA-Z0-9_-]+:)?GetPresetsResponse>", xml_text):
        return re.sub(
            r"(</(?:[a-zA-Z0-9_-]+:)?GetPresetsResponse>)",
            rf"{preset_xml}\1",
            xml_text,
            count=1,
        )
    return xml_text


def parse_goto_preset(xml_text: str) -> tuple[str, str]:
    """Extract (profile_token, preset_token) from GotoPreset request."""
    pt_m = re.search(r"<(?:[a-zA-Z0-9_-]+:)?ProfileToken\b[^>]*>\s*([^<\s]+)\s*</", xml_text)
    pr_m = re.search(r"<(?:[a-zA-Z0-9_-]+:)?PresetToken\b[^>]*>\s*([^<\s]+)\s*</", xml_text)
    return (pt_m.group(1) if pt_m else "profile_0", pr_m.group(1) if pr_m else "")


def override_get_status_move_state(xml_text: str, is_moving: bool) -> str:
    """Override MoveStatus/PanTilt and ensure Position/PanTilt exists in GetStatusResponse."""
    state = "MOVING" if is_moving else "IDLE"
    pos_block = (
        '<tt:Position xmlns:tt="http://www.onvif.org/ver10/schema">'
        '<tt:PanTilt x="0.0" y="0.0" '
        'space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"/>'
        "</tt:Position>"
    )

    def _patch_ms(m: re.Match[str]) -> str:
        block = m.group(0)
        if re.search(r"<(?:[a-zA-Z0-9_-]+:)?PanTilt\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?PanTilt>", block, flags=re.S):
            return re.sub(
                r"(<(?:[a-zA-Z0-9_-]+:)?PanTilt\b[^>]*>).*?(</(?:[a-zA-Z0-9_-]+:)?PanTilt>)",
                rf"\1{state}\2",
                block,
                count=1,
                flags=re.S,
            )
        return block

    out = xml_text
    if re.search(r"<(?:[a-zA-Z0-9_-]+:)?MoveStatus\b", out):
        out = re.sub(
            r"<(?:[a-zA-Z0-9_-]+:)?MoveStatus\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?MoveStatus>",
            _patch_ms,
            out,
            flags=re.S,
        )
    elif re.search(r"</(?:[a-zA-Z0-9_-]+:)?PTZStatus>", out):
        ms_block = (
            '<tt:MoveStatus xmlns:tt="http://www.onvif.org/ver10/schema">'
            f"<tt:PanTilt>{state}</tt:PanTilt><tt:Zoom>IDLE</tt:Zoom></tt:MoveStatus>"
        )
        out = re.sub(
            r"(</(?:[a-zA-Z0-9_-]+:)?PTZStatus>)",
            rf"{ms_block}\1",
            out,
            count=1,
        )

    # Frigate seeds RelativeMove.Translation from GetStatus.Position.PanTilt;
    # cameras like Reolink P830 omit Position, causing AttributeError in Frigate.
    has_pos_pantilt = bool(
        re.search(
            r"<(?:[a-zA-Z0-9_-]+:)?Position\b[^>]*>.*?<(?:[a-zA-Z0-9_-]+:)?PanTilt\b",
            out,
            flags=re.S,
        )
    )
    if not has_pos_pantilt:
        if re.search(r"<(?:[a-zA-Z0-9_-]+:)?Position\b[^>]*/\s*>", out):
            out = re.sub(r"<(?:[a-zA-Z0-9_-]+:)?Position\b[^>]*/\s*>", pos_block, out, count=1)
        elif re.search(r"<(?:[a-zA-Z0-9_-]+:)?Position\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?Position>", out, flags=re.S):
            out = re.sub(
                r"<(?:[a-zA-Z0-9_-]+:)?Position\b[^>]*>.*?</(?:[a-zA-Z0-9_-]+:)?Position>",
                pos_block,
                out,
                count=1,
                flags=re.S,
            )
        elif re.search(r"<(?:[a-zA-Z0-9_-]+:)?PTZStatus\b[^>]*>", out):
            out = re.sub(
                r"(<(?:[a-zA-Z0-9_-]+:)?PTZStatus\b[^>]*>)",
                rf"\1{pos_block}",
                out,
                count=1,
            )

    return out


class CameraProxyState:
    """Per-camera ONVIF forwarding + optional FOV autotracking emulator."""

    def __init__(self, cfg: CameraConfig, transport=None) -> None:
        self.cfg = cfg
        self._transport = transport or self._default_transport
        self._lock = threading.Lock()
        self._moving = False
        self._cancel_event: threading.Event | None = None
        self._worker: threading.Thread | None = None
        self._ptz_path: str = "/onvif/ptz_service"
        self._offset_x: float = 0.0
        self._offset_y: float = 0.0
        self._real_home_present: bool = False
        self.stats: dict[str, Any] = {
            "requests": 0,
            "emulated_moves": 0,
            "errors": 0,
            "last_action": "",
            "last_error": "",
        }

    def reset_home_offset(self) -> None:
        with self._lock:
            self._offset_x = 0.0
            self._offset_y = 0.0

    @property
    def offset(self) -> tuple[float, float]:
        with self._lock:
            return (round(self._offset_x, 4), round(self._offset_y, 4))

    @property
    def is_moving(self) -> bool:
        with self._lock:
            return self._moving

    def _default_transport(
        self, url: str, body: bytes | None, headers: dict[str, str], method: str
    ) -> tuple[int, str, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.request_timeout) as r:
                return r.status, r.headers.get("Content-Type", "application/soap+xml; charset=utf-8"), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", "application/soap+xml; charset=utf-8"), e.read()

    def _build_auth_header(self, fallback_header: str = "") -> str:
        if self.cfg.username:
            return build_wsse_header(self.cfg.username, self.cfg.password)
        return fallback_header

    def _send_ptz_soap(self, path: str, body_xml: str, fallback_header: str = "") -> tuple[int, bytes]:
        hdr = self._build_auth_header(fallback_header)
        env = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
            'xmlns:tt="http://www.onvif.org/ver10/schema">'
            f"{hdr}<s:Body>{body_xml}</s:Body></s:Envelope>"
        )
        code, _, data = self._transport(
            self.cfg.target_base + path,
            env.encode("utf-8"),
            {"Content-Type": "application/soap+xml; charset=utf-8"},
            "POST",
        )
        if code >= 400:
            snippet = data.decode("utf-8", errors="replace")[:200]
            logger.warning("%s: Emulated PTZ SOAP HTTP %d on %s: %s", self.cfg.name, code, path, snippet)
            self.stats["errors"] += 1
            self.stats["last_error"] = f"HTTP {code} on {path}"
        return code, data

    def cancel_active_move(self) -> None:
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._moving = False

    def start_emulated_relative_move(
        self,
        path: str,
        token: str,
        x: float,
        y: float,
        fallback_header: str,
        track_offset: bool = True,
        clamp_unit: bool = True,
    ) -> None:
        if clamp_unit:
            x = max(-1.0, min(1.0, x))
            y = max(-1.0, min(1.0, y))
        raw_x, raw_y = x, y
        if self.cfg.invert_pan:
            x = -x
        if self.cfg.invert_tilt:
            y = -y

        max_dt = self.cfg.max_move_seconds if clamp_unit else max(self.cfg.max_move_seconds, 10.0)
        dt_x = min(max_dt, abs(x) * self.cfg.pan_fov_seconds)
        dt_y = min(max_dt, abs(y) * self.cfg.tilt_fov_seconds)
        deadband = max(0.0, self.cfg.motor_deadband_seconds)

        # Build movement steps:
        # Most consumer PTZs (Reolink, Cam720/NVT) silently ignore diagonal ContinuousMove
        # (both x!=0 and y!=0) while returning HTTP 200. Split into single-axis steps by default.
        steps: list[tuple[float, float, float, float, float, float]] = []
        if self.cfg.sequential_axes:
            if dt_x >= self.cfg.min_move_seconds:
                vx = (1.0 if x > 0 else -1.0) * self.cfg.pan_speed
                steps.append((vx, 0.0, dt_x + deadband, dt_x, raw_x, 0.0))
            if dt_y >= self.cfg.min_move_seconds:
                vy = (1.0 if y > 0 else -1.0) * self.cfg.tilt_speed
                steps.append((0.0, vy, dt_y + deadband, dt_y, 0.0, raw_y))
        else:
            dt = max(dt_x, dt_y)
            if dt >= self.cfg.min_move_seconds:
                vx = (1.0 if x > 0 else -1.0) * self.cfg.pan_speed * (dt_x / dt) if dt_x > 0 else 0.0
                vy = (1.0 if y > 0 else -1.0) * self.cfg.tilt_speed * (dt_y / dt) if dt_y > 0 else 0.0
                steps.append((vx, vy, dt + deadband, dt, raw_x, raw_y))

        # Cancel any prior move
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            cancel = threading.Event()
            self._cancel_event = cancel
            if not steps:
                # Hold brief settle window so Frigate's zero-step calibration measures baseline latency
                if self.cfg.settle_seconds > 0:
                    self._moving = True
                    def _zero_settle() -> None:
                        cancel.wait(self.cfg.settle_seconds)
                        with self._lock:
                            if self._cancel_event is cancel:
                                self._moving = False
                    threading.Thread(target=_zero_settle, daemon=True).start()
                else:
                    self._moving = False
                return
            self._moving = True
            self.stats["emulated_moves"] += 1

        def _run() -> None:
            interrupted = False
            try:
                stop_body = (
                    "<tptz:Stop>"
                    f"<tptz:ProfileToken>{token}</tptz:ProfileToken>"
                    "<tptz:PanTilt>true</tptz:PanTilt>"
                    "<tptz:Zoom>false</tptz:Zoom>"
                    "</tptz:Stop>"
                )
                for idx, (vx, vy, total_dt, eff_dt, ox_step, oy_step) in enumerate(steps):
                    move_body = (
                        "<tptz:ContinuousMove>"
                        f"<tptz:ProfileToken>{token}</tptz:ProfileToken>"
                        "<tptz:Velocity>"
                        f'<tt:PanTilt x="{vx:.3f}" y="{vy:.3f}"/>'
                        "</tptz:Velocity>"
                        "</tptz:ContinuousMove>"
                    )
                    logger.debug(
                        "%s: Emulating RelativeMove step %d/%d -> ContinuousMove(vx=%.3f, vy=%.3f) for %.3fs",
                        self.cfg.name, idx + 1, len(steps), vx, vy, total_dt,
                    )
                    self._send_ptz_soap(path, move_body, fallback_header)
                    t0 = time.monotonic()
                    interrupted = cancel.wait(total_dt)
                    elapsed = total_dt if not interrupted else min(total_dt, time.monotonic() - t0)
                    self._send_ptz_soap(path, stop_body, fallback_header)
                    if track_offset and eff_dt > 0:
                        frac = 1.0 if not interrupted else max(0.0, min(1.0, (elapsed - deadband) / eff_dt))
                        with self._lock:
                            self._offset_x += ox_step * frac
                            self._offset_y += oy_step * frac
                            if abs(self._offset_x) < 1e-4:
                                self._offset_x = 0.0
                            if abs(self._offset_y) < 1e-4:
                                self._offset_y = 0.0
                    if interrupted:
                        break
                    if idx + 1 < len(steps):
                        # Brief gap so camera finishes Stop before starting the next axis
                        if cancel.wait(0.05):
                            interrupted = True
                            break
                if not interrupted and self.cfg.settle_seconds > 0:
                    cancel.wait(self.cfg.settle_seconds)
            except Exception as e:
                logger.warning("%s: Emulated move error: %s", self.cfg.name, e)
                self.stats["errors"] += 1
                self.stats["last_error"] = str(e)
            finally:
                with self._lock:
                    if self._cancel_event is cancel:
                        self._moving = False

        t = threading.Thread(target=_run, daemon=True, name=f"ptz-move-{self.cfg.name}")
        self._worker = t
        t.start()

    def start_virtual_home_return(self, path: str, token: str, fallback_header: str) -> None:
        with self._lock:
            ox, oy = self._offset_x, self._offset_y
        if abs(ox) < 1e-4 and abs(oy) < 1e-4:
            self.start_preset_settle_window(duration=self.cfg.settle_seconds)
            return
        self.start_emulated_relative_move(
            path, token, -ox, -oy, fallback_header, track_offset=True, clamp_unit=False
        )

    def start_preset_settle_window(self, duration: float | None = None) -> None:
        wait_s = self.cfg.preset_move_seconds if duration is None else duration
        if wait_s <= 0:
            return
        with self._lock:
            if self._cancel_event is not None:
                self._cancel_event.set()
            cancel = threading.Event()
            self._cancel_event = cancel
            self._moving = True

        def _wait() -> None:
            cancel.wait(wait_s)
            with self._lock:
                if self._cancel_event is cancel:
                    self._moving = False

        threading.Thread(target=_wait, daemon=True, name=f"ptz-preset-{self.cfg.name}").start()

    def handle_request(
        self, method: str, path: str, raw_body: bytes, incoming_content_type: str = ""
    ) -> tuple[int, str, bytes]:
        self.stats["requests"] += 1
        xml_in = raw_body.decode("utf-8", "ignore") if raw_body else ""
        action = extract_soap_action(xml_in) if xml_in else method
        self.stats["last_action"] = action

        if self.cfg.emulate_autotracking and method == "POST":
            if action == "RelativeMove":
                token, x, y = parse_relative_move(xml_in)
                fallback_hdr = extract_wsse_header(xml_in)
                self.start_emulated_relative_move(path, token, x, y, fallback_hdr)
                resp = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                    'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
                    "<s:Body><tptz:RelativeMoveResponse/></s:Body></s:Envelope>"
                ).encode("utf-8")
                return 200, "application/soap+xml; charset=utf-8", resp

            if action == "Stop":
                self.cancel_active_move()

            if action == "GotoPreset":
                self.cancel_active_move()
                if self.cfg.emulate_home_preset and not self._real_home_present:
                    token, preset_tok = parse_goto_preset(xml_in)
                    if preset_tok.lower() == "home":
                        fallback_hdr = extract_wsse_header(xml_in)
                        self.start_virtual_home_return(path, token, fallback_hdr)
                        resp = (
                            '<?xml version="1.0" encoding="UTF-8"?>'
                            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                            'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
                            "<s:Body><tptz:GotoPresetResponse/></s:Body></s:Envelope>"
                        ).encode("utf-8")
                        return 200, "application/soap+xml; charset=utf-8", resp

        # Forward request to real camera
        out_xml = normalize_zeep_xml(xml_in) if (xml_in and self.cfg.normalize_xml) else xml_in
        out_bytes = out_xml.encode("utf-8") if out_xml else None
        headers: dict[str, str] = {}
        if out_bytes:
            headers["Content-Type"] = (
                "application/soap+xml; charset=utf-8"
                if self.cfg.normalize_xml
                else (incoming_content_type or "application/soap+xml; charset=utf-8")
            )

        try:
            code, ctype, resp_bytes = self._transport(
                self.cfg.target_base + path, out_bytes, headers, method
            )
        except Exception as e:
            self.stats["errors"] += 1
            self.stats["last_error"] = str(e)
            logger.error("%s: Upstream error on %s (%s): %s", self.cfg.name, path, action, e)
            return 502, "text/plain", f"Upstream error: {e}".encode("utf-8")

        # Rewrite returned XAddr URLs so subsequent Media/PTZ/Imaging calls stay on proxy
        resp_text = resp_bytes.decode("utf-8", "ignore").replace(
            self.cfg.target_addr, self.cfg.advertise_addr
        )

        # Apply autotracking emulation patches to ONVIF responses
        if self.cfg.emulate_autotracking:
            if action == "GetProfiles" and code == 200:
                resp_text = inject_fov_into_profiles(resp_text)
            elif action == "GetConfigurationOptions" and code == 200:
                resp_text = inject_fov_into_config_options(resp_text)
            elif action == "GetServiceCapabilities":
                code, resp_text = inject_move_status_capability(resp_text, code)
            elif action == "GetStatus" and code == 200:
                resp_text = override_get_status_move_state(resp_text, self.is_moving)
            elif action == "GetPresets" and code == 200 and self.cfg.emulate_home_preset:
                self._real_home_present = bool(
                    re.search(r"<(?:[a-zA-Z0-9_-]+:)?Name\b[^>]*>\s*home\s*</", resp_text, flags=re.I)
                )
                if not self._real_home_present:
                    resp_text = inject_virtual_home_preset(resp_text)
            elif action == "GotoPreset" and code == 200:
                self.reset_home_offset()
                self.start_preset_settle_window()

        return code, ctype, resp_text.encode("utf-8")


def make_camera_handler(state: CameraProxyState) -> type[BaseHTTPRequestHandler]:
    class CameraHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.debug("[%s] %s - %s", state.cfg.name, self.address_string(), fmt % args)

        def _handle(self, method: str) -> None:
            ln = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln) if ln > 0 else b""
            code, ctype, body = state.handle_request(
                method, self.path, raw, self.headers.get("Content-Type", "")
            )
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            self._handle("POST")

        def do_GET(self) -> None:
            self._handle("GET")

    return CameraHandler


def make_health_handler(states: list[CameraProxyState]) -> type[BaseHTTPRequestHandler]:
    class HealthHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            payload = {
                "status": "ok",
                "cameras": [
                    {
                        "name": s.cfg.name,
                        "listen_port": s.cfg.listen_port,
                        "target": s.cfg.target_base,
                        "advertise": s.cfg.advertise_addr,
                        "normalize_xml": s.cfg.normalize_xml,
                        "emulate_autotracking": s.cfg.emulate_autotracking,
                        "emulate_home_preset": s.cfg.emulate_home_preset,
                        "moving": s.is_moving,
                        "offset": {"x": s.offset[0], "y": s.offset[1]},
                        "stats": s.stats,
                    }
                    for s in states
                ],
            }
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path.startswith("/reset-home/"):
                cam_name = self.path.split("/reset-home/", 1)[1].strip("/")
                for s in states:
                    if s.cfg.name == cam_name:
                        s.reset_home_offset()
                        body = json.dumps({"status": "ok", "camera": cam_name, "offset": {"x": 0.0, "y": 0.0}}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        return
            self.send_response(404)
            self.end_headers()

    return HealthHandler


def load_camera_configs(config_path: str) -> tuple[int, list[CameraConfig]]:
    """Load camera configs from YAML file, or fall back to single-camera env vars."""
    health_port = int(os.environ.get("HEALTH_PORT", "8080"))

    if config_path and os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        health_port = int(data.get("health_port", health_port))
        default_adv = str(data.get("advertise_host", os.environ.get("PROXY_HOST", "")))
        cams: list[CameraConfig] = []
        for entry in data.get("cameras", []):
            if not entry.get("enabled", True):
                continue
            cfg_kwargs = {
                k: v
                for k, v in entry.items()
                if k in {f.name for f in dataclasses.fields(CameraConfig)}
            }
            if not cfg_kwargs.get("advertise_host") and default_adv:
                cfg_kwargs["advertise_host"] = default_adv
            cams.append(CameraConfig(**cfg_kwargs))
        return health_port, cams

    # Single-camera environment variable mode
    target_host = os.environ.get("TARGET_HOST", "")
    if not target_host:
        raise ValueError(
            f"No config file found at {config_path!r} and TARGET_HOST env var is not set."
        )
    cam = CameraConfig(
        name=os.environ.get("CAMERA_NAME", "camera"),
        target_host=target_host,
        target_port=int(os.environ.get("TARGET_PORT", "8899")),
        listen_port=int(os.environ.get("LISTEN_PORT", "8899")),
        advertise_host=os.environ.get("PROXY_HOST", ""),
        username=os.environ.get("CAMERA_USER", ""),
        password=os.environ.get("CAMERA_PASSWORD", ""),
        normalize_xml=os.environ.get("NORMALIZE_XML", "true").lower() == "true",
        emulate_autotracking=os.environ.get("EMULATE_AUTOTRACKING", "false").lower() == "true",
        emulate_home_preset=os.environ.get("EMULATE_HOME_PRESET", "false").lower() == "true",
        pan_fov_seconds=float(os.environ.get("PAN_FOV_SECONDS", "1.2")),
        tilt_fov_seconds=float(os.environ.get("TILT_FOV_SECONDS", "0.8")),
        pan_speed=float(os.environ.get("PAN_SPEED", "0.5")),
        tilt_speed=float(os.environ.get("TILT_SPEED", "0.5")),
        settle_seconds=float(os.environ.get("SETTLE_SECONDS", "0.15")),
        invert_pan=os.environ.get("INVERT_PAN", "false").lower() == "true",
        invert_tilt=os.environ.get("INVERT_TILT", "false").lower() == "true",
    )
    return health_port, [cam]


def main() -> None:
    config_path = os.environ.get("CONFIG_PATH", "/config/config.yaml")
    health_port, cam_configs = load_camera_configs(config_path)
    if not cam_configs:
        logger.error("No enabled cameras configured. Exiting.")
        sys.exit(1)

    servers: list[ThreadingHTTPServer] = []
    states: list[CameraProxyState] = []

    for cfg in cam_configs:
        state = CameraProxyState(cfg)
        states.append(state)
        srv = ThreadingHTTPServer(("0.0.0.0", cfg.listen_port), make_camera_handler(state))
        servers.append(srv)
        t = threading.Thread(target=srv.serve_forever, daemon=True, name=f"srv-{cfg.name}")
        t.start()
        logger.info(
            "Camera '%s': listening on 0.0.0.0:%d -> %s (advertise=%s, normalize_xml=%s, emulate_autotracking=%s, emulate_home_preset=%s)",
            cfg.name,
            cfg.listen_port,
            cfg.target_base,
            cfg.advertise_addr,
            cfg.normalize_xml,
            cfg.emulate_autotracking,
            cfg.emulate_home_preset,
        )

    if health_port > 0:
        hsrv = ThreadingHTTPServer(("0.0.0.0", health_port), make_health_handler(states))
        servers.append(hsrv)
        threading.Thread(target=hsrv.serve_forever, daemon=True, name="srv-health").start()
        logger.info("Health/status endpoint listening on 0.0.0.0:%d/status", health_port)

    stop_event = threading.Event()

    def _shutdown(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d, shutting down...", signum)
        for st in states:
            st.cancel_active_move()
        stop_event.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    stop_event.wait()
    for srv in servers:
        srv.shutdown()


if __name__ == "__main__":
    main()
