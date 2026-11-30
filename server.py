#!/usr/bin/env python3
"""Fritz!Box MCP Server — Claude Code integration via fritzconnection."""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import logging
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv
from fritzconnection import FritzConnection
from fritzconnection.core.exceptions import FritzAuthorizationError
from fritzconnection.lib.fritzhomeauto import FritzHomeAutomation
from fritzconnection.lib.fritzhosts import FritzHosts
from fritzconnection.lib.fritzstatus import FritzStatus
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

# All logging to stderr — stdout is reserved for MCP stdio transport
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("fritzbox-mcp")

# Load .env from project directory (credentials never in Claude's settings)
load_dotenv(Path(__file__).parent / ".env")

KEYRING_SERVICE = "fritzbox-mcp"


class FritzConfigError(RuntimeError):
    """Fritz!Box credentials are missing or cannot be read."""


@functools.cache
def _credentials() -> tuple[str, str, str]:
    """Return (host, user, password), resolved once per process.

    FRITZBOX_PASSWORD wins when it is set. Otherwise the password comes from
    the OS keyring (Windows Credential Manager, macOS Keychain, Secret
    Service), stored under service "fritzbox-mcp" and FRITZBOX_USER, so it
    does not have to sit in .env as plain text. The keyring package is the
    optional "keyring" extra, so it is only imported on this path.

    The result is cached: the keyring call is synchronous and may show an OS
    prompt, so it must not run again on every web-session re-login, and the
    TR-064 and web paths must use the same password. A changed password
    therefore needs a server restart. Failures raise and are not cached, so
    unlocking the keyring and retrying works.

    Error messages reach the LLM as tool output, so they name no user and
    carry no keyring backend details.
    """
    host = os.environ.get("FRITZBOX_HOST", "192.168.178.1")
    user = os.environ.get("FRITZBOX_USER")
    if not user:
        raise FritzConfigError("FRITZBOX_USER is not set")

    password = os.environ.get("FRITZBOX_PASSWORD")
    if password:
        return host, user, password

    try:
        import keyring
        from keyring.errors import KeyringError
    except ImportError:
        raise FritzConfigError(
            "FRITZBOX_PASSWORD is not set and the keyring extra is not installed. "
            "Set FRITZBOX_PASSWORD, or run the server with: uv run --extra keyring ..."
        ) from None

    try:
        password = keyring.get_password(KEYRING_SERVICE, user)
    except KeyringError as e:
        raise FritzConfigError(
            f"FRITZBOX_PASSWORD is not set and the OS keyring could not be read "
            f"({type(e).__name__}). Unlock or configure the keyring, or set FRITZBOX_PASSWORD."
        ) from None

    if not password:
        raise FritzConfigError(
            "FRITZBOX_PASSWORD is not set and the keyring holds no password for "
            f"service {KEYRING_SERVICE!r} and FRITZBOX_USER. Store it with: "
            f"uv run --extra keyring keyring set {KEYRING_SERVICE} <FRITZBOX_USER>"
        )
    return host, user, password


# ---------------------------------------------------------------------------
# Fritz!Box connection (lazy singleton)
# ---------------------------------------------------------------------------

_fc: FritzConnection | None = None
_fh: FritzHosts | None = None
_fs: FritzStatus | None = None
_ha: FritzHomeAutomation | None = None


def _xml_child_text(root: ET.Element, tag: str) -> str:
    child = root.find(tag)
    if child is None or child.text is None:
        raise RuntimeError(f"Fritz!Box login response missing <{tag}>")
    return child.text


def _get_fc() -> FritzConnection:
    global _fc
    if _fc is None:
        host, user, password = _credentials()
        _fc = FritzConnection(
            address=host,
            user=user,
            password=password,
            # Without this, a wedged router blocks call_action forever
            # and hangs the whole MCP server's event loop.
            timeout=REQ_TIMEOUT,
            use_tls=os.environ.get("FRITZBOX_SCHEME", "http") == "https",
        )
        # fritzconnection's FritzStatus uses shortened service names that
        # newer Cable firmware exposes under the canonical TR-064 names.
        for alias, canonical in (
            ("WANIPConn1", "WANIPConnection1"),
            ("WANCommonIFC1", "WANCommonInterfaceConfig1"),
        ):
            if alias not in _fc.services and canonical in _fc.services:
                _fc.services[alias] = _fc.services[canonical]
        log.info("Connected to Fritz!Box %s at %s", _fc.modelname, host)
    return _fc


