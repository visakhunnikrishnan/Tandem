"""mDNS/Bonjour service discovery via zeroconf."""

import logging
import re
import socket
import threading
from collections.abc import Callable

from zeroconf import ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf

from tandem.protocol import PROTOCOL_VERSION

log = logging.getLogger(__name__)

SERVICE_TYPE = "_tandem._tcp.local."

# Callback signature: (hostname, host_ip, port, instance_id)
PeerFoundCallback = Callable[[str, str, int, str], None]


def _sanitize(name: str) -> str:
    """Make a hostname safe for use in an mDNS instance name."""
    return re.sub(r"[^A-Za-z0-9-]", "-", name).strip("-") or "tandem"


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

        local_ip = self._get_local_ip()
        # Suffix with the instance id so two machines with the same hostname
        # still get distinct service names.
        service_name = (
            f"{_sanitize(self._hostname)}-{self._instance_id[:6]}.{SERVICE_TYPE}"
        )
        self._service_info = ServiceInfo(
            SERVICE_TYPE,
            service_name,
            addresses=[socket.inet_aton(local_ip)],
            port=self._port,
            properties={
                "version": str(PROTOCOL_VERSION),
                "hostname": self._hostname,
                "instance": self._instance_id,
            },
        )
        self._zeroconf.register_service(self._service_info)
        log.info(
            "Registered mDNS service: %s at %s:%d",
            service_name,
            local_ip,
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

        host = addresses[0]
        port = info.port
        peer_hostname = props.get("hostname") or name.replace(f".{SERVICE_TYPE}", "")
        with self._peers_lock:
            self._peers[name] = peer_hostname
        log.info("Peer found: %s at %s:%d", peer_hostname, host, port)
        self._on_peer_found(peer_hostname, host, port, instance)

    @staticmethod
    def _get_local_ip() -> str:
        """Get the local IP address used for LAN communication."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("10.255.255.255", 1))
                return s.getsockname()[0]
            finally:
                s.close()
        except OSError:
            return "127.0.0.1"
