import asyncio
import logging
import os
import re
import socket
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from webos_wrapper import WebOSWrapper
from remote import KEY_MAP
import wakeonlan

logger = logging.getLogger(__name__)

# Configuration
TV_IP = os.getenv("TV_IP", "192.168.1.29")
TV_MAC = os.getenv("TV_MAC", "60:75:6c:37:6a:58")
WOL_INTERFACE = os.getenv("WOL_INTERFACE") or None
WOL_BURST_COUNT = max(1, int(os.getenv("WOL_BURST_COUNT", "3")))
WOL_BURST_DELAY = float(os.getenv("WOL_BURST_DELAY", "0.2"))
TV_PROBE_TIMEOUT = float(os.getenv("TV_PROBE_TIMEOUT", "1.0"))
wrapper = WebOSWrapper(TV_IP)
_reconnect_task: Optional[asyncio.Task] = None

# Allowlist of launchable app IDs
APP_ALLOWLIST = {
    "youtube.leanback.ytv.v1",
    "youtube.leanback.v4",
    "netflix",
    "amazon",
    "com.disney.disneyplus-prod",
    "com.viacom.paramountplus",
}

# Regex for validating app IDs that aren't in the allowlist
_APP_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


class ActionRequest(BaseModel):
    action: str


class AppRequest(BaseModel):
    app_id: str


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: attempt to pair in the background
    async def bg_pair():
        try:
            logger.info("Connecting to TV at %s...", TV_IP)
            await wrapper.pair()
            logger.info("Paired successfully!")
        except Exception:
            logger.exception("Startup pairing failed (will retry on command)")

    pair_task = asyncio.create_task(bg_pair())
    pair_task.add_done_callback(
        lambda t: t.result() if not t.cancelled() else None
    )
    yield
    # Shutdown: cancel background tasks if still running
    if not pair_task.done():
        pair_task.cancel()
    if _reconnect_task and not _reconnect_task.done():
        _reconnect_task.cancel()


app = FastAPI(lifespan=lifespan)


def _get_tv_macs() -> list[str]:
    """Parse one or more comma-separated MAC addresses from TV_MAC."""
    if not TV_MAC:
        return []
    return [mac.strip() for mac in TV_MAC.split(",") if mac.strip()]


def _get_wol_interface(tv_ip: str) -> Optional[str]:
    """Determine the local IPv4 interface IP that routes to the TV."""
    if WOL_INTERFACE:
        return WOL_INTERFACE
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((tv_ip, 9))
            return sock.getsockname()[0]
    except OSError:
        return None


def _send_wol_packet(
    mac: str,
    ip_address: str = "255.255.255.255",
    port: int = 9,
    interface: Optional[str] = None,
) -> None:
    """Send a single Wake-on-LAN magic packet using wakeonlan."""
    if hasattr(wakeonlan, "wake"):
        wakeonlan.wake(mac, host=ip_address, port=port, interface=interface)
    else:
        wakeonlan.send_magic_packet(
            mac, ip_address=ip_address, port=port, interface=interface
        )


async def send_wol_burst() -> bool:
    """Send repeated WOL magic packets across broadcast & unicast targets."""
    macs = _get_tv_macs()
    if not macs:
        logger.warning("TV_MAC is not configured; cannot send WOL packets")
        return False

    interface = _get_wol_interface(TV_IP)
    targets: list[tuple[str, int]] = []
    parts = TV_IP.split(".")
    if len(parts) == 4:
        subnet_bcast = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
        targets.extend([(subnet_bcast, 9), (subnet_bcast, 7)])
    targets.extend([("255.255.255.255", 9), ("255.255.255.255", 7)])
    if len(parts) == 4:
        targets.append((TV_IP, 9))

    sent_count = 0
    for attempt in range(WOL_BURST_COUNT):
        for mac in macs:
            for ip_addr, port in targets:
                try:
                    _send_wol_packet(
                        mac, ip_address=ip_addr, port=port, interface=interface
                    )
                    sent_count += 1
                except OSError:
                    if interface is not None:
                        try:
                            _send_wol_packet(
                                mac, ip_address=ip_addr, port=port, interface=None
                            )
                            sent_count += 1
                        except Exception:
                            logger.exception(
                                "Failed to send WOL packet to %s via %s:%d",
                                mac,
                                ip_addr,
                                port,
                            )
                    else:
                        logger.exception(
                            "Failed to send WOL packet to %s via %s:%d",
                            mac,
                            ip_addr,
                            port,
                        )
                except Exception:
                    logger.exception(
                        "Failed to send WOL packet to %s via %s:%d",
                        mac,
                        ip_addr,
                        port,
                    )
        if attempt < WOL_BURST_COUNT - 1 and WOL_BURST_DELAY > 0:
            await asyncio.sleep(WOL_BURST_DELAY)

    logger.info(
        "Sent %d WOL packets to %s (%d bursts, interface=%s, targets=%s)",
        sent_count,
        ", ".join(macs),
        WOL_BURST_COUNT,
        interface or "default",
        [f"{ip}:{p}" for ip, p in targets],
    )
    return sent_count > 0