def _get_hosts() -> FritzHosts:
    global _fh
    if _fh is None:
        _fh = FritzHosts(fc=_get_fc())
    return _fh


def _get_status() -> FritzStatus:
    global _fs
    if _fs is None:
        _fs = FritzStatus(fc=_get_fc())
    return _fs


def _get_homeauto() -> FritzHomeAutomation:
    global _ha
    if _ha is None:
        _ha = FritzHomeAutomation(fc=_get_fc())
    return _ha


# ---------------------------------------------------------------------------
# Fritz!Box Web UI session (for data not available via TR-064)
# ---------------------------------------------------------------------------

REQ_TIMEOUT = 10  # seconds — blocking requests calls must not wedge the event loop


def _base_url() -> str:
    host = os.environ.get("FRITZBOX_HOST", "192.168.178.1")
    scheme = os.environ.get("FRITZBOX_SCHEME", "http")
    return f"{scheme}://{host}"


_web_session_obj: requests.Session | None = None
_web_sid: str | None = None


def _get_web_session() -> tuple[requests.Session, str]:
    """Return a cached (session, SID); re-authenticate only when the SID is stale."""
    global _web_session_obj, _web_sid

    if _web_session_obj is not None and _web_sid:
        try:
            r = _web_session_obj.get(
                f"{_base_url()}/login_sid.lua", params={"sid": _web_sid}, timeout=REQ_TIMEOUT
            )
            if _xml_child_text(ET.fromstring(r.text), "SID") == _web_sid:
                return _web_session_obj, _web_sid
        except Exception as e:
            log.info("Cached web session check failed (%s), re-authenticating", e)
        log.info("Web session stale, re-authenticating")

    _, user, password = _credentials()

    s = requests.Session()
    r = s.get(f"{_base_url()}/login_sid.lua?version=2", timeout=REQ_TIMEOUT)
    challenge = _xml_child_text(ET.fromstring(r.text), "Challenge")

    # PBKDF2 challenge-response (Fritz!OS 7.24+)
    parts = challenge.split("$")
    iter1 = int(parts[1])
    salt1 = bytes.fromhex(parts[2])
    iter2 = int(parts[3])
    salt2 = bytes.fromhex(parts[4])

    hash1 = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt1, iter1)
    hash2 = hashlib.pbkdf2_hmac("sha256", hash1, salt2, iter2)
    response = f"{parts[4]}${hash2.hex()}"

    r = s.post(f"{_base_url()}/login_sid.lua", data={"username": user, "response": response}, timeout=REQ_TIMEOUT)
    sid = _xml_child_text(ET.fromstring(r.text), "SID")
    if sid == "0000000000000000":
        raise RuntimeError("Fritz!Box web UI login failed — check credentials")
    _web_session_obj, _web_sid = s, sid
    return s, sid


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = MCPServer("fritzbox")


def _ann(**kwargs) -> ToolAnnotations:
    """ToolAnnotations with the common open_world_hint already set."""
    return ToolAnnotations(open_world_hint=False, **kwargs)


