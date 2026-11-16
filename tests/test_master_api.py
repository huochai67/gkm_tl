import gzip
import hashlib
import struct
import unittest
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import h2.config
import h2.connection
import h2.events
import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from lib import master_api


def _response(value=None, *, status=200, text=""):
    response = Mock(status_code=status, text=text)
    response.json.return_value = value
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    return response


def _reference_encrypt(data, header=b"\x01\x02\x03\x04\x05\x06\x07\x08", compressed=False):
    """Independent translation of campus crypto/aes.go and marshaler.go."""
    if compressed:
        data = gzip.compress(data, mtime=0)
    amount = 16 - len(data) % 16
    data += bytes([amount]) * amount
    encryptor = Cipher(
        algorithms.AES(hashlib.md5(b"Kb31v85u").digest()),
        modes.CBC(hashlib.md5(b"Kb31v85u" + header).digest()),
    ).encryptor()
    return bytes((10, 0, int(compressed), 8)) + header + encryptor.update(data) + encryptor.finalize()


class QuaCodecTests(unittest.TestCase):
    def test_empty_messages_are_not_encrypted(self):
        self.assertEqual(master_api._qua_encode(b""), b"")
        self.assertEqual(master_api._qua_decode(b""), b"")
        self.assertEqual(master_api._grpc_decode(b"\0\0\0\0\0", "identity"), b"")

    def test_exact_reference_wire_bytes_and_block_padding(self):
        for length in (1, 15, 16, 17, 2048, 2049):
            data = b"x" * length
            with self.subTest(length=length):
                encoded = master_api._qua_encode(data, ticks=0x0807060504030201)
                self.assertEqual(encoded, _reference_encrypt(data))
                self.assertEqual(master_api._qua_decode(encoded), data)

    def test_internal_and_grpc_gzip_are_distinct_layers(self):
        data = b"large protobuf payload" * 500
        for compressed in (False, True):
            encoded = _reference_encrypt(data, compressed=compressed)
            self.assertEqual(master_api._qua_decode(encoded), data)
            wrapped = gzip.compress(encoded, mtime=0)
            frame = struct.pack(">BI", 1, len(wrapped)) + wrapped
            self.assertEqual(master_api._grpc_decode(frame, "gzip"), data)
        self.assertEqual(master_api._qua_decode(master_api._qua_encode(data, compress=True)), data)

    def test_rejects_malformed_envelopes_and_padding(self):
        good = _reference_encrypt(b"message")
        # CBC bit-flipping makes the final padding byte zero, not probabilistic.
        bad_padding = bytearray(_reference_encrypt(b"x" * 17))
        bad_padding[12 + 15] ^= 15
        malformed = [b"\x0a", good[:11], good[:-1], bytes((9,)) + good[1:],
                     good[:1] + b"\x01" + good[2:], good[:2] + b"\x02" + good[3:],
                     good[:3] + b"\0" + good[4:], bytes(bad_padding)]
        for data in malformed:
            with self.subTest(data=data.hex()), self.assertRaises(master_api.MasterApiError):
                master_api._qua_decode(data)
        # Correct AES padding but a compression flag on non-gzip plaintext.
        with self.assertRaises(master_api.MasterApiError):
            master_api._qua_decode(good[:2] + b"\x01" + good[3:])

    def test_rejects_truncated_multiple_and_unknown_compression_frames(self):
        for frame in (b"", b"\0" * 4, b"\0\0\0\0\x01", b"\0" * 10,
                      b"\x02\0\0\0\0", b"\x01\0\0\0\0"):
            with self.subTest(frame=frame), self.assertRaises(master_api.MasterApiError):
                master_api._grpc_decode(frame, "identity")

    def test_decompression_is_bounded(self):
        with patch.object(master_api, "_MAX_MESSAGE", 32):
            with self.assertRaises(master_api.MasterApiError):
                master_api._qua_decode(_reference_encrypt(b"x" * 33, compressed=True))


