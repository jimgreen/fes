"""Independent wire fixtures for the standard-library IEC104 engine (unittest)."""
from datetime import datetime, timezone
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from core import iec104_python as protocol
from tools.verify_iec104_wire_contracts import RawPeer


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class IEC104PythonWireTests(unittest.TestCase):
    def test_hostname_retries_other_resolved_addresses(self):
        server = protocol.Server(ip='127.0.0.1', port=port())
        server.add_station(1).add_point(1, protocol.Type.M_SP_NA_1)
        real_resolve = socket.getaddrinfo

        def resolve(host, target_port, *args, **kwargs):
            if host == 'iec104.test':
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.2', target_port)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', target_port)),
                ]
            return real_resolve(host, target_port, *args, **kwargs)

        with patch.object(socket, 'getaddrinfo', resolve):
            client = protocol.Client()
            connection = client.add_connection('iec104.test', server.port, init=protocol.Init.NONE)
            connection.add_station(1).add_point(1, protocol.Type.M_SP_NA_1)
            try:
                server.start()
                client.start()
                deadline = time.monotonic() + 4
                while connection.state != protocol.ConnectionState.OPEN:
                    self.assertLess(time.monotonic(), deadline, connection.last_error)
                    time.sleep(.01)
                self.assertTrue(connection.interrogation(1))
            finally:
                client.stop()
                server.stop()

    def test_codec_cp24_and_cp56_are_explicit_utc_calendar(self):
        stamp = datetime(2026, 11, 15, 12, 34, 56, 789000, timezone.utc)
        for typ, suffix in (
            (2, bytes.fromhex('d5dd22')),
            (30, bytes.fromhex('d5dd220cef0b1a')),
        ):
            data = protocol.encode_information(typ, protocol.SingleInfo(True, recorded_at=stamp))
            self.assertEqual(data, b'\x01' + suffix)
            info = protocol.decode_information(typ, data, reference=stamp)
            self.assertIs(info.value, True)
            self.assertEqual(info.recorded_at, stamp)

    def test_window_ack_and_sequence_error_close_only_offending_connection(self):
        server = protocol.Server(ip='127.0.0.1', port=port())
        server.protocol_parameters.send_window_size = 2
        point = server.add_station(1).add_point(1, protocol.Type.M_SP_NA_1)
        server.start()
        try:
            with socket.create_connection(('127.0.0.1', server.port), timeout=2) as sock:
                raw = RawPeer(sock)
                raw.u(7)
                self.assertEqual(raw.receive()[2], 11)
                for value in (True, False, True):
                    point.value = value
                    self.assertTrue(point.transmit(protocol.Cot.SPONTANEOUS))
                sock.settimeout(2)
                data = b''
                while len(data) < 32:
                    data += sock.recv(32 - len(data))
                self.assertEqual(len(data), 32)
                self.assertEqual([data[2], data[18]], [0, 2])
                sock.settimeout(.15)
                with self.assertRaises(socket.timeout):
                    sock.recv(1)
                sock.sendall(bytes.fromhex('680401000400'))
                raw.rx = 2
                self.assertEqual(raw.receive()[2], 4)
                sock.sendall(bytes.fromhex('680e0e00060064010600010000000014'))
                sock.settimeout(2)
                self.assertEqual(sock.recv(1), b'')
            with socket.create_connection(('127.0.0.1', server.port), timeout=2) as sock:
                raw = RawPeer(sock)
                raw.u(7)
                self.assertEqual(raw.receive()[2], 11)
        finally:
            server.stop()

    def test_configured_asdu_limit_is_enforced_for_batching(self):
        server = protocol.Server(ip='127.0.0.1', port=port())
        server.protocol_parameters.max_asdu_length = 24
        station = server.add_station(1)
        points = [station.add_point(i, protocol.Type.M_ME_NC_1) for i in range(1, 13)]
        for p in points:
            p.value = float(p.io_address)
        server.start()
        try:
            with socket.create_connection(('127.0.0.1', server.port), timeout=2) as sock:
                raw = RawPeer(sock)
                raw.u(7)
                raw.until(lambda f: f[2] == 11)
                self.assertTrue(server.transmit_batch(protocol.Batch(protocol.Cot.SPONTANEOUS, points)))
                count = 0
                while count < len(points):
                    frame = raw.receive()
                    if frame[2] & 1:
                        continue
                    self.assertLessEqual(len(frame) - 6, 24)
                    count += frame[7] & 127
                self.assertEqual(count, len(points))
        finally:
            server.stop()

    def test_standard_library_only_without_site_packages(self):
        code = """
import socket, sys
from core.iec104_python import Server, Client, Type, Init, Cot
import time
with socket.socket() as s:
    s.bind(('127.0.0.1',0)); port=s.getsockname()[1]
server=Server(ip='127.0.0.1',port=port)
p=server.add_station(1).add_point(1,Type.M_SP_NA_1);p.value=True
client=Client(command_timeout_ms=1000)
c=client.add_connection('127.0.0.1',port,Init.NONE)
q=c.add_station(1).add_point(1,Type.M_SP_NA_1)
try:
    server.start();client.start()
    end=time.monotonic()+3
    while c.state.name!='OPEN' and time.monotonic()<end: time.sleep(.01)
    assert c.interrogation(1)
    assert q.value is True
    assert not any(k=='c104' or k.startswith('c104.') for k in sys.modules)
finally:
    client.stop();server.stop()
"""
        subprocess.run([sys.executable, '-S', '-c', code], check=True, timeout=10)

    def test_t1_timeout_and_t3_testfr(self):
        server = protocol.Server(ip='127.0.0.1', port=port())
        server.protocol_parameters.keep_alive_interval = .12
        server.protocol_parameters.message_timeout = .25
        server.start()
        try:
            with socket.create_connection(('127.0.0.1', server.port), timeout=2) as sock:
                raw = RawPeer(sock)
                raw.u(7)
                raw.until(lambda f: f[2] == 11)
                self.assertEqual(raw.until(lambda f: f[2] == 67, timeout=1), bytes.fromhex('680443000000'))
                sock.settimeout(1)
                self.assertEqual(sock.recv(6), b'')
        finally:
            server.stop()

    def test_malformed_frame_closes_connection(self):
        frames = [
            '68050100000000',
            '68050700000000',
            '680401000200',
            '68080e00000001020304',
        ]
        for frame in frames:
            with self.subTest(frame=frame):
                server = protocol.Server(ip='127.0.0.1', port=port())
                server.start()
                try:
                    with socket.create_connection(('127.0.0.1', server.port), timeout=2) as sock:
                        raw = RawPeer(sock)
                        raw.u(7)
                        raw.until(lambda f: f[2] == 11)
                        sock.sendall(bytes.fromhex(frame))
                        sock.settimeout(2)
                        self.assertEqual(sock.recv(1), b'')
                finally:
                    server.stop()

    def test_invalid_control_flags_never_invoke_application(self):
        cases = [
            (45, 6 | 128, b'\x01'),
            (45, 6 | 64, b'\x01'),
            (45, 6, b'\x03'),
            (58, 6, bytes.fromhex('010000800101011a')),
            (58, 6, bytes.fromhex('010000000100001a')),
        ]
        for typ, cot, payload in cases:
            with self.subTest(typ=typ, cot=cot):
                server = protocol.Server(ip='127.0.0.1', port=port())
                point = server.add_station(1).add_point(1, protocol.Type(typ))
                commands = []
                point.on_receive(lambda *args: commands.append(args) or protocol.ResponseState.SUCCESS)
                server.start()
                try:
                    with socket.create_connection(('127.0.0.1', server.port), timeout=2) as sock:
                        raw = RawPeer(sock)
                        raw.u(7)
                        raw.until(lambda f: f[2] == 11)
                        raw.asdu(bytes((typ, 1, cot, 0, 1, 0, 1, 0, 0)) + payload)
                        reply = raw.until(lambda f: len(f) > 12 and f[6] == typ)
                        self.assertEqual(reply[8] & 127, 7 | 64)
                        self.assertEqual(commands, [])
                finally:
                    server.stop()

    def test_sequence_wrap_t2_ack_and_explicit_testfr(self):
        from client.iec104 import IEC104Master
        from server.iec104_server import IEC104Server

        server = IEC104Server(ip='127.0.0.1', port=port(), t2=.05)
        server.add_point('yx', 1, value=True)
        client = IEC104Master('127.0.0.1', server.port, init='NONE', t2=.05)
        client.add_point('yx', 1)
        try:
            server.start()
            client.connect(2)
            outbound = server.server._reactor.links[0]
            inbound = client.connection._link
            outbound.send_sequence = outbound.ack_sequence = 32767
            inbound.receive_sequence = 32767
            for value in (False, True):
                server.update('yx', 1, value)
            deadline = time.monotonic() + 2
            while outbound.outstanding or client.value('yx', 1).value is not True:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            self.assertEqual(outbound.send_sequence, 1)
            self.assertEqual(outbound.ack_sequence, 1)
            self.assertTrue(client.test_fr())
        finally:
            client.close()
            server.stop()

    def test_cp24_adapter_roundtrip(self):
        from client.iec104 import IEC104Master
        from server.iec104_server import IEC104Server

        cases = [
            ('yx', 1, True, 2),
            ('yx', 3, True, 4),
            ('yx', 5, -4, 6),
            ('yc', 9, .25, 10),
            ('yc', 11, -123, 12),
            ('yc', 13, 12.5, 14),
        ]
        for kind, base, value, typ in cases:
            with self.subTest(kind=kind, base=base):
                server = IEC104Server(ip='127.0.0.1', port=port())
                server.add_point(kind, 1, data_type=base, time_tag='CP24Time2a', value=value)
                client = IEC104Master('127.0.0.1', server.port, init='NONE')
                p = client.add_point(kind, 1, data_type=base, time_tag='CP24Time2a')
                try:
                    server.start()
                    client.connect(2)
                    client.general_interrogation()
                    sample = client.value(kind, 1)
                    self.assertEqual(int(p.type), typ)
                    self.assertEqual(sample.value, value)
                    self.assertLess(abs((sample.recorded_at - datetime.now(timezone.utc)).total_seconds()), 2)
                finally:
                    client.close()
                    server.stop()

    def test_connecting_link_defers_tcp_nodelay_until_established(self):
        from core.iec104_python.transport import Link
        from core.iec104_python.types import ProtocolParameters

        calls = []

        class PendingWindowsSocket:
            def __init__(self):
                self.connected = False

            def setblocking(self, flag):
                calls.append(('setblocking', flag))

            def setsockopt(self, level, optname, value):
                calls.append(('setsockopt', level, optname, value, self.connected))
                if optname == socket.TCP_NODELAY and not self.connected:
                    raise OSError(22, 'WSAEINVAL')

            def getpeername(self):
                return ('198.120.0.200', 8404)

        class DummyOwner:
            protocol_parameters = ProtocolParameters()

            def __init__(self):
                self.connected_links = []

            def _connected(self, link):
                self.connected_links.append(link)

        sock = PendingWindowsSocket()
        owner = DummyOwner()
        link = Link(None, sock, owner, connecting=True)
        # 握手未完成时不得调用 TCP_NODELAY（否则 Windows Winsock 报 WinError 10022）
        self.assertEqual([c for c in calls if c[0] == 'setsockopt'], [])
        sock.connected = True
        link.established()
        self.assertEqual(len([c for c in calls if c[0] == 'setsockopt']), 1)
        self.assertEqual(owner.connected_links, [link])

    def test_connect_timeout_error_includes_underlying_last_error(self):
        from client.iec104 import IEC104Error, IEC104Master

        master = IEC104Master('127.0.0.1', port(), init='NONE')
        master._started = True
        master._connection.last_error = '模拟底层 socket 异常'
        with self.assertRaisesRegex(IEC104Error, '模拟底层 socket 异常'):
            master.connect(timeout=0.05)

    def test_out_of_range_quality_does_not_abort_general_interrogation(self):
        from client.iec104 import IEC104Master
        from server.iec104_server import IEC104Server

        server = IEC104Server(ip='127.0.0.1', port=port())
        server.add_point('yc', 1, data_type=13, value=220.5)
        server.add_point('yc', 2, data_type=13, value=-12.25)
        server.add_point('yx', 1, data_type=30, value=True)
        # 模拟业务库扩展状态码（>255 或负值）进入监视量质量位
        server.update_monitoring([
            ('yc', 1, 220.5, 256),
            ('yc', 2, -12.25, -1),
            ('yx', 1, True, 0x100 | 0x80),
        ], transmit=False)
        client = IEC104Master('127.0.0.1', server.port, init='NONE')
        client.add_point('yc', 1, data_type=13)
        client.add_point('yc', 2, data_type=13)
        client.add_point('yx', 1, data_type=30)
        try:
            server.start()
            client.connect(2)
            self.assertTrue(client.general_interrogation())
            self.assertAlmostEqual(client.value('yc', 1).value, 220.5, places=3)
            self.assertAlmostEqual(client.value('yc', 2).value, -12.25, places=3)
            self.assertIs(client.value('yx', 1).value, True)
            self.assertEqual(int(client.value('yc', 1).quality), 128)
        finally:
            client.close()
            server.stop()

    def test_accept_uses_peer_from_accept_and_cleans_up_on_established_error(self):
        import errno
        from core.iec104_python.transport import Link, Reactor
        from core.iec104_python.types import ProtocolParameters

        class DisconnectedAcceptedSock:
            def __init__(self):
                self.closed = False

            def setblocking(self, _):
                pass

            def setsockopt(self, *_):
                pass

            def getpeername(self):
                raise OSError(errno.ENOTCONN, 'Transport endpoint is not connected')

            def shutdown(self, *_):
                raise OSError(errno.ENOTCONN, 'not connected')

            def close(self):
                self.closed = True

        class DummySelector:
            def __init__(self):
                self.registered = {}

            def register(self, fileobj, events, data):
                self.registered[fileobj] = (events, data)

            def unregister(self, fileobj):
                self.registered.pop(fileobj, None)

        class DummyOwner:
            protocol_parameters = ProtocolParameters()

            def __init__(self, fail_connected=False):
                self.fail_connected = fail_connected
                self.connected_peers = []
                self.closed = []

            def _connected(self, link):
                if self.fail_connected:
                    raise OSError(errno.ENOTCONN, 'Transport endpoint is not connected')
                self.connected_peers.append(link.peer)

            def _closed(self, link, reason):
                self.closed.append(reason)

        # 1. 传入 accept 返回的 peer 时，即使 getpeername 报 ENOTCONN 也不崩溃
        owner = DummyOwner()
        reactor = Reactor(owner)
        reactor.selector = DummySelector()
        sock = DisconnectedAcceptedSock()
        link = Link(reactor, sock, owner, connecting=False, peer=('198.120.0.246', 54321))
        reactor.add(link)
        self.assertEqual(owner.connected_peers, [('198.120.0.246', 54321)])

        # 2. 若 established 抛出异常，Reactor.add 必须清理 selector 与 links
        owner2 = DummyOwner(fail_connected=True)
        reactor2 = Reactor(owner2)
        reactor2.selector = DummySelector()
        sock2 = DisconnectedAcceptedSock()
        link2 = Link(reactor2, sock2, owner2, connecting=False, peer=('198.120.0.246', 54322))
        with self.assertRaises(OSError):
            reactor2.add(link2)
        self.assertTrue(sock2.closed)
        self.assertEqual(reactor2.links, [])
        self.assertEqual(reactor2.selector.registered, {})

    def test_scdfe_s_logs_protocol_disconnect_error_to_runtime_log(self):
        from pathlib import Path
        import tempfile
        from scdfe_c.web.service import ScadaStore
        from scdfe_s.web.iec104_service import IEC104Service

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = ScadaStore(Path(tmp.name) / 's.db')
        self.addCleanup(store.close)
        listen_port = port()
        store.create_row('fes_rtu_define', {'rtu_id': 1, 'channel_id': 1, 'channel_type': 'iec104', 'name': '测试'})
        store.create_row('fes_channel_iec104_define', {
            'id': 1, 'channel_id': 1, 'rtu_addr': 1, 'remote_host': '127.0.0.1', 'remote_port': listen_port,
        })
        store.create_row('fes_yc_define', {'rtu_id': 1, 'pnt_no': 1, 'name': 'U', 'value': 1.0})
        svc = IEC104Service(store, config_path=Path(tmp.name) / 'iec.json')
        self.addCleanup(svc.close)
        svc.start()
        with socket.create_connection(('127.0.0.1', listen_port), timeout=2) as raw_sock:
            # 发送畸形起始字节帧，触发服务端异常关闭并写入 ERROR 运行日志
            raw_sock.sendall(b'\x00\x04\x07\x00\x00\x00')
            raw_sock.settimeout(2)
            self.assertEqual(raw_sock.recv(16), b'')
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            errors = [item for item in svc.logs(50, 'runtime') if item.get('level') == 'ERROR']
            if any('链路异常断开' in item.get('message', '') for item in errors):
                break
            time.sleep(0.02)
        errors = [item for item in svc.logs(50, 'runtime') if item.get('level') == 'ERROR']
        self.assertTrue(any('链路异常断开' in item.get('message', '') for item in errors), errors)


if __name__ == '__main__':
    unittest.main()