# ---- Read tools -----------------------------------------------------------


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_device_list() -> str:
    """List all known network devices with name, IP, MAC, online status, and connection type."""
    hosts = _get_hosts()
    entries = hosts.get_hosts_info()
    rows = []
    for h in entries:
        rows.append({
            "name": h.get("name", ""),
            "ip": h.get("ip", ""),
            "mac": h.get("mac", ""),
            "status": "online" if h.get("status") else "offline",
            "interface": h.get("interface_type", ""),
        })
    rows.sort(key=lambda r: (r["status"] != "online", r["name"].lower()))
    return json.dumps(rows, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_device_info(ip_or_mac: str) -> str:
    """Get detailed info for a specific device by IP address or MAC address.

    Args:
        ip_or_mac: Device IP address (e.g. 192.168.178.20) or MAC address (e.g. AA:BB:CC:DD:EE:FF)
    """
    hosts = _get_hosts()
    if ":" in ip_or_mac and not ip_or_mac.replace(":", "").replace(".", "").isdigit():
        # MAC address
        info = hosts.get_specific_host_entry(ip_or_mac)
    else:
        # IP address
        info = hosts.get_specific_host_entry_by_ip(ip_or_mac)
    return json.dumps(info, indent=2, default=str)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_connection_status() -> str:
    """Get WAN connection info: external IP, uptime, link speed, DNS, connection state."""
    fs = _get_status()
    fc = _get_fc()

    # Get DNS servers via raw call
    dns_info = {}
    try:
        dns_info = fc.call_action("WANIPConnection1", "GetDNSServers")
    except Exception:
        try:
            dns_info = fc.call_action("WANPPPConnection1", "GetDNSServers")
        except Exception as e:
            log.debug("No DNS servers reported by either WAN service: %s", e)

    result = {
        "connected": fs.is_connected,
        "linked": fs.is_linked,
        "external_ip": fs.external_ip,
        "external_ipv6": None,
        "uptime": fs.str_uptime,
        "max_bit_rate": fs.str_max_bit_rate,
        "max_linked_bit_rate": fs.str_max_linked_bit_rate,
        "transmission_rate": None,
        # Cumulative since last DSL resync — not a throughput rate
        "bytes_sent": None,
        "bytes_received": None,
        "model": fs.modelname,
    }
    try:
        result["external_ipv6"] = fs.external_ipv6
    except Exception as e:
        log.debug("External IPv6 unavailable: %s", e)
    try:
        result["transmission_rate"] = fs.str_transmission_rate
    except Exception as e:
        log.debug("Transmission rate unavailable: %s", e)
    try:
        result["bytes_sent"] = fs.bytes_sent
        result["bytes_received"] = fs.bytes_received
    except Exception as e:
        log.debug("WAN byte counters unavailable: %s", e)
    if dns_info:
        result["dns_servers"] = dns_info
    return json.dumps(result, indent=2, default=str)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_wan_link_status() -> str:
    """Get WAN access type, physical link state, and link speed properties."""
    fc = _get_fc()
    info = fc.call_action(
        "WANCommonInterfaceConfig1",
        "GetCommonLinkProperties",
    )
    return json.dumps({
        "access_type": info.get("NewWANAccessType", ""),
        "physical_link_status": info.get("NewPhysicalLinkStatus", ""),
        "upstream_max_bit_rate": info.get("NewLayer1UpstreamMaxBitRate"),
        "downstream_max_bit_rate": info.get("NewLayer1DownstreamMaxBitRate"),
        "upstream_current_max_speed": info.get("NewX_AVM-DE_UpstreamCurrentMaxSpeed"),
        "downstream_current_max_speed": info.get("NewX_AVM-DE_DownstreamCurrentMaxSpeed"),
    }, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_wan_traffic_stats() -> str:
    """Get cumulative WAN byte and packet counters."""
    fc = _get_fc()
    sent = fc.call_action("WANCommonInterfaceConfig1", "GetTotalBytesSent")
    received = fc.call_action("WANCommonInterfaceConfig1", "GetTotalBytesReceived")
    packets_sent = fc.call_action("WANCommonInterfaceConfig1", "GetTotalPacketsSent")
    packets_received = fc.call_action("WANCommonInterfaceConfig1", "GetTotalPacketsReceived")
    return json.dumps({
        "bytes_sent": sent.get("NewTotalBytesSent"),
        "bytes_received": received.get("NewTotalBytesReceived"),
        "packets_sent": packets_sent.get("NewTotalPacketsSent"),
        "packets_received": packets_received.get("NewTotalPacketsReceived"),
    }, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_port_forwards() -> str:
    """List all active port forwarding rules."""
    fc = _get_fc()
    forwards = []
    try:
        count_result = fc.call_action("WANIPConnection1", "GetPortMappingNumberOfEntries")
        count = count_result.get("NewPortMappingNumberOfEntries", 0)
        for i in range(count):
            entry = fc.call_action(
                "WANIPConnection1",
                "GetGenericPortMappingEntry",
                NewPortMappingIndex=i,
            )
            forwards.append({
                "protocol": entry.get("NewProtocol", ""),
                "external_port": entry.get("NewExternalPort", ""),
                "internal_host": entry.get("NewInternalClient", ""),
                "internal_port": entry.get("NewInternalPort", ""),
                "enabled": entry.get("NewEnabled", False),
                "description": entry.get("NewPortMappingDescription", ""),
            })
    except Exception as e:
        return json.dumps({"error": str(e), "note": "No port forwards or service unavailable"})
    return json.dumps(forwards, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_firmware_info() -> str:
    """Check current firmware version and whether an update is available."""
    fs = _get_status()
    fc = _get_fc()
    device_info = fc.call_action("DeviceInfo1", "GetInfo")
    result = {
        "model": fs.modelname,
        "firmware_version": device_info.get("NewSoftwareVersion", "unknown"),
        "update_available": fs.update_available,
        "device_uptime": fs.str_uptime,
    }
    return json.dumps(result, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_wifi_status() -> str:
    """Get WiFi network status: enabled state, channel, SSID, standard. No passwords exposed."""
    fc = _get_fc()
    networks = []
    for service_idx in range(1, 5):
        service = f"WLANConfiguration{service_idx}"
        try:
            info = fc.call_action(service, "GetInfo")
            networks.append({
                "index": service_idx,
                "ssid": info.get("NewSSID", ""),
                "enabled": info.get("NewEnable", False),
                "channel": info.get("NewChannel", 0),
                "standard": info.get("NewStandard", ""),
                "beacon_type": info.get("NewBeaconType", ""),
                "mac": info.get("NewBSSID", ""),
            })
        except Exception:
            break
    return json.dumps(networks, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_wifi_clients() -> str:
    """List clients currently associated with the Fritz!Box WiFi networks."""
    fc = _get_fc()
    clients = []
    for network_index in range(1, 5):
        service = f"WLANConfiguration{network_index}"
        try:
            ssid = fc.call_action(service, "GetInfo").get("NewSSID", "")
            total = int(fc.call_action(service, "GetTotalAssociations").get(
                "NewTotalAssociations", 0
            ))
        except Exception:
            break
        for index in range(total):
            try:
                host = fc.call_action(
                    service,
                    "GetGenericAssociatedDeviceInfo",
                    NewAssociatedDeviceIndex=index,
                )
            except Exception:
                continue
            clients.append({
                "network_index": network_index,
                "ssid": ssid,
                "index": index,
                "status": host.get("NewAssociatedDeviceAuthState", ""),
                "mac": host.get("NewAssociatedDeviceMACAddress", ""),
                "ip": host.get("NewAssociatedDeviceIPAddress", ""),
                "signal": host.get("NewX_AVM-DE_SignalStrength"),
                "speed": host.get("NewX_AVM-DE_Speed"),
            })
    return json.dumps(clients, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_wifi_statistics() -> str:
    """Get packet counters for the Fritz!Box WiFi networks."""
    fc = _get_fc()
    networks = []
    for network_index in range(1, 5):
        service = f"WLANConfiguration{network_index}"
        try:
            ssid = fc.call_action(service, "GetInfo").get("NewSSID", "")
            stats = fc.call_action(service, "GetStatistics")
        except Exception:
            break
        networks.append({
            "index": network_index,
            "ssid": ssid,
            "packets_sent": stats.get("NewTotalPacketsSent"),
            "packets_received": stats.get("NewTotalPacketsReceived"),
        })
    return json.dumps(networks, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_wifi_channel_info() -> str:
    """Get channel and frequency-band information for the WiFi networks."""
    fc = _get_fc()
    networks = []
    for network_index in range(1, 5):
        service = f"WLANConfiguration{network_index}"
        try:
            ssid = fc.call_action(service, "GetInfo").get("NewSSID", "")
            channel = fc.call_action(service, "GetChannelInfo")
        except Exception:
            break
        networks.append({
            "index": network_index,
            "ssid": ssid,
            "channel": channel.get("NewChannel"),
            "possible_channels": channel.get("NewPossibleChannels", ""),
            "auto_channel": channel.get("NewX_AVM-DE_AutoChannelEnabled"),
            "frequency_band": channel.get("NewX_AVM-DE_FrequencyBand", ""),
        })
    return json.dumps(networks, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_lan_config() -> str:
    """Get LAN address, DHCP, DNS, and router configuration."""
    fc = _get_fc()
    info = fc.call_action("LANHostConfigManagement1", "GetInfo")
    return json.dumps({
        "dhcp_enabled": info.get("NewDHCPServerEnable"),
        "min_address": info.get("NewMinAddress", ""),
        "max_address": info.get("NewMaxAddress", ""),
        "reserved_addresses": info.get("NewReservedAddresses", ""),
        "dns_servers": info.get("NewDNSServers", ""),
        "domain_name": info.get("NewDomainName", ""),
        "ip_routers": info.get("NewIPRouters", ""),
        "subnet_mask": info.get("NewSubnetMask", ""),
    }, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_ethernet_status() -> str:
    """Get LAN Ethernet link state and traffic counters."""
    fc = _get_fc()
    info = fc.call_action("LANEthernetInterfaceConfig1", "GetInfo")
    stats = fc.call_action("LANEthernetInterfaceConfig1", "GetStatistics")
    return json.dumps({
        "enabled": info.get("NewEnable"),
        "status": info.get("NewStatus", ""),
        "mac": info.get("NewMACAddress", ""),
        "max_bit_rate": info.get("NewMaxBitRate", ""),
        "duplex_mode": info.get("NewDuplexMode", ""),
        "bytes_sent": stats.get("NewBytesSent"),
        "bytes_received": stats.get("NewBytesReceived"),
        "packets_sent": stats.get("NewPacketsSent"),
        "packets_received": stats.get("NewPacketsReceived"),
    }, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_logs(max_entries: int = 50) -> str:
    """Get recent Fritz!Box system event log entries, newest first.

    Each entry has date, time, group (e.g. sys, net, fon, wlan, usb) and msg.

    Args:
        max_entries: Maximum number of log entries to return (default 50)
    """
    if max_entries <= 0:
        return "[]"
    fs = _get_status()
    # fritzconnection >= 1.10 returns a DeviceLog: iterable of Event objects,
    # newest first, but not sliceable.
    entries = [
        {"date": e.date, "time": e.time, "group": e.group, "msg": e.msg}
        for e in itertools.islice(fs.get_avm_device_log(), max_entries)
    ]
    return json.dumps(entries, indent=2, ensure_ascii=False)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_security_check() -> str:
    """Run a comprehensive security check using the Fritz!Box web UI diagnostics.

    Returns security-relevant settings from all categories: firewall filters,
    WiFi security (WPS, encryption, MAC filter), user accounts and recent logins,
    NAS shares, telephony encryption, ISP remote management, open LAN services,
    and more. Data comes from the Fritz!Box security diagnostics page.
    """
    try:
        session, sid = _get_web_session()
        r = session.post(f"{_base_url()}/data.lua", data={"sid": sid, "page": "secCheck"}, timeout=REQ_TIMEOUT)
        d = r.json().get("data", {})
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)})

    result = {}

    # Firewall filters
    vcs = d.get("vcs", [])
    if vcs:
        v = vcs[0]
        result["firewall"] = v.get("filters", {})
        result["port_forwards"] = v.get("ports", [])
        result["services_exposed_to_wan"] = v.get("services", [])
        mf = v.get("myfritz", {})
        result["myfritz"] = {
            "active": mf.get("isActive", False),
            "forwarding": mf.get("forwarding", []),
        }

    # WiFi security
    wlan = d.get("wlan", {})
    access = wlan.get("access", {})
    result["wifi"] = {
        "encryption": access.get("encryption", ""),
        "wps_active": access.get("wps", {}).get("isActive", False),
        "stick_and_surf": access.get("stickAndSurf", False),
        "mac_filter": access.get("macFilter", False),
        "client_isolation": access.get("isolation", False),
        "active_devices": access.get("activeDevices", 0),
        "networks": access.get("aps", []),
    }

    # User accounts (names, permissions, recent logins — no passwords)
    fb_users = d.get("fbUser", [])
    result["users"] = [
        {
            "name": u.get("name", ""),
            "rights": u.get("rights", []),
            "recent_logins": u.get("logins", [])[:3],
        }
        for u in fb_users
    ]

    # Auth settings
    pwd = d.get("pwd", {})
    result["auth"] = {
        "mode": pwd.get("authMode", ""),
        "two_factor": pwd.get("twoFactor", False),
    }

    # NAS access
    nas = d.get("nas", {})
    result["nas"] = {
        "remote_services": nas.get("access", {}).get("remoteServices", []),
        "shares": nas.get("access", {}).get("releases", {}),
        "users": nas.get("users", []),
    }

    # Telephony security
    fon = d.get("fon", {})
    result["telephony"] = {
        "rules": fon.get("rules", {}),
        "sip_connections": [
            {
                "number": c.get("number", ""),
                "encrypted": c.get("encrypted", False),
                "srtp_supported": c.get("srtpSupported", False),
                "protocol": c.get("protocol", ""),
            }
            for c in fon.get("sipConnections", [])
        ],
    }

    # Fritz!OS update status
    result["fritzos"] = d.get("fritzos", {})

    # ISP remote management (TR-069)
    tr069 = d.get("tr069", {})
    provider = tr069.get("provider", {})
    result["tr069"] = {
        "active": not provider.get("hide", True),
        "protocol": provider.get("protocol", ""),
        "verify_cert": provider.get("verify", False),
    }

    # LAN services
    homenet = d.get("homenet", {})
    result["lan_services"] = homenet.get("services", [])

    # USP / remote access
    usp = d.get("usp", {})
    result["usp"] = {
        "enabled": usp.get("enable", False),
        "isp_access_allowed": usp.get("isp_access_allowed", False),
        "services": usp.get("services", []),
    }

    return json.dumps(result, indent=2, ensure_ascii=False)


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=True))
async def fritzbox_web_action(page: str, apply: bool = False, fields: str = "{}") -> str:
    """Read or write any Fritz!Box web UI page via data.lua.

    This is the generic escape hatch for settings not available via TR-064,
    like firewall stealth mode, global filters, or parental controls.

    Read mode (apply=False): returns the page data as JSON.
    Write mode (apply=True): posts the fields and returns the updated page data.

    Known page IDs (discover more via fritzbox_security_check):
        trafapp     — Global filter settings (stealth, NetBIOS, WPAD, SMTP, Teredo)
        secCheck    — Security diagnostics overview
        netSet      — Network settings
        netDev      — Network devices
        wSet        — WiFi settings
        wKey        — WiFi encryption
        wGuest      — Guest WiFi
        chan         — WiFi channel

    Example — enable stealth mode:
        page="trafapp", apply=True, fields='{"isGlobalFilterStealth": "1"}'

    Example — read global filter settings:
        page="trafapp"

    Args:
        page: Fritz!Box web UI page ID (e.g. "trafapp", "secCheck", "netSet")
        apply: If True, write the fields to the page. If False, just read.
        fields: JSON object of form fields to submit (only used when apply=True)
    """
    try:
        session, sid = _get_web_session()
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)})

    try:
        form = json.loads(fields) if apply else {}
    except json.JSONDecodeError as e:
        return json.dumps({"success": False, "error": f"Invalid JSON fields: {e}"})

    payload = {"sid": sid, "page": page, "xhr": "1"}
    if apply:
        payload["apply"] = ""
        payload.update(form)

    try:
        r = session.post(f"{_base_url()}/data.lua", data=payload, timeout=REQ_TIMEOUT)
        result = r.json()
        pid = result.get("pid", "")
        if pid == "overview" and pid != page:
            return json.dumps({
                "success": False,
                "error": f"Page '{page}' not found or access denied (redirected to overview)",
            })
        return json.dumps({
            "success": True,
            "page": pid,
            "data": result.get("data", {}),
        }, indent=2, default=str, ensure_ascii=False)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)})