class _H2Peer:
    """An in-memory HTTP/2 server, exercising real h2 framing/flow control."""

    def __init__(self, payload, *, status="0", http_status="200", reset=False):
        self.connection = h2.connection.H2Connection(config=h2.config.H2Configuration(
            client_side=False, header_encoding="utf-8",
        ))
        self.connection.initiate_connection()
        self.payload = payload
        self.status = status
        self.http_status = http_status
        self.reset = reset
        self.headers = []
        self.requests = []
        self.window_updates = 0
        self.pending = None
        self.closed = False

    def selected_alpn_protocol(self):
        return "h2"

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        for event in self.connection.receive_data(data):
            if isinstance(event, h2.events.RequestReceived):
                self.headers.append(dict(event.headers))
                self.requests.append(bytearray())
            elif isinstance(event, h2.events.DataReceived):
                self.requests[-1].extend(event.data)
                self.connection.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            elif isinstance(event, h2.events.WindowUpdated):
                self.window_updates += 1
            elif isinstance(event, h2.events.StreamEnded):
                if self.reset:
                    self.connection.reset_stream(event.stream_id)
                    continue
                self.connection.send_headers(event.stream_id, [
                    (":status", self.http_status), ("content-type", "application/grpc+qua"),
                ])
                encoded = _reference_encrypt(self.payload)
                frame = struct.pack(">BI", 0, len(encoded)) + encoded
                self.pending = (event.stream_id, frame, 0)
        self._pump()

    def _pump(self):
        if self.pending is None:
            return
        stream, frame, offset = self.pending
        while offset < len(frame):
            size = min(self.connection.local_flow_control_window(stream),
                       self.connection.max_outbound_frame_size, len(frame) - offset)
            if size <= 0:
                break
            self.connection.send_data(stream, frame[offset:offset + size])
            offset += size
        if offset == len(frame):
            self.connection.send_headers(stream, [
                ("grpc-status", self.status), ("grpc-message", "private response detail"),
            ], end_stream=True)
            self.pending = None
        else:
            self.pending = (stream, frame, offset)

    def recv(self, size):
        result = self.connection.data_to_send(size)
        if not result:
            raise AssertionError("HTTP/2 peer stalled: flow control was not acknowledged")
        return result

    def close(self):
        self.closed = True


