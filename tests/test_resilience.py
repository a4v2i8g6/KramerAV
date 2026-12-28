"""Connection fault injection; no Kramer hardware or full HA runtime needed."""
from __future__ import annotations

import asyncio
import unittest

from test_protocol import protocol
from test_protocol2000 import p


class DropFirstUdp(asyncio.DatagramProtocol):
    def __init__(self):
        self.received = 0

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.received += 1
        if self.received > 1:
            self.transport.sendto(b'~01@MODEL VP-444\r\n', addr)


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_udp_timeout_discards_old_socket_and_recovers(self):
        loop = asyncio.get_running_loop()
        responder = DropFirstUdp()
        server, _ = await loop.create_datagram_endpoint(
            lambda: responder, local_addr=('127.0.0.1', 0)
        )
        client = protocol.KramerClient('127.0.0.1',
                                       server.get_extra_info('sockname')[1],
                                       transport='udp', timeout=0.08)
        try:
            with self.assertRaises(protocol.KramerConnectionError):
                await client.command('MODEL?')
            self.assertFalse(client.connected)
            self.assertEqual(client.timeout_count, 1)
            self.assertEqual((await client.command('MODEL?')).payload, 'VP-444')
            self.assertTrue(client.connected)
            self.assertEqual(client.reconnect_count, 1)
            self.assertIsNotNone(client.last_response)
        finally:
            await client.close()
            server.close()

    async def test_tcp_timeout_discards_old_stream_and_recovers(self):
        accepted = []

        async def handler(reader, writer):
            accepted.append(writer)
            try:
                while data := await reader.readuntil(b'\r'):
                    if len(accepted) > 1:
                        writer.write(b'~01@MODEL VP-444\r\n')
                        await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        client = protocol.KramerClient('127.0.0.1',
                                       server.sockets[0].getsockname()[1],
                                       timeout=0.08)
        try:
            with self.assertRaises(protocol.KramerConnectionError):
                await client.command('MODEL?')
            self.assertFalse(client.connected)
            self.assertEqual((await client.command('MODEL?')).payload, 'VP-444')
            self.assertEqual(client.connections_established, 2)
            self.assertEqual(client.reconnect_count, 1)
        finally:
            await client.close()
            server.close()
            await server.wait_closed()

    async def test_tcp_remote_eof_reconnects_at_next_command(self):
        accepted = []

        async def handler(reader, writer):
            accepted.append(writer)
            try:
                await reader.readuntil(b'\r')
                writer.write(b'~01@MODEL VP-444\r\n')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        disconnected = []
        client = protocol.KramerClient('127.0.0.1',
                                       server.sockets[0].getsockname()[1],
                                       timeout=0.25,
                                       on_disconnect=lambda: disconnected.append(True))
        try:
            self.assertEqual((await client.command('MODEL?')).payload, 'VP-444')
            for _ in range(100):
                if disconnected:
                    break
                await asyncio.sleep(0.002)
            self.assertFalse(client.connected)
            self.assertTrue(disconnected)
            self.assertEqual((await client.command('MODEL?')).payload, 'VP-444')
            self.assertEqual(client.reconnect_count, 1)
        finally:
            await client.close()
            server.close()
            await server.wait_closed()

    async def test_protocol2000_timeout_discards_old_stream_and_recovers(self):
        accepted = []

        async def handler(reader, writer):
            accepted.append(writer)
            try:
                while data := await reader.readexactly(4):
                    if len(accepted) > 1:
                        writer.write(bytes((0x45, 0x80, 0x82, 0x81)))
                        await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handler, '127.0.0.1', 0)
        client = p.Kramer2000Client('127.0.0.1',
                                     server.sockets[0].getsockname()[1], timeout=0.08)
        try:
            with self.assertRaises(p.Protocol2000Timeout):
                await client.command(5, 0, 1)
            self.assertFalse(client.connected)
            reply = await client.command(5, 0, 1)
            self.assertEqual(reply.output, 2)
            self.assertEqual(client.timeout_count, 1)
            self.assertEqual(client.reconnect_count, 1)
        finally:
            await client.close()
            server.close()
            await server.wait_closed()