# ---- Generic TR-064 tools ------------------------------------------------


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_list_services(filter: str = "") -> str:
    """List all TR-064 services available on the Fritz!Box, with their actions.

    Use this to discover what the router supports before calling fritzbox_call_action.

    Args:
        filter: Optional case-insensitive filter on service or action names (e.g. "wlan", "host", "upnp")
    """
    fc = _get_fc()
    result = {}
    for service_name in sorted(fc.services):
        service = fc.services[service_name]
        actions = sorted(service.actions)
        if filter:
            f = filter.lower()
            if f not in service_name.lower() and not any(f in a.lower() for a in actions):
                continue
        result[service_name] = actions
    return json.dumps(result, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=True))
async def fritzbox_call_action(service: str, action: str, arguments: str = "{}") -> str:
    """Call any TR-064 action on the Fritz!Box.

    Use fritzbox_list_services to discover available services and actions first.
    Arguments are passed as a JSON object with NewXxx parameter names.

    Examples:
        service="X_AVM-DE_HostFilter1", action="GetWANAccessByIP", arguments='{"NewIPv4Address": "192.168.178.26"}'
        service="DeviceInfo1", action="GetInfo", arguments='{}'

    Args:
        service: TR-064 service name (e.g. "DeviceInfo1", "X_AVM-DE_UPnP1")
        action: Action name (e.g. "GetInfo", "SetConfig")
        arguments: JSON object of action arguments (default: "{}")
    """
    fc = _get_fc()
    try:
        args = json.loads(arguments)
    except json.JSONDecodeError as e:
        return json.dumps({"success": False, "error": f"Invalid JSON arguments: {e}"})
    try:
        result = fc.call_action(service, action, **args)
        return json.dumps({
            "success": True,
            "service": service,
            "action": action,
            "result": result,
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)


# ---- Write tools (restricted) --------------------------------------------


@mcp.tool(annotations=_ann(read_only_hint=False, idempotent_hint=True))
async def fritzbox_set_device_profile(ip_address: str, disallow: bool) -> str:
    """Block or allow a device's internet (WAN) access by IP address.

    Args:
        ip_address: Device IP address (e.g. 192.168.178.26)
        disallow: True to block internet access, False to restore it
    """
    fc = _get_fc()
    try:
        fc.call_action(
            "X_AVM-DE_HostFilter1",
            "DisallowWANAccessByIP",
            NewIPv4Address=ip_address,
            NewDisallow=disallow,
        )
        # Verify
        check = fc.call_action(
            "X_AVM-DE_HostFilter1",
            "GetWANAccessByIP",
            NewIPv4Address=ip_address,
        )
        return json.dumps({
            "success": True,
            "ip": ip_address,
            "wan_blocked": check.get("NewDisallow", None),
            "wan_access": check.get("NewWANAccess", None),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=False, idempotent_hint=True))
async def fritzbox_toggle_upnp(enabled: bool) -> str:
    """Enable or disable UPnP port forwarding on the router.

    When disabled, devices on the network cannot automatically open ports to the internet.

    Args:
        enabled: True to enable UPnP, False to disable
    """
    fc = _get_fc()
    try:
        fc.call_action(
            "X_AVM-DE_UPnP1",
            "SetConfig",
            NewEnable=enabled,
            NewUPnPMediaServer=False,
        )
        # Verify
        check = fc.call_action("X_AVM-DE_UPnP1", "GetInfo")
        return json.dumps({
            "success": True,
            "upnp_enabled": check.get("NewEnable", None),
            "upnp_media_server": check.get("NewUPnPMediaServer", None),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=False, idempotent_hint=True))
async def fritzbox_toggle_wifi_guest(enabled: bool) -> str:
    """Enable or disable the guest WiFi network.

    Args:
        enabled: True to enable guest WiFi, False to disable
    """
    fc = _get_fc()
    try:
        # Guest WiFi is typically WLANConfiguration3
        if enabled:
            fc.call_action("WLANConfiguration3", "Enable")
        else:
            fc.call_action("WLANConfiguration3", "Disable")
        # Verify
        info = fc.call_action("WLANConfiguration3", "GetInfo")
        return json.dumps({
            "success": True,
            "guest_wifi_enabled": info.get("NewEnable", None),
            "ssid": info.get("NewSSID", ""),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=False))
async def fritzbox_wake_on_lan(mac_address: str) -> str:
    """Send a Wake-on-LAN magic packet to wake a device.

    Args:
        mac_address: Device MAC address (e.g. AA:BB:CC:DD:EE:FF)
    """
    hosts = _get_hosts()
    try:
        hosts.set_wakeonlan_status(mac_address, enabled=True)
        fc = _get_fc()
        fc.call_action(
            "Hosts1",
            "X_AVM-DE_WakeOnLANByMACAddress",
            NewMACAddress=mac_address,
        )
        return json.dumps({
            "success": True,
            "mac": mac_address,
            "message": "WOL packet sent",
        }, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)


# ---- Smart Home tools (TR-064 X_AVM-DE_Homeauto1) ------------------------


def _normalize_ha_device(d: dict) -> dict:
    """Map raw GetGenericDeviceInfos fields to the spec output contract.

    Router reports everything as strings; null = device class does not
    report this field (expected — capabilities vary per device).
    """
    def scaled(key: str, factor: float):
        try:
            return round(float(d.get(f"New{key}", "")) * factor, 2)
        except (TypeError, ValueError):
            return None

    valid = lambda flag: d.get(f"New{flag}") == "VALID"

    battery = d.get("NewBatteryLevel")
    state = d.get("NewSwitchState", "")
    return {
        "ain": d.get("NewAIN", ""),
        "name": d.get("NewDeviceName", ""),
        "product": d.get("NewProductName", ""),
        "present": d.get("NewPresent") == "CONNECTED",
        "temperature_c": scaled("TemperatureCelsius", 0.1) if valid("TemperatureIsValid") else None,
        "battery_percent": int(battery) if isinstance(battery, str) and battery.isdigit() else None,
        "power_w": scaled("MultimeterPower", 0.001) if valid("MultimeterIsValid") else None,
        "energy_wh": scaled("MultimeterEnergy", 1.0) if valid("MultimeterIsValid") else None,
        "switch_state": state.lower() if valid("SwitchIsValid") and state in ("ON", "OFF") else None,
    }


def _ha_error(e: Exception) -> str:
    if isinstance(e, FritzAuthorizationError):
        return "Fritz!Box user lacks Smart Home permission"
    return str(e)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_smart_home_devices() -> str:
    """List all smart home devices (DECT plugs, thermostats, sensors) with
    availability, switch state, temperature, battery, and power/energy where reported.

    Fields are null when the device class does not report them.
    """
    ha = _get_homeauto()
    try:
        devices = [_normalize_ha_device(d) for d in ha.get_device_information_list()]
    except FritzAuthorizationError:
        return json.dumps({"success": False, "error": "Fritz!Box user lacks Smart Home permission"})
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)
    devices.sort(key=lambda d: (not d["present"], d["name"].lower()))
    return json.dumps(devices, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=True))
