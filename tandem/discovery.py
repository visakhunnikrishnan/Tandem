"""mDNS/Bonjour service discovery via zeroconf."""

import logging
import socket
import threading
from typing import Callable

from zeroconf import ServiceBrowser, ServiceInfo, ServiceStateChange, Zeroconf

log = logging.getLogger(__name__)

SERVICE_TYPE = "_tandem._tcp.local."


class TandemDiscovery:
    """Advertises this Tandem instance and discovers peers on the local network."""

    def __init__(
        self,
        hostname: str,
        port: int,
        on_peer_found: Callable[[str, str, int], None],
        on_peer_lost: Callable[[str], None],
    ) -> None:
        """
        Args:
            hostname: This machine's hostname for the service name.
            port: The TCP port we're listening on.
            on_peer_found: Callback(name, host, port) when a peer is discovered.
            on_peer_lost: Callback(name) when a peer disappears.
        """
        self._hostname = hostname
        self._port = port
        self._on_peer_found = on_peer_found
        self._on_peer_lost = on_peer_lost

        self._zeroconf: Zeroconf | None = None
        self._browser: ServiceBrowser | None = None
        self._service_info: ServiceInfo | None = None

    def start(self) -> None:
        """Start advertising our service and browsing for peers."""
        self._zeroconf = Zeroconf()

        # Register our service
        local_ip = self._get_local_ip()
        service_name = f"{self._hostname}.{SERVICE_TYPE}"
        self._service_info = ServiceInfo(
            SERVICE_TYPE,
            service_name,
            addresses=[socket.inet_aton(local_ip)],
            port=self._port,
            properties={"version": "1"},
        )
        self._zeroconf.register_service(self._service_info)
        log.info(
            "Registered mDNS service: %s at %s:%d",
            service_name,
            local_ip,
            self._port,
        )

        # Browse for peers
        self._browser = ServiceBrowser(
            self._zeroconf, SERVICE_TYPE, handlers=[self._on_state_change]
        )
        log.info("Browsing for Tandem peers...")

    def stop(self) -> None:
        """Stop advertising and browsing."""
        if self._service_info and self._zeroconf:
            self._zeroconf.unregister_service(self._service_info)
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
        # Ignore our own service
        if name.startswith(f"{self._hostname}."):
            return

        if state_change == ServiceStateChange.Added:
            # Resolve the service info in a thread to avoid blocking
            threading.Thread(
                target=self._resolve_service,
                args=(zeroconf, service_type, name),
                daemon=True,
            ).start()
        elif state_change == ServiceStateChange.Removed:
            peer_name = name.replace(f".{SERVICE_TYPE}", "")
            log.info("Peer lost: %s", peer_name)
            self._on_peer_lost(peer_name)

    def _resolve_service(
        self, zeroconf: Zeroconf, service_type: str, name: str
    ) -> None:
        """Resolve a discovered service's address and port."""
        info = zeroconf.get_service_info(service_type, name, timeout=5000)
        if info is None:
            log.warning("Could not resolve service: %s", name)
            return

        addresses = info.parsed_addresses()
        if not addresses:
            log.warning("No addresses for service: %s", name)
            return

        host = addresses[0]
        port = info.port
        peer_name = name.replace(f".{SERVICE_TYPE}", "")
        log.info("Peer found: %s at %s:%d", peer_name, host, port)
        self._on_peer_found(peer_name, host, port)

    @staticmethod
    def _get_local_ip() -> str:
        """Get the local IP address used for LAN communication."""
        try:
            # Connect to a non-routable address to determine local IP
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except OSError:
            return "127.0.0.1"