async def _probe_tcp_port(host: str, port: int, timeout: float) -> bool:
    """Return True if a TCP connection to host:port succeeds within timeout."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True
    except Exception:
        return False


async def is_tv_reachable(host: str, timeout: float = TV_PROBE_TIMEOUT) -> bool:
    """Check whether the TV's webOS WebSocket ports (3000/3001) are reachable."""
    results = await asyncio.gather(
        _probe_tcp_port(host, 3000, timeout),
        _probe_tcp_port(host, 3001, timeout),
    )
    return any(results)


async def _bg_reconnect_after_wol(attempts: int = 6, delay: float = 3.0) -> None:
    """Re-establish the webOS connection in the background while the TV wakes."""
    for _ in range(attempts):
        await asyncio.sleep(delay)
        try:
            if await is_tv_reachable(TV_IP, timeout=TV_PROBE_TIMEOUT):
                await wrapper.pair()
                logger.info("Reconnected to TV after Wake-on-LAN")
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            continue


def _schedule_reconnect_after_wol() -> None:
    """Schedule a single background reconnect task if one is not already active."""
    global _reconnect_task
    if _reconnect_task is None or _reconnect_task.done():
        _reconnect_task = asyncio.create_task(_bg_reconnect_after_wol())
        _reconnect_task.add_done_callback(
            lambda t: t.result() if not t.cancelled() and not t.exception() else None
        )


async def execute_yttv_flashback():
    """Execute normalized YouTube TV previous channel macro sequence."""
    sequence = [
        ("DOWN", 0.15),
        ("DOWN", 0.15),
        # Clamp to far left (5 lefts across 6 items)
        ("LEFT", 0.07),
        ("LEFT", 0.07),
        ("LEFT", 0.07),
        ("LEFT", 0.07),
        ("LEFT", 0.07),
        # Navigate to Networks (5th item = 4 rights)
        ("RIGHT", 0.08),
        ("RIGHT", 0.08),
        ("RIGHT", 0.08),
        ("RIGHT", 0.08),
        # Open Networks recent channel row and select first channel
        ("ENTER", 0.25),
        ("ENTER", 0.0),
    ]
    for key, delay in sequence:
        await wrapper.send_key(key)
        if delay > 0:
            await asyncio.sleep(delay)


