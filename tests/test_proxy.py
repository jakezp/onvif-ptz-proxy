"""Unit tests for onvif-ptz-proxy XML normalization and Frigate autotracking emulation."""

import time

from onvif_ptz_proxy.proxy import (
    FOV_SPACE_URI,
    CameraConfig,
    CameraProxyState,
    extract_soap_action,
    inject_fov_into_config_options,
    inject_fov_into_profiles,
    inject_move_status_capability,
    inject_virtual_home_preset,
    normalize_zeep_xml,
    override_get_status_move_state,
    parse_goto_preset,
    parse_relative_move,
)


def test_normalize_zeep_xml_rewrites_prefixes_and_strips_wsa():
    raw = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap-env:Envelope xmlns:soap-env="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:wsa="http://www.w3.org/2005/08/addressing">'
        "<soap-env:Header>"
        "<wsa:Action>http://www.onvif.org/ver10/device/wsdl/GetCapabilities</wsa:Action>"
        "<wsa:To>http://192.168.1.101:8899/onvif/device_service</wsa:To>"
        "</soap-env:Header>"
        '<soap-env:Body><ns0:GetCapabilities xmlns:ns0="http://www.onvif.org/ver10/device/wsdl">'
        "<ns0:Category>All</ns0:Category></ns0:GetCapabilities></soap-env:Body></soap-env:Envelope>"
    )
    out = normalize_zeep_xml(raw)
    assert "ns0:" not in out
    assert "<tds:GetCapabilities" in out
    assert 'xmlns:tds="http://www.onvif.org/ver10/device/wsdl"' in out
    assert "<wsa:Action>" not in out
    assert "<wsa:To>" not in out


def test_extract_soap_action_and_parse_relative_move():
    xml = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><ns0:RelativeMove xmlns:ns0="http://www.onvif.org/ver20/ptz/wsdl">'
        "<ns0:ProfileToken>000</ns0:ProfileToken>"
        "<ns0:Translation><ns1:PanTilt x=\"-0.45\" y=\"0.25\"/></ns0:Translation>"
        "<ns0:Speed><ns1:PanTilt x=\"1.0\" y=\"1.0\"/></ns0:Speed>"
        "</ns0:RelativeMove></s:Body></s:Envelope>"
    )
    assert extract_soap_action(xml) == "RelativeMove"
    token, x, y = parse_relative_move(xml)
    assert token == "000"
    assert abs(x - (-0.45)) < 1e-6
    assert abs(y - 0.25) < 1e-6


def test_inject_fov_into_profiles_and_config_options():
    profiles_xml = (
        "<trt:GetProfilesResponse><trt:Profiles token='000'>"
        "<tt:PTZConfiguration token='000'><tt:NodeToken>000</tt:NodeToken>"
        "<tt:DefaultContinuousPanTiltVelocitySpace>uri</tt:DefaultContinuousPanTiltVelocitySpace>"
        "</tt:PTZConfiguration></trt:Profiles></trt:GetProfilesResponse>"
    )
    patched = inject_fov_into_profiles(profiles_xml)
    assert f"<tt:DefaultRelativePanTiltTranslationSpace>{FOV_SPACE_URI}</tt:DefaultRelativePanTiltTranslationSpace>" in patched

    opts_xml = (
        "<tptz:GetConfigurationOptionsResponse><tptz:PTZConfigurationOptions>"
        "<tt:Spaces><tt:ContinuousPanTiltVelocitySpace><tt:URI>v</tt:URI>"
        "</tt:ContinuousPanTiltVelocitySpace></tt:Spaces>"
        "</tptz:PTZConfigurationOptions></tptz:GetConfigurationOptionsResponse>"
    )
    patched_opts = inject_fov_into_config_options(opts_xml)
    assert FOV_SPACE_URI in patched_opts
    assert "<tt:Min>-1.0</tt:Min><tt:Max>1.0</tt:Max>" in patched_opts


def test_inject_move_status_capability_handles_missing_and_fault():
    ok_xml = '<tptz:GetServiceCapabilitiesResponse><tptz:Capabilities EFlip="false"/></tptz:GetServiceCapabilitiesResponse>'
    code, patched = inject_move_status_capability(ok_xml, 200)
    assert code == 200
    assert 'MoveStatus="true"' in patched

    code2, synth = inject_move_status_capability("<env:Fault>err</env:Fault>", 500)
    assert code2 == 200
    assert 'MoveStatus="true"' in synth


