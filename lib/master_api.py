"""Minimal authenticated Master API client.

The game's ``qua`` codec wraps protobuf in AES-CBC and optionally gzip. Python's
public grpc API cannot select that content subtype, so the transport sends unary
gRPC frames over verified TLS/HTTP2 directly, including gRPC status trailers.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import io
import re
import socket
import ssl
import struct
import time
import zlib
from urllib.parse import unquote, urlsplit

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import requests
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError

from lib.http import create_session

_API_HOST = "api.game-gakuen-idolmaster.jp"
_FIREBASE_URL = "https://securetoken.googleapis.com/v1/token?key=AIzaSyCe_vKRW5Pc0rTXFksur-ZCDb_kRCxNhng"
_PLAY_URL = "https://play.google.com/store/apps/details?id=com.bandainamcoent.idolmaster_gakuen"
_QUA_KEY = b"Kb31v85u"
_AES_KEY = hashlib.md5(_QUA_KEY).digest()
_EPOCH_TICKS = 621355968000000000
_MAX_MESSAGE = 64 * 1024 * 1024
_TIMEOUT = 30
_HEADERS = {
    "x-platform": "Android",
    "x-device-name": "Pixel 7",
    "x-os-version": "Android OS 13 / API-33 (TQ3A.230901.001.C2)",
    "accept-language": "ja",
    "x-a-ise": "False",
    "x-a-isda": "False",
    "x-a-isop": "False",
    "x-a-isr": "False",
    "x-a-s": "adb9f0cb6bf3aa06f99cc15826dbbca7251f88369d38e1b4da5c5bc46ef3e951",
    "x-ad-id": "11ca2dbbd1d87224a04500e6ddfcc03f",
    "x-platform-user-id": "00000000-0000-0000-0000-000000000000",
    "user-agent": "grpc-csharp/2.37.0-dev grpc-c/15.0.0 (android; chttp2)",
    "accept-encoding": "identity,gzip",
}
_FIREBASE_HEADERS = {
    "X-Android-Package": "com.bandainamcoent.idolmaster_gakuen",
    "X-Android-Cert": "D05C4DC398804FEB2ADF30E8854500D2834EAFED",
    "Accept-Language": "en-US",
    "X-Client-Version": "Android/Fallback/X22003001/FirebaseCore-Android",
    "X-Firebase-GMPID": "1:544792984478:android:9124c0c2fb92a23780b48f",
    "X-Firebase-Client": "H4sIAAAAAAAAAKtWykhNLCpJSk0sKVayio7VUSpLLSrOzM9TslIyUqoFAFyivEQfAAAA",
    "X-Firebase-AppCheck": "eyJlcnJvciI6IlVOS05PV05fRVJST1IifQ==",
    "User-Agent": "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7 Build/TQ3A.230901.001.C2)",
}


class MasterApiError(RuntimeError):
    """A sanitized authentication, transport, or protocol error."""


def _messages() -> dict:
    """Define only the used wire fields, retaining the original names/numbers."""
    file = descriptor_pb2.FileDescriptorProto(
        name="master_api_minimal.proto", package="client.api", syntax="proto3"
    )
    field = descriptor_pb2.FieldDescriptorProto

    def add_field(message, name, number, kind, *, type_name="", repeated=False):
        item = message.field.add(name=name, number=number, type=kind)
        item.label = field.LABEL_REPEATED if repeated else field.LABEL_OPTIONAL
        if type_name:
            item.type_name = ".client.api." + type_name

    file.message_type.add(name="Empty")
    for name in ("SystemCheckRequest", "AuthLoginRequest"):
        message = file.message_type.add(name=name)
        add_field(message, "idToken", 1, field.TYPE_STRING)
    # Unknown System.Check fields are retained/skipped by protobuf itself.
    file.message_type.add(name="SystemCheckResponse")
    login = file.message_type.add(name="AuthLoginResponse")
    add_field(login, "gameAuthToken", 1, field.TYPE_STRING)
    master = file.message_type.add(name="MasterGetResponse")
    tag = master.nested_type.add(name="MasterTag")
    pack = master.nested_type.add(name="MasterTagPack")
    add_field(master, "masterTag", 1, field.TYPE_MESSAGE, type_name="MasterGetResponse.MasterTag")
    add_field(master, "protoHash", 2, field.TYPE_STRING)
    add_field(tag, "version", 1, field.TYPE_STRING)
    add_field(tag, "masterTagPacks", 2, field.TYPE_MESSAGE,
              type_name="MasterGetResponse.MasterTagPack", repeated=True)
    for name, number in (("type", 1), ("fileName", 2), ("cryptoKey", 4), ("downloadUrl", 5)):
        add_field(pack, name, number, field.TYPE_STRING)
    add_field(pack, "fileSize", 3, field.TYPE_INT32)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return {
        message.name: message_factory.GetMessageClass(
            pool.FindMessageTypeByName("client.api." + message.name)
        )
        for message in file.message_type
    }


_MESSAGES = _messages()


def _gunzip(data: bytes) -> bytes:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            result = stream.read(_MAX_MESSAGE + 1)
    except (OSError, EOFError, zlib.error):
        raise MasterApiError("Invalid compressed Master API message") from None
    if len(result) > _MAX_MESSAGE:
        raise MasterApiError("Master API message exceeds size limit")
    return result


def _qua_encode(data: bytes, *, ticks: int | None = None, compress: bool = False) -> bytes:
    if not data:
        return b""
    if ticks is None:
        ticks = time.time_ns() // 1_000_000 * 10000 + _EPOCH_TICKS
    header = struct.pack("<Q", ticks)
    if compress:
        data = gzip.compress(data, mtime=0)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    iv = hashlib.md5(_QUA_KEY + header).digest()
    cipher = Cipher(algorithms.AES(_AES_KEY), modes.CBC(iv)).encryptor()
    return bytes((10, 0, int(compress), 8)) + header + cipher.update(padded) + cipher.finalize()


def _qua_decode(data: bytes) -> bytes:
    if not data:
        return b""
    if (len(data) < 4 or data[1] != 0 or data[2] not in (0, 1)
            or not data[3] or data[0] != data[3] + 2):
        raise MasterApiError("Invalid Master API codec header")
    header_end = 4 + data[3]
    encrypted_length = len(data) - header_end
    if encrypted_length <= 0 or encrypted_length % 16:
        raise MasterApiError("Invalid Master API encrypted message length")
    iv = hashlib.md5(_QUA_KEY + data[4:header_end]).digest()
    decryptor = Cipher(algorithms.AES(_AES_KEY), modes.CBC(iv)).decryptor()
    padded = decryptor.update(data[header_end:]) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        decoded = unpadder.update(padded) + unpadder.finalize()
    except ValueError:
        raise MasterApiError("Invalid Master API message padding") from None
    return _gunzip(decoded) if data[2] else decoded


def _grpc_decode(data: bytes, encoding: str) -> bytes:
    if len(data) < 5:
        raise MasterApiError("Truncated Master API gRPC frame")
    compressed, length = struct.unpack(">BI", data[:5])
    if compressed not in (0, 1) or length != len(data) - 5 or length > _MAX_MESSAGE:
        raise MasterApiError("Invalid Master API gRPC frame")
    payload = data[5:]
    if compressed:
        if encoding != "gzip":
            raise MasterApiError("Unsupported Master API gRPC compression")
        payload = _gunzip(payload)
    return _qua_decode(payload)


def _open_socket():
    """Honor requests' proxy/NO_PROXY selection before TLS to the game server."""
    url = f"https://{_API_HOST}/"
    proxy_url = requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))
    if not proxy_url:
        return socket.create_connection((_API_HOST, 443), timeout=_TIMEOUT)
    proxy = urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
    if proxy.scheme != "http" or not proxy.hostname:
        raise MasterApiError("Master API RPC requires an HTTP CONNECT proxy (HTTPS_PROXY=http://host:port)")
    headers = {}
    if proxy.username is not None:
        credentials = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode("ascii")
    connection = http.client.HTTPConnection(proxy.hostname, proxy.port or 80, timeout=_TIMEOUT)
    connection.set_tunnel(_API_HOST, 443, headers=headers)
    try:
        connection.connect()
    except Exception:
        connection.close()
        raise
    raw = connection.sock
    connection.sock = None  # Ownership passes to the TLS transport.
    return raw