async def fritzbox_smart_home_switch(ain: str, state: str) -> str:
    """Switch a smart home plug on/off or toggle it.

    Args:
        ain: Device AIN as shown by fritzbox_smart_home_devices (e.g. "08761 0114116")
        state: "on", "off", or "toggle"
    """
    if state not in ("on", "off", "toggle"):
        return json.dumps({"success": False, "error": "state must be one of: on, off, toggle"})
    ha = _get_homeauto()
    try:
        if state == "toggle":
            _get_fc().call_http("setswitchtoggle", ain)
        else:
            ha.set_switch(ain, state == "on")
        # Verify by reading back the resulting state
        dev_state = ha.get_device_information_by_identifier(ain).get("NewSwitchState", "")
        result_state = dev_state.lower() if dev_state in ("ON", "OFF") else dev_state or "unknown"
        return json.dumps({"success": True, "ain": ain, "switch_state": result_state}, indent=2)
    except Exception as e:
        return json.dumps({"success": False, "error": _ha_error(e)}, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=True))
async def fritzbox_line_stats() -> str:
    """DSL line diagnostics: noise margin, attenuation, and total error counters
    (FEC/CRC/HEC errors, resync count). Fields read "unavailable" on non-DSL
    (cable/fiber) boxes or when the router does not report them.
    """
    fs = _get_status()
    fc = _get_fc()
    result: dict[str, Any] = {
        "noise_margin_db": list(fs.str_noise_margin),
        "attenuation_db": list(fs.str_attenuation),
    }
    # Total-period DSL error counters (TR-064 WANDSLInterfaceConfig GetStatisticsTotal).
    try:
        stats = fc.call_action("WANDSLInterfaceConfig1", "GetStatisticsTotal")
    except Exception as e:
        result["dsl_errors"] = {"error": f"unavailable ({e})"}
        return json.dumps(result, indent=2)
    result["dsl_errors"] = {
        "fec_errors": stats.get("NewFECErrors", "unavailable"),
        "crc_errors": stats.get("NewCRCErrors", "unavailable"),
        "hec_errors": stats.get("NewHECErrors", "unavailable"),
        "resync_count": stats.get("NewLinkRetrain", "unavailable"),
        "severely_errored_secs": stats.get("NewSeverelyErroredSecs", "unavailable"),
    }
    return json.dumps(result, indent=2)


@mcp.tool(annotations=_ann(read_only_hint=False, destructive_hint=True))
async def fritzbox_reboot() -> str:
    """Reboot the Fritz!Box. WARNING: the box drops offline for about 2 minutes;
    internet and telephony are interrupted. All devices reconnect afterwards."""
    fc = _get_fc()
    try:
        fc.reboot()
        return json.dumps({"success": True, "message": "Reboot initiated — box will be offline for ~2 minutes"})
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)}, indent=2)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    log.info("Starting Fritz!Box MCP server (stdio transport)")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