def test_emulated_relative_move_triggers_continuous_move_stop_and_status():
    sent = []

    def fake_transport(url, body, headers, method):
        xml = body.decode("utf-8") if body else ""
        action = extract_soap_action(xml)
        sent.append((action, url, xml))
        if action == "GetStatus":
            return (
                200,
                "application/soap+xml",
                b"<tptz:GetStatusResponse><tptz:PTZStatus><tt:MoveStatus><tt:PanTilt>IDLE</tt:PanTilt></tt:MoveStatus></tptz:PTZStatus></tptz:GetStatusResponse>",
            )
        return 200, "application/soap+xml", b"<ok/>"

    cfg = CameraConfig(
        name="backyard_ptz",
        target_host="192.168.1.102",
        target_port=8000,
        listen_port=8900,
        advertise_host="192.168.1.50",
        username="camera",
        password="secret",
        emulate_autotracking=True,
        pan_fov_seconds=0.2,
        tilt_fov_seconds=0.2,
        pan_speed=0.5,
        tilt_speed=0.5,
        min_move_seconds=0.02,
        settle_seconds=0.05,
    )
    state = CameraProxyState(cfg, transport=fake_transport)

    rel_xml = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:RelativeMove xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>000</tptz:ProfileToken>"
        '<tptz:Translation><tt:PanTilt x="0.5" y="0.0"/></tptz:Translation>'
        "</tptz:RelativeMove></s:Body></s:Envelope>"
    ).encode("utf-8")

    code, _, resp = state.handle_request("POST", "/onvif/ptz_service", rel_xml)
    assert code == 200
    assert b"RelativeMoveResponse" in resp
    assert state.is_moving is True

    # Verify GetStatus reports MOVING while timer is active
    status_req = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:GetStatus xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>000</tptz:ProfileToken></tptz:GetStatus></s:Body></s:Envelope>"
    ).encode("utf-8")
    _, _, st_resp = state.handle_request("POST", "/onvif/ptz_service", status_req)
    assert b"<tt:PanTilt>MOVING</tt:PanTilt>" in st_resp

    # Wait for move (0.1s) + settle (0.05s) to finish
    time.sleep(0.25)
    assert state.is_moving is False

    _, _, st_resp2 = state.handle_request("POST", "/onvif/ptz_service", status_req)
    assert b"<tt:PanTilt>IDLE</tt:PanTilt>" in st_resp2

    actions = [a for a, _, _ in sent]
    assert "ContinuousMove" in actions
    assert "Stop" in actions


def test_override_get_status_when_missing():
    xml = "<tptz:GetStatusResponse><tptz:PTZStatus><tt:Error/></tptz:PTZStatus></tptz:GetStatusResponse>"
    out = override_get_status_move_state(xml, True)
    assert "<tt:PanTilt>MOVING</tt:PanTilt>" in out
    assert '<tt:PanTilt x="0.0" y="0.0"' in out
    assert "<tt:Position" in out


def test_inject_fov_into_profiles_replaces_generic_space():
    profiles_xml = (
        "<trt:GetProfilesResponse><trt:Profiles token='profile_0'>"
        "<tt:PTZConfiguration token='0'><tt:NodeToken>0</tt:NodeToken>"
        "<tt:DefaultRelativePanTiltTranslationSpace>"
        "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace"
        "</tt:DefaultRelativePanTiltTranslationSpace>"
        "</tt:PTZConfiguration></trt:Profiles></trt:GetProfilesResponse>"
    )
    patched = inject_fov_into_profiles(profiles_xml)
    assert FOV_SPACE_URI in patched
    assert "TranslationGenericSpace" not in patched


def test_inject_fov_into_config_options_preserves_xsd_order():
    opts_xml = (
        "<tptz:GetConfigurationOptionsResponse><tptz:PTZConfigurationOptions><tt:Spaces>"
        "<tt:RelativePanTiltTranslationSpace><tt:URI>http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationGenericSpace</tt:URI></tt:RelativePanTiltTranslationSpace>"
        "<tt:RelativeZoomTranslationSpace><tt:URI>http://www.onvif.org/ver10/tptz/ZoomSpaces/TranslationGenericSpace</tt:URI></tt:RelativeZoomTranslationSpace>"
        "<tt:ContinuousPanTiltVelocitySpace><tt:URI>v</tt:URI></tt:ContinuousPanTiltVelocitySpace>"
        "</tt:Spaces></tptz:PTZConfigurationOptions></tptz:GetConfigurationOptionsResponse>"
    )
    patched = inject_fov_into_config_options(opts_xml)
    assert FOV_SPACE_URI in patched
    assert patched.index(FOV_SPACE_URI) < patched.index("<tt:RelativeZoomTranslationSpace>")


def test_inject_virtual_home_preset_and_parse_goto():
    empty_self_closing = '<tptz:GetPresetsResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"/>'
    patched = inject_virtual_home_preset(empty_self_closing)
    assert 'token="home"' in patched
    assert "<tt:Name>home</tt:Name>" in patched
    assert 'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"' in patched

    already_has_home = (
        '<tptz:GetPresetsResponse><tptz:Preset token="000">'
        "<tt:Name>home</tt:Name></tptz:Preset></tptz:GetPresetsResponse>"
    )
    assert inject_virtual_home_preset(already_has_home) == already_has_home

    goto_xml = (
        "<tptz:GotoPreset><tptz:ProfileToken>profile_0</tptz:ProfileToken>"
        "<tptz:PresetToken>home</tptz:PresetToken></tptz:GotoPreset>"
    )
    assert parse_goto_preset(goto_xml) == ("profile_0", "home")