class _QuaTransport:
    """Sequential unary gRPC calls on one verified HTTP/2 connection."""

    def __init__(self):
        self._socket = None
        self._connection = None

    def close(self):
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        self._connection = None

    def _connect(self):
        context = ssl.create_default_context()
        context.set_alpn_protocols(["h2"])
        raw = _open_socket()
        try:
            self._socket = context.wrap_socket(raw, server_hostname=_API_HOST)
        except Exception:
            raw.close()
            raise
        if self._socket.selected_alpn_protocol() != "h2":
            raise MasterApiError("Master API server did not negotiate HTTP/2")
        self._connection = h2.connection.H2Connection(
            config=h2.config.H2Configuration(client_side=True, header_encoding="utf-8")
        )
        self._connection.initiate_connection()
        self._socket.sendall(self._connection.data_to_send())

    def call(self, method: str, payload: bytes, headers: dict) -> bytes:
        try:
            return self._call(method, payload, headers)
        except MasterApiError:
            self.close()
            raise
        except (OSError, http.client.HTTPException, h2.exceptions.H2Error, ValueError):
            self.close()
            raise MasterApiError("Master API HTTP/2 connection failed") from None

    def _call(self, method: str, payload: bytes, headers: dict) -> bytes:
        if self._socket is None:
            self._connect()
        connection = self._connection
        stream = connection.get_next_available_stream_id()
        connection.send_headers(stream, [
            (":method", "POST"), (":scheme", "https"),
            (":authority", _API_HOST), (":path", "/client.api." + method),
            ("content-type", "application/grpc+qua"), ("te", "trailers"),
            ("grpc-accept-encoding", "identity,gzip"),
            ("grpc-timeout", f"{_TIMEOUT}S"), *headers.items(),
        ])
        encoded = _qua_encode(payload)
        frame = struct.pack(">BI", 0, len(encoded)) + encoded
        offset = 0
        response = bytearray()
        response_headers = {}
        deadline = time.monotonic() + _TIMEOUT
        ended = False
        while not ended:
            while offset < len(frame):
                size = min(connection.local_flow_control_window(stream),
                           connection.max_outbound_frame_size, len(frame) - offset)
                if size <= 0:
                    break
                connection.send_data(stream, frame[offset:offset + size],
                                     end_stream=offset + size == len(frame))
                offset += size
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MasterApiError("Master API RPC timed out")
            self._socket.settimeout(remaining)
            outgoing = connection.data_to_send()
            if outgoing:
                self._socket.sendall(outgoing)
            incoming = self._socket.recv(65536)
            if not incoming:
                raise MasterApiError("Master API server closed an incomplete RPC")
            for event in connection.receive_data(incoming):
                if isinstance(event, h2.events.ConnectionTerminated):
                    raise MasterApiError("Master API HTTP/2 connection terminated")
                if getattr(event, "stream_id", None) != stream:
                    continue
                if isinstance(event, (h2.events.ResponseReceived, h2.events.TrailersReceived)):
                    response_headers.update(event.headers)
                elif isinstance(event, h2.events.DataReceived):
                    connection.acknowledge_received_data(event.flow_controlled_length, stream)
                    response.extend(event.data)
                    if len(response) > _MAX_MESSAGE + 5:
                        raise MasterApiError("Master API message exceeds size limit")
                elif isinstance(event, h2.events.StreamReset):
                    raise MasterApiError("Master API HTTP/2 stream reset")
                elif isinstance(event, h2.events.StreamEnded):
                    ended = True
        # Flush acknowledgements even when the final DATA ended the stream.
        outgoing = connection.data_to_send()
        if outgoing:
            self._socket.sendall(outgoing)
        if response_headers.get(":status") != "200":
            raise MasterApiError("Master API RPC returned an unsuccessful HTTP status")
        content_type = response_headers.get("content-type", "").split(";", 1)[0]
        if content_type not in ("application/grpc", "application/grpc+qua"):
            raise MasterApiError("Master API RPC returned an invalid content type")
        status = response_headers.get("grpc-status")
        if status != "0":
            # grpc-message may contain authentication material; never display it.
            safe_status = status if status and status.isascii() and status.isdigit() else "missing"
            raise MasterApiError(f"Master API RPC failed (gRPC status {safe_status})")
        return _grpc_decode(bytes(response), response_headers.get("grpc-encoding", "identity"))


