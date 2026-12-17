#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import ssl
import sys

from gateway.ws_gateway import Gateway
from server import config as config_server

# Import server components
from server.tcp_server import main as tcp_main
from server.tls import create_client_ssl_context, create_server_ssl_context
from server.udp_server import UDPServer

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger("HPH-Main")


class HPHMeetingSystem:
    def __init__(
        self,
        host: str,
        tcp_port: int,
        udp_port: int,
        gateway_port: int,
        udp_video_port: int | None = None,
        ssl_context: ssl.SSLContext | None = None,
        tcp_client_ssl_context: ssl.SSLContext | None = None,
        udp_require_auth: bool | None = None,
        tls_enabled: bool = False,
        tls_cert: str | None = None,
        tls_key: str | None = None,
    ):
        self.tcp_task: asyncio.Task | None = None
        self.udp_task: asyncio.Task | None = None
        self.gateway_task: asyncio.Task | None = None
        self.running = False
        self.server_host = host
        self.tcp_port = tcp_port
        self.udp_port = udp_port
        self.udp_video_port = (
            udp_video_port if udp_video_port is not None else config_server.UDP_PORT_VIDEO
        )
        self.gateway_port = gateway_port
        self.udp_require_auth: bool = (
            config_server.UDP_REQUIRE_AUTH if udp_require_auth is None else bool(udp_require_auth)
        )

        if ssl_context is None and tls_enabled:
            cert = tls_cert if tls_cert is not None else config_server.TLS_CERTFILE
            key = tls_key if tls_key is not None else config_server.TLS_KEYFILE
            if not cert or not key:
                raise ValueError(
                    "TLS is enabled but certificate and key paths are required "
                    "(--tls-cert / --tls-key or HPH_TLS_CERT / HPH_TLS_KEY)"
                )
            ssl_context = create_server_ssl_context(cert, key)
            if tcp_client_ssl_context is None:
                tcp_client_ssl_context = create_client_ssl_context(cafile=cert)

        self.ssl_context = ssl_context
        self.tcp_client_ssl_context = tcp_client_ssl_context

    async def start_tcp_server(self):
        logger.info("Starting TCP server...")
        try:
            await tcp_main(self.server_host, self.tcp_port, ssl_context=self.ssl_context)
        except asyncio.CancelledError:
            logger.info("TCP server task cancelled")
            raise
        except Exception as e:
            logger.exception(f"TCP server error: {e}")

    async def start_udp_server(self):
        logger.info("Starting UDP server...")
        try:
            udp_server = UDPServer(
                host=self.server_host,
                voice_port=self.udp_port,
                video_port=self.udp_video_port,
                require_auth=self.udp_require_auth,
            )
            await udp_server.start()
        except asyncio.CancelledError:
            logger.info("UDP server task cancelled")
            raise
        except Exception as e:
            logger.exception(f"UDP server error: {e}")

    async def start_gateway(self):
        logger.info("Starting WebSocket gateway...")
        try:
            connect_host = (
                "127.0.0.1"
                if self.server_host in ("0.0.0.0", "::", "")
                else self.server_host
            )
            gateway = Gateway(
                tcp_host=connect_host,
                tcp_port=self.tcp_port,
                web_port=self.gateway_port,
                host=self.server_host,
                udp_host=connect_host,
                udp_voice_port=self.udp_port,
                udp_video_port=self.udp_video_port,
                ssl_context=self.ssl_context,
                tcp_ssl_context=self.tcp_client_ssl_context,
            )
            await gateway.start()
        except asyncio.CancelledError:
            logger.info("Gateway task cancelled")
            raise
        except Exception as e:
            logger.exception(f"Gateway error: {e}")

    async def _run_tasks(self, tasks: list[asyncio.Task]):
        self.running = True
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def start_all(self):
        logger.info("=" * 56)
        logger.info("HPH Meeting System Starting (ALL)...")
        logger.info("=" * 56)
        logger.info(f"TCP Server:       {self.server_host}:{self.tcp_port}")
        logger.info(f"UDP Voice Server: {self.server_host}:{self.udp_port}")
        logger.info(f"UDP Video Server: {self.server_host}:{self.udp_video_port}")
        logger.info(f"Web Gateway:      {self.server_host}:{self.gateway_port}")
        logger.info("=" * 56)
        self.tcp_task = asyncio.create_task(self.start_tcp_server())
        self.udp_task = asyncio.create_task(self.start_udp_server())
        self.gateway_task = asyncio.create_task(self.start_gateway())
        await self._run_tasks([self.tcp_task, self.udp_task, self.gateway_task])

    async def start_servers(self):
        logger.info("=" * 56)
        logger.info("HPH Meeting System Starting (SERVERS: TCP+UDP)...")
        logger.info("=" * 56)
        logger.info(f"TCP Server:       {self.server_host}:{self.tcp_port}")
        logger.info(f"UDP Voice Server: {self.server_host}:{self.udp_port}")
        logger.info(f"UDP Video Server: {self.server_host}:{self.udp_video_port}")
        logger.info("=" * 56)
        self.tcp_task = asyncio.create_task(self.start_tcp_server())
        self.udp_task = asyncio.create_task(self.start_udp_server())
        await self._run_tasks([self.tcp_task, self.udp_task])

    async def shutdown(self):
        if not self.running:
            return
        logger.info("Shutting down HPH Meeting System...")
        self.running = False
        tasks = [t for t in [self.tcp_task, self.udp_task, self.gateway_task] if t]
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("HPH Meeting System stopped")