@app.post("/api/command")
async def send_command(req: ActionRequest):
    if req.action == "power":
        reachable = await is_tv_reachable(TV_IP)
        if not reachable:
            # TV is off / in deep standby: send WOL burst and do not send POWER
            # over WebSocket (avoids blocking on dead TCP or toggling it back off).
            wol_ok = await send_wol_burst()
            if not wol_ok:
                raise HTTPException(
                    status_code=500, detail="Failed to send Wake-on-LAN packet"
                )
            _schedule_reconnect_after_wol()
            return {"status": "success", "key": "POWER", "note": "WOL sent"}

        try:
            await wrapper.send_key("POWER")
            return {"status": "success", "key": "POWER"}
        except Exception as e:
            logger.warning(f"Initial POWER send_key failed: {e}. Attempting to re-pair...")
            try:
                await wrapper.pair()
                await wrapper.send_key("POWER")
                return {
                    "status": "success",
                    "key": "POWER",
                    "note": "re-paired successfully",
                }
            except Exception:
                # TV may have just entered standby; fall back to WOL burst.
                wol_ok = await send_wol_burst()
                if wol_ok:
                    _schedule_reconnect_after_wol()
                    return {"status": "success", "key": "POWER", "note": "WOL sent"}
                logger.exception("Failed to send power command or WOL")
                raise HTTPException(status_code=500, detail="Command failed")

    if req.action in ("flashback", "recall"):
        try:
            current_app = await wrapper.get_current_app()
        except Exception:
            current_app = None

        if current_app == "youtube.leanback.ytv.v1":
            try:
                await execute_yttv_flashback()
                return {"status": "success", "key": "FLASHBACK", "mode": "yttv_macro"}
            except Exception as e:
                logger.warning(f"Initial flashback macro failed: {e}. Attempting to re-pair...")
                try:
                    await wrapper.pair()
                    await execute_yttv_flashback()
                    return {"status": "success", "key": "FLASHBACK", "mode": "yttv_macro", "note": "re-paired successfully"}
                except Exception:
                    logger.exception("Failed to execute flashback sequence")
                    raise HTTPException(status_code=500, detail="Command failed")
        else:
            try:
                await wrapper.send_key("FLASHBACK")
                return {"status": "success", "key": "FLASHBACK", "mode": "native"}
            except Exception as e:
                logger.warning(f"Initial send_key failed: {e}. Attempting to re-pair...")
                try:
                    await wrapper.pair()
                    await wrapper.send_key("FLASHBACK")
                    return {"status": "success", "key": "FLASHBACK", "mode": "native", "note": "re-paired successfully"}
                except Exception:
                    logger.exception("Failed to send FLASHBACK key")
                    raise HTTPException(status_code=500, detail="Command failed")

    key = KEY_MAP.get(req.action)
    if key is None:
        raise HTTPException(status_code=400, detail=f"Unknown action: {req.action}")
    try:
        await wrapper.send_key(key)
        return {"status": "success", "key": key}
    except Exception as e:
        logger.warning(f"Initial send_key failed: {e}. Attempting to re-pair...")
        try:
            await wrapper.pair()
            await wrapper.send_key(key)
            return {"status": "success", "key": key, "note": "re-paired successfully"}
        except Exception:
            logger.exception("Failed to send command '%s'", req.action)
            raise HTTPException(status_code=500, detail="Command failed")


@app.post("/api/launch")
async def launch_app(req: AppRequest):
    # Validate app ID against allowlist or safe format
    if req.app_id not in APP_ALLOWLIST:
        if not _APP_ID_RE.match(req.app_id):
            raise HTTPException(status_code=400, detail="Invalid app ID format")

    try:
        await wrapper._ensure_client()
        client = wrapper._client

        if hasattr(client, "launch_app"):
            await client.launch_app(req.app_id)
        elif hasattr(client, "request"):
            req_fn = getattr(client, "request")
            if asyncio.iscoroutinefunction(req_fn):
                await req_fn("ssap://com.webos.applicationManager/launch", {"id": req.app_id})
            else:
                req_fn("ssap://com.webos.applicationManager/launch", {"id": req.app_id})
        else:
            raise RuntimeError("launch_app not supported by this client library")

        return {"status": "success", "app_id": req.app_id}
    except Exception as e:
        logger.warning(f"Initial launch failed: {e}. Attempting to re-pair...")
        try:
            await wrapper.pair()
            await wrapper._ensure_client()
            client = wrapper._client
            if hasattr(client, "launch_app"):
                await client.launch_app(req.app_id)
            elif hasattr(client, "request"):
                req_fn = getattr(client, "request")
                if asyncio.iscoroutinefunction(req_fn):
                    await req_fn("ssap://com.webos.applicationManager/launch", {"id": req.app_id})
                else:
                    req_fn("ssap://com.webos.applicationManager/launch", {"id": req.app_id})
            else:
                raise RuntimeError("launch_app not supported by this client library")
            return {"status": "success", "app_id": req.app_id, "note": "re-paired successfully"}
        except Exception:
            logger.exception("Failed to launch app '%s'", req.app_id)
            raise HTTPException(status_code=500, detail="Launch failed")


# Serve the PWA static files
app.mount("/", StaticFiles(directory="public", html=True), name="public")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