class MasterApiClient:
    """Exchange Firebase refresh token for fresh credentials and fetch the Master manifest."""

    def __init__(self, config: dict):
        self._config = config
        self._session = create_session()
        self._transport = _QuaTransport()

    def close(self):
        self._transport.close()
        self._session.close()

    def _refresh(self) -> str:
        raw_token = self._config.get("refresh_token")
        refresh_token = raw_token.strip() if isinstance(raw_token, str) else ""
        if not refresh_token:
            raise MasterApiError("Master refresh token is required; configure master.refresh_token")
        try:
            with self._session.post(
                _FIREBASE_URL,
                headers=_FIREBASE_HEADERS,
                json={"grantType": "refresh_token", "refreshToken": refresh_token},
                timeout=_TIMEOUT,
            ) as response:
                if response.status_code != 200:
                    raise MasterApiError("Master Firebase token refresh failed")
                result = response.json()
        except (requests.RequestException, ValueError):
            raise MasterApiError("Master Firebase token refresh failed") from None
        if not isinstance(result, dict) or any(
            not isinstance(result.get(key), str) or not result[key].strip()
            for key in ("id_token", "refresh_token")
        ):
            raise MasterApiError("Master Firebase response has no valid tokens")
        return result["id_token"]

    def _app_version(self) -> str:
        raw_version = self._config.get("app_version")
        if raw_version is None:
            version = ""
        elif isinstance(raw_version, str):
            version = raw_version.strip()
        else:
            version = str(raw_version).strip()
        if not version:
            try:
                with self._session.get(
                    _PLAY_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=_TIMEOUT,
                ) as response:
                    if response.status_code == 200:
                        for script in re.findall(r"<script\b[^>]*>(.*?)</script>", response.text, re.S | re.I):
                            if re.search(r"key:\s*['\"]ds:5['\"]", script):
                                match = re.search(r'\[\[\["([\d.]+)"\]\],\[\[\[\d+\]\],\[\[\[\d+,"', script)
                                if match:
                                    version = match[1]
                                    break
            except requests.RequestException:
                pass
        if not version or not re.fullmatch(r"\d+(?:\.\d+)+", version):
            raise MasterApiError("Cannot discover game app version; configure master.app_version")
        return version

    def _rpc(self, method: str, request, response_name: str, headers: dict):
        raw = self._transport.call(method, request.SerializeToString(), headers)
        response = _MESSAGES[response_name]()
        try:
            response.ParseFromString(raw)
        except DecodeError:
            raise MasterApiError("Invalid Master API protobuf response") from None
        return response

    def fetch_master(self) -> dict:
        id_token = self._refresh()
        headers = {**_HEADERS, "x-app-version": self._app_version()}
        self._rpc("System/Check", _MESSAGES["SystemCheckRequest"](), "SystemCheckResponse", headers)
        self._rpc("System/Check", _MESSAGES["SystemCheckRequest"](idToken=id_token),
                  "SystemCheckResponse", headers)
        login = self._rpc("Auth/Login", _MESSAGES["AuthLoginRequest"](idToken=id_token),
                          "AuthLoginResponse", headers)
        if not login.gameAuthToken.strip():
            raise MasterApiError("Master API login returned no game authentication token")
        headers["x-auth-token"] = login.gameAuthToken
        master = self._rpc("Master/Get", _MESSAGES["Empty"](), "MasterGetResponse", headers)
        tag = master.masterTag
        if not tag.version.strip() or not tag.masterTagPacks:
            raise MasterApiError("Master API returned an empty Master manifest")
        packs = []
        for pack in tag.masterTagPacks:
            if not all(value.strip() for value in (pack.type, pack.downloadUrl, pack.cryptoKey)):
                raise MasterApiError("Master API returned an incomplete Master pack")
            packs.append({"type": pack.type, "download_url": pack.downloadUrl, "crypto_key": pack.cryptoKey})
        return {"version": tag.version, "packs": packs}