class ProxyTests(unittest.TestCase):
    def test_schemeless_proxy_opens_real_connect_tunnel(self):
        requests_seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                requests_seen.append(self.path)
                self.send_response(200)
                self.end_headers()
                if self.rfile.read(4) == b"ping":
                    self.wfile.write(b"tunnel-ready")

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict("os.environ", {"HTTPS_PROXY": f"127.0.0.1:{server.server_port}"}, clear=True):
                with master_api._open_socket() as connection:
                    connection.sendall(b"ping")
                    self.assertEqual(connection.recv(12), b"tunnel-ready")
            self.assertEqual(requests_seen, [f"{master_api._API_HOST}:443"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_no_proxy_bypasses_proxy_and_keeps_target(self):
        with patch.dict("os.environ", {
            "HTTPS_PROXY": "127.0.0.1:1", "NO_PROXY": master_api._API_HOST,
        }, clear=True), patch.object(master_api.socket, "create_connection") as connect:
            self.assertIs(master_api._open_socket(), connect.return_value)
            self.assertEqual(connect.call_args.args[0], (master_api._API_HOST, 443))


class TransportTests(unittest.TestCase):
    def _call(self, peer):
        transport = master_api._QuaTransport()
        context = Mock()
        context.wrap_socket.return_value = peer
        with patch.dict("os.environ", {}, clear=True), \
                patch.object(master_api.ssl, "create_default_context", return_value=context), \
                patch.object(master_api.socket, "create_connection", return_value=peer):
            try:
                result = transport.call("Master/Get", b"request", {"x-app-version": "1.2.3"})
            finally:
                transport.close()
        context.set_alpn_protocols.assert_called_once_with(["h2"])
        context.wrap_socket.assert_called_once_with(peer, server_hostname=master_api._API_HOST)
        return result

    def test_qua_content_type_trailers_and_large_response_flow_control(self):
        payload = bytes(range(256)) * 1000
        peer = _H2Peer(payload)
        self.assertEqual(self._call(peer), payload)
        headers = peer.headers[0]
        self.assertEqual(headers[":path"], "/client.api.Master/Get")
        self.assertEqual(headers["content-type"], "application/grpc+qua")
        self.assertEqual(headers["te"], "trailers")
        self.assertEqual(master_api._grpc_decode(bytes(peer.requests[0]), "identity"), b"request")
        self.assertGreater(peer.window_updates, 0)
        self.assertTrue(peer.closed)

    def test_application_errors_http_errors_and_stream_reset_are_sanitized(self):
        for options in ({"status": "16"}, {"http_status": "403"}, {"reset": True}):
            peer = _H2Peer(b"private payload", **options)
            with self.subTest(options=options), self.assertRaises(master_api.MasterApiError) as caught:
                self._call(peer)
            self.assertNotIn("private", str(caught.exception))
            self.assertTrue(peer.closed)

    def test_missing_trailer_status_is_not_success(self):
        with self.assertRaisesRegex(master_api.MasterApiError, "gRPC status missing"):
            self._call(_H2Peer(b"data", status=""))


class MasterApiClientTests(unittest.TestCase):
    def _client(self, *, config=None):
        client = master_api.MasterApiClient(config or {})
        self.addCleanup(client.close)
        client._session.close()
        client._session = Mock()
        client._session.post.return_value = _response({"id_token": "new-id", "refresh_token": "rotated"})
        client._session.get.return_value = _response(status=503)
        return client

    def test_refresh_always_uses_configured_token(self):
        client = self._client(config={"refresh_token": "  original  "})
        self.assertEqual(client._refresh(), "new-id")
        self.assertEqual(client._session.post.call_args.kwargs["json"]["refreshToken"], "original")
        # Subsequent refreshes continue exchanging the configured token rather than persisting rotation.
        self.assertEqual(client._refresh(), "new-id")
        self.assertEqual(client._session.post.call_args.kwargs["json"]["refreshToken"], "original")

    def test_missing_or_nonstring_token_fails_without_network(self):
        for bad in ({}, {"refresh_token": ""}, {"refresh_token": "   "}, {"refresh_token": None}):
            with self.subTest(config=bad):
                client = self._client(config=bad)
                with self.assertRaisesRegex(master_api.MasterApiError, "refresh token is required"):
                    client._refresh()
                client._session.post.assert_not_called()

    def test_refresh_failure_hides_response_body(self):
        client = self._client(config={"refresh_token": "existing"})
        for response in (_response(status=400, text="private-token"),
                         _response({"id_token": "private-token"}), _response([])):
            client._session.post.return_value = response
            with self.assertRaises(master_api.MasterApiError) as caught:
                client._refresh()
            self.assertNotIn("private-token", str(caught.exception))

    def test_configured_version_override_and_play_discovery(self):
        client = self._client(config={"app_version": "2.3.4"})
        self.assertEqual(client._app_version(), "2.3.4")
        client._session.get.assert_not_called()
        client._config["app_version"] = None
        client._session.get.return_value = _response(text='''
            <script>key: 'ds:5', data: [[['not-version']]]</script>
            <script>key: 'ds:5', data: [[["9.8.7"]],[[[1]],[[[2,"x"]]]]</script>
        ''')
        self.assertEqual(client._app_version(), "9.8.7")

    def test_missing_or_invalid_discovery_is_actionable(self):
        for cfg in ({}, {"app_version": 1.2}):
            with self.subTest(cfg=cfg):
                client = self._client(config=cfg)
                if not cfg:
                    with self.assertRaisesRegex(master_api.MasterApiError, "master.app_version"):
                        client._app_version()
                else:
                    self.assertEqual(client._app_version(), "1.2")

    def _api_client(self):
        client = self._client(config={"refresh_token": "original", "app_version": "1.2.3"})
        master = master_api._MESSAGES["MasterGetResponse"]()
        master.masterTag.version = "master-version"
        master.masterTag.masterTagPacks.add(type="primary", downloadUrl="https://example.test/master", cryptoKey="key")
        calls = []

        def call(method, payload, headers):
            calls.append((method, payload, dict(headers)))
            if method == "Auth/Login":
                return master_api._MESSAGES["AuthLoginResponse"](gameAuthToken="game-token").SerializeToString()
            if method == "Master/Get":
                return master.SerializeToString()
            return b""

        client._transport = Mock()
        client._transport.call.side_effect = call
        return client, master, calls

    def test_only_four_minimal_api_calls_and_exact_token_fields(self):
        client, master, calls = self._api_client()
        self.assertEqual(client.fetch_master(), {
            "version": "master-version", "packs": [{"type": "primary", "download_url": "https://example.test/master", "crypto_key": "key"}],
        })
        self.assertEqual([call[0] for call in calls], ["System/Check", "System/Check", "Auth/Login", "Master/Get"])
        self.assertEqual([call[1] for call in calls], [b"", b"\x0a\x06new-id", b"\x0a\x06new-id", b""])
        for _, _, headers in calls[:3]:
            self.assertNotIn("x-auth-token", headers)
        self.assertEqual(calls[-1][2]["x-auth-token"], "game-token")
        self.assertTrue(all(call[2]["x-app-version"] == "1.2.3" for call in calls))

    def test_rejects_empty_and_incomplete_manifests(self):
        for missing in ("version", "packs", "key", "url", "type"):
            client, master, _ = self._api_client()
            if missing == "version":
                master.masterTag.version = ""
            elif missing == "packs":
                del master.masterTag.masterTagPacks[:]
            else:
                field = {"key": "cryptoKey", "url": "downloadUrl", "type": "type"}[missing]
                setattr(master.masterTag.masterTagPacks[0], field, "")
            with self.subTest(missing=missing), self.assertRaises(master_api.MasterApiError):
                client.fetch_master()

    def test_empty_login_token_stops_before_master(self):
        client, _, calls = self._api_client()
        original = client._transport.call.side_effect
        client._transport.call.side_effect = lambda method, payload, headers: (
            b"" if method == "Auth/Login" else original(method, payload, headers)
        )
        with self.assertRaisesRegex(master_api.MasterApiError, "authentication token"):
            client.fetch_master()
        self.assertNotIn("Master/Get", [call[0] for call in calls])


if __name__ == "__main__":
    unittest.main()