def setup_signal_handlers(system: HPHMeetingSystem):
    loop = asyncio.get_running_loop()

    def _handler():
        logger.info("Received termination signal")
        asyncio.create_task(system.shutdown())

    def _win_handler(*_):
        if not loop.is_closed():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(system.shutdown()))

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handler)
        except NotImplementedError:
            # Windows may not support signal handlers in ProactorEventLoop
            signal.signal(sig, _win_handler)


async def main():
    parser = argparse.ArgumentParser(description="HPH Meeting System")
    parser.add_argument(
        "--component",
        choices=["all", "servers", "tcp", "udp", "gateway"],
        default="all",
        help="Which component to start (default: all)"
    )
    parser.add_argument("--host", default=config_server.SERVER_HOST)
    parser.add_argument("--tcp-port", type=int, default=config_server.TCP_PORT)
    parser.add_argument("--udp-port", type=int, default=config_server.UDP_PORT_VOICE)
    parser.add_argument("--udp-video-port", type=int, default=config_server.UDP_PORT_VIDEO)
    parser.add_argument("--gateway-port", type=int, default=config_server.GATEWAY_PORT)

    tls_group = parser.add_mutually_exclusive_group()
    tls_group.add_argument(
        "--tls-enabled",
        dest="tls_enabled",
        action="store_true",
        help="Enable TLS for TCP server and WSS for WebSocket gateway",
    )
    tls_group.add_argument(
        "--no-tls",
        dest="tls_enabled",
        action="store_false",
        help="Disable TLS",
    )
    parser.set_defaults(tls_enabled=config_server.TLS_ENABLED)
    parser.add_argument("--tls-cert", default=config_server.TLS_CERTFILE)
    parser.add_argument("--tls-key", default=config_server.TLS_KEYFILE)

    udp_auth_group = parser.add_mutually_exclusive_group()
    udp_auth_group.add_argument(
        "--udp-require-auth",
        dest="udp_require_auth",
        action="store_true",
        help="Require session token authentication on UDP media control packets",
    )
    udp_auth_group.add_argument(
        "--no-udp-require-auth",
        dest="udp_require_auth",
        action="store_false",
        help="Disable UDP session token verification",
    )
    parser.set_defaults(udp_require_auth=config_server.UDP_REQUIRE_AUTH)

    args = parser.parse_args()

    try:
        system = HPHMeetingSystem(
            args.host,
            args.tcp_port,
            args.udp_port,
            args.gateway_port,
            udp_video_port=args.udp_video_port,
            udp_require_auth=args.udp_require_auth,
            tls_enabled=args.tls_enabled,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
        )
    except (ValueError, FileNotFoundError, ssl.SSLError) as e:
        logger.error("Configuration error: %s", e)
        sys.exit(2)
    setup_signal_handlers(system)

    try:
        if args.component == "all":
            await system.start_all()
        elif args.component == "servers":
            await system.start_servers()
        elif args.component == "tcp":
            await system.start_tcp_server()
        elif args.component == "udp":
            await system.start_udp_server()
        elif args.component == "gateway":
            await system.start_gateway()
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
    except Exception as e:
        logger.exception(f"System error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("System interrupted")
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        sys.exit(1)