def test_virtual_home_preset_return_and_zero_step_settle():
    sent = []

    def fake_transport(url, body, headers, method):
        xml = body.decode("utf-8") if body else ""
        action = extract_soap_action(xml)
        sent.append((action, xml))
        if action == "GetPresets":
            return 200, "application/soap+xml", b"<tptz:GetPresetsResponse/>"
        return 200, "application/soap+xml", b"<ok/>"

    cfg = CameraConfig(
        name="driveway_ptz",
        target_host="192.168.1.101",
        target_port=8899,
        listen_port=8899,
        advertise_host="192.168.1.50",
        username="admin",
        password="secret",
        emulate_autotracking=True,
        emulate_home_preset=True,
        pan_fov_seconds=0.1,
        tilt_fov_seconds=0.1,
        pan_speed=0.5,
        tilt_speed=0.5,
        min_move_seconds=0.02,
        settle_seconds=0.05,
    )
    state = CameraProxyState(cfg, transport=fake_transport)

    # GetPresets injects virtual 'home'
    get_presets_req = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:GetPresets xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>profile_0</tptz:ProfileToken></tptz:GetPresets></s:Body></s:Envelope>"
    ).encode("utf-8")
    code, _, presets_resp = state.handle_request("POST", "/onvif/ptz_service", get_presets_req)
    assert code == 200
    assert b'token="home"' in presets_resp

    # Zero-step RelativeMove still holds settle window so Frigate calibration baseline > 0
    zero_rel = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:RelativeMove xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>profile_0</tptz:ProfileToken>"
        '<tptz:Translation><tt:PanTilt x="0.0" y="0.0"/></tptz:Translation>'
        "</tptz:RelativeMove></s:Body></s:Envelope>"
    ).encode("utf-8")
    state.handle_request("POST", "/onvif/ptz_service", zero_rel)
    assert state.is_moving is True
    time.sleep(0.08)
    assert state.is_moving is False

    # Move right by 0.6 FOV twice (= 1.2 FOV total, > 1.0 to verify unclamped home return)
    move_req = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:RelativeMove xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>profile_0</tptz:ProfileToken>"
        '<tptz:Translation><tt:PanTilt x="0.6" y="0.0"/></tptz:Translation>'
        "</tptz:RelativeMove></s:Body></s:Envelope>"
    ).encode("utf-8")
    state.handle_request("POST", "/onvif/ptz_service", move_req)
    time.sleep(0.16)
    state.handle_request("POST", "/onvif/ptz_service", move_req)
    time.sleep(0.16)
    assert abs(state.offset[0] - 1.2) < 0.05

    # GotoPreset('home') drives inverse ContinuousMove and zeroes offset
    goto_home = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:GotoPreset xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>profile_0</tptz:ProfileToken>"
        "<tptz:PresetToken>home</tptz:PresetToken>"
        "</tptz:GotoPreset></s:Body></s:Envelope>"
    ).encode("utf-8")
    code, _, goto_resp = state.handle_request("POST", "/onvif/ptz_service", goto_home)
    assert code == 200
    assert b"GotoPresetResponse" in goto_resp
    time.sleep(0.25)
    assert state.is_moving is False
    assert state.offset == (0.0, 0.0)
    # Verify negative pan velocity was sent for home return
    cm_xmls = [xml for act, xml in sent if act == "ContinuousMove"]
    assert any('x="-0.500"' in xml for xml in cm_xmls)


def test_diagonal_relative_move_splits_into_sequential_single_axis_moves():
    sent = []

    def fake_transport(url, body, headers, method):
        xml = body.decode("utf-8") if body else ""
        action = extract_soap_action(xml)
        sent.append((action, xml))
        return 200, "application/soap+xml", b"<ok/>"

    cfg = CameraConfig(
        name="backyard_ptz",
        target_host="192.168.1.102",
        target_port=8000,
        listen_port=8900,
        advertise_host="192.168.1.50",
        username="camera",
        password="secret",
        emulate_autotracking=True,
        sequential_axes=True,
        pan_fov_seconds=0.1,
        tilt_fov_seconds=0.1,
        pan_speed=1.0,
        tilt_speed=0.5,
        motor_deadband_seconds=0.02,
        min_move_seconds=0.02,
        settle_seconds=0.02,
    )
    state = CameraProxyState(cfg, transport=fake_transport)

    diag_rel = (
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
        '<s:Body><tptz:RelativeMove xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
        "<tptz:ProfileToken>000</tptz:ProfileToken>"
        '<tptz:Translation><tt:PanTilt x="-0.5" y="0.4"/></tptz:Translation>'
        "</tptz:RelativeMove></s:Body></s:Envelope>"
    ).encode("utf-8")
    code, _, _ = state.handle_request("POST", "/onvif/ptz_service", diag_rel)
    assert code == 200
    time.sleep(0.35)
    assert state.is_moving is False

    cm_xmls = [xml for act, xml in sent if act == "ContinuousMove"]
    assert len(cm_xmls) == 2
    assert 'x="-1.000" y="0.000"' in cm_xmls[0]
    assert 'x="0.000" y="0.500"' in cm_xmls[1]
    assert abs(state.offset[0] - (-0.5)) < 1e-3
    assert abs(state.offset[1] - 0.4) < 1e-3
