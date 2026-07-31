"""mDNS/Bonjour service discovery via zeroconf."""

import ipaddress
import logging
import re
import socket
import threading
from collections.abc import Callable

import ifaddr
from zeroconf import ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf

from tandem.protocol import PROTOCOL_VERSION

log = logging.getLogger(__name__)

SERVICE_TYPE = "_tandem._tcp.local."

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # Tailscale & carrier NAT

# Callback signature: (hostname, candidate_ips, port, instance_id)
PeerFoundCallback = Callable[[str, list[str], int, str], None]


def _sanitize(name: str) -> str:
    """Make a hostname safe for use in an mDNS instance name."""
    return re.sub(r"[^A-Za-z0-9-]", "-", name).strip("-") or "tandem"


def order_candidate_hosts(hosts: list[str]) -> list[str]:
    """Order connection candidates: LAN addresses first, CGNAT last.

    A machine running a VPN like Tailscale advertises a 100.64.0.0/10 address
    that is often unreachable from the local network; trying it first costs a
    full connect timeout before the real LAN address gets a chance.
    """

    def rank(host: str) -> int:
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            return 1  # hostname — no basis to deprioritize
        if addr in _CGNAT_NET:
            return 2
        if addr.is_private:
            return 0
        return 1

    return sorted(hosts, key=rank)


class TandemDiscovery:
    """Advertises this Tandem instance and discovers peers on the local network.

    Each running instance has a unique `instance_id`, so self-discovery is
    detected reliably even when two machines share a hostname. The instance id
    is also used by the app layer as a deterministic tiebreak for which side
    initiates the TCP connection.
    """

    def __init__(
        self,
        hostname: str,
        port: int,
        instance_id: str,
        on_peer_found: PeerFoundCallback,
        on_peer_lost: Callable[[str], None],
    ) -> None:
        self._hostname = hostname
        self._port = port
        self._instance_id = instance_id
        self._on_peer_found = on_peer_found
        self._on_peer_lost = on_peer_lost

        self._zeroconf: Zeroconf | None = None
        self._browser: ServiceBrowser | None = None
        self._service_info: ServiceInfo | None = None
        # Maps mDNS service name -> peer hostname, for lost notifications
        self._peers_lock = threading.Lock()
        self._peers: dict[str, str] = {}

    def start(self) -> None:
        """Start advertising our service and browsing for peers."""
        self._zeroconf = Zeroconf()

        # Advertise every usable interface address — a VPN interface (e.g.
        # Tailscale's 100.64/10) must not mask the real LAN path.
        local_ips = self._get_local_ips()
        # Suffix with the instance id so two machines with the same hostname
        # still get distinct service names.
        service_name = (
            f"{_sanitize(self._hostname)}-{self._instance_id[:6]}.{SERVICE_TYPE}"
        )
        self._service_info = ServiceInfo(
            SERVICE_TYPE,
            service_name,
            addresses=[socket.inet_aton(ip) for ip in local_ips],
            port=self._port,
            properties={
                "version": str(PROTOCOL_VERSION),
                "hostname": self._hostname,
                "instance": self._instance_id,
            },
        )
        self._zeroconf.register_service(self._service_info)
        log.info(
            "Registered mDNS service: %s at %s port %d",
            service_name,
            ", ".join(local_ips),
            self._port,
        )

        self._browser = ServiceBrowser(
            self._zeroconf, SERVICE_TYPE, handlers=[self._on_state_change]
        )
        log.info("Browsing for Tandem peers...")

    def stop(self) -> None:
        """Stop advertising and browsing."""
        if self._service_info and self._zeroconf:
            try:
                self._zeroconf.unregister_service(self._service_info)
            except Exception:
                log.debug("Unregister failed (network already gone?)")
        if self._zeroconf:
            self._zeroconf.close()
        log.info("Discovery stopped")

    def _on_state_change(
        self,
        zeroconf: Zeroconf,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        """Handle service state changes from the browser."""
        if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
            # Resolve in a thread to avoid blocking zeroconf's event loop
            threading.Thread(
                target=self._resolve_service,
                args=(zeroconf, service_type, name),
                daemon=True,
            ).start()
        elif state_change == ServiceStateChange.Removed:
            with self._peers_lock:
                peer_hostname = self._peers.pop(name, None)
            if peer_hostname:
                log.info("Peer lost: %s", peer_hostname)
                self._on_peer_lost(peer_hostname)

    def _resolve_service(
        self, zeroconf: Zeroconf, service_type: str, name: str
    ) -> None:
        """Resolve a discovered service's address, port, and identity."""
        try:
            info = zeroconf.get_service_info(service_type, name, timeout=5000)
        except Exception:
            log.exception("Error resolving service %s", name)
            return
        if info is None:
            log.warning("Could not resolve service: %s", name)
            return

        props = {}
        for k, v in (info.properties or {}).items():
            try:
                props[k.decode("utf-8")] = v.decode("utf-8") if v else ""
            except (UnicodeDecodeError, AttributeError):
                continue

        instance = props.get("instance", "")
        if instance == self._instance_id:
            return  # That's us

        addresses = info.parsed_addresses()
        if not addresses:
            log.warning("No addresses for service: %s", name)
            return

        port = info.port
        peer_hostname = props.get("hostname") or name.replace(f".{SERVICE_TYPE}", "")
        with self._peers_lock:
            self._peers[name] = peer_hostname
        log.info(
            "Peer found: %s at %s port %d", peer_hostname, ", ".join(addresses), port
        )
        self._on_peer_found(peer_hostname, addresses, port, instance)

    @staticmethod
    def _get_local_ips() -> list[str]:
        """All usable IPv4 addresses, default-route address first."""
        primary = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("10.255.255.255", 1))
                primary = s.getsockname()[0]
            finally:
                s.close()
        except OSError:
            pass

        ips: list[str] = [primary] if primary else []
        try:
            for adapter in ifaddr.get_adapters():
                for ip in adapter.ips:
                    if not ip.is_IPv4:
                        continue
                    addr = ipaddress.ip_address(ip.ip)
                    if addr.is_loopback or addr.is_link_local:
                        continue
                    if ip.ip not in ips:
                        ips.append(ip.ip)
        except Exception:
            log.exception("Interface enumeration failed")

        return ips or ["127.0.0.1"]
