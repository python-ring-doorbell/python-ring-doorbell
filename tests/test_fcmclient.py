"""The tests for the Ring push client."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import ssl
from base64 import urlsafe_b64encode
from typing import TYPE_CHECKING, Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from cryptography.x509.oid import NameOID
from firebase_messaging import FcmPushClient, FcmPushClientRunState, FcmRegisterConfig
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza
from http_ece import encrypt
from ring_doorbell.listen.fcmclient import RingFcmPushClient, normalize_webpush_header

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

APP_ID = "wp:receiver.push.com#test"
PERSISTENT_ID = "0:1234567890123456%0000000000000000"
PAYLOAD = b'{"foo": "bar"}'


def _b64(data: bytes, *, padded: bool = True) -> str:
    encoded = urlsafe_b64encode(data).decode("ascii")
    return encoded if padded else encoded.rstrip("=")


def _public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


class PushMessageFactory:
    """Encrypts payloads the way a Web Push sender does."""

    def __init__(self) -> None:
        """Create the key pair and secret of the receiving client."""
        self._receiver_key = ec.generate_private_key(ec.SECP256R1())
        self._auth_secret = os.urandom(16)
        self.credentials = {
            "keys": {
                "private": _b64(
                    self._receiver_key.private_bytes(
                        Encoding.DER, PrivateFormat.PKCS8, NoEncryption()
                    )
                ),
                "public": _b64(_public_bytes(self._receiver_key)),
                "secret": _b64(self._auth_secret),
            },
            "gcm": {"app_id": APP_ID},
        }

    def message(self, *, vapid: bool, padded: bool) -> DataMessageStanza:
        """Return an encrypted message, with or without a VAPID signature key."""
        sender_key = ec.generate_private_key(ec.SECP256R1())
        salt = os.urandom(16)
        crypto_key = f"dh={_b64(_public_bytes(sender_key), padded=padded)}"
        if vapid:
            vapid_key = ec.generate_private_key(ec.SECP256R1())
            crypto_key += f"; p256ecdsa={_b64(_public_bytes(vapid_key), padded=False)}"

        msg = DataMessageStanza()
        msg.persistent_id = PERSISTENT_ID
        msg.raw_data = encrypt(
            PAYLOAD,
            salt=salt,
            private_key=sender_key,
            dh=_public_bytes(self._receiver_key),
            version="aesgcm",
            auth_secret=self._auth_secret,
        )
        for key, value in (
            ("subtype", APP_ID),
            ("crypto-key", crypto_key),
            ("encryption", f"salt={_b64(salt, padded=padded)}"),
        ):
            app_data = msg.app_data.add()
            app_data.key = key
            app_data.value = value
        return msg


@pytest.fixture
def factory() -> PushMessageFactory:
    return PushMessageFactory()


def _client(
    client_class: type[FcmPushClient],
    factory: PushMessageFactory,
    received: list[dict[str, Any]],
) -> FcmPushClient:
    return client_class(
        lambda notification, _persistent_id, _context: received.append(notification),
        FcmRegisterConfig("project", "app", "key", "sender"),
        factory.credentials,
    )


@pytest.mark.parametrize(
    ("header", "name", "expected"),
    [
        # A single parameter, as sent without VAPID.
        ("dh=AAAA", "dh", "dh=AAAA"),
        ("salt=BBBB", "salt", "salt=BBBB"),
        # VAPID adds p256ecdsa. The order of the parameters is not fixed.
        ("dh=AAAA; p256ecdsa=CCCC", "dh", "dh=AAAA"),
        ("p256ecdsa=CCCC;dh=AAAA", "dh", "dh=AAAA"),
        ("salt=BBBB; rs=4096", "salt", "salt=BBBB"),
        # Stripped padding is restored, existing padding is kept.
        ("dh=AAA; p256ecdsa=CCCC", "dh", "dh=AAA="),
        ("salt=BB", "salt", "salt=BB=="),
        ("salt=BB==", "salt", "salt=BB=="),
        # A header without the parameter is passed through.
        ("p256ecdsa=CCCC", "dh", "p256ecdsa=CCCC"),
        ("", "dh", ""),
    ],
)
def test_normalize_webpush_header(header: str, name: str, expected: str) -> None:
    assert normalize_webpush_header(header, name) == expected


@pytest.mark.parametrize(
    ("vapid", "padded"),
    [(False, True), (False, False), (True, True), (True, False)],
)
def test_data_message(factory: PushMessageFactory, vapid, padded) -> None:
    """Messages decrypt with and without a VAPID key or padding."""
    received: list[dict[str, Any]] = []
    client = _client(RingFcmPushClient, factory, received)

    client._handle_data_message(factory.message(vapid=vapid, padded=padded))

    assert received == [{"foo": "bar"}]


def test_vapid_message_fails_without_fix(factory: PushMessageFactory) -> None:
    """Guard that the message used above is the one that breaks the base class.

    This fails once firebase-messaging reads the header parameters by name.
    RingFcmPushClient._app_data_by_key can be removed at that point.
    """
    received: list[dict[str, Any]] = []
    client = _client(FcmPushClient, factory, received)

    with pytest.raises(ValueError, match=r"Incorrect padding|Invalid EC key"):
        client._handle_data_message(factory.message(vapid=True, padded=False))

    assert received == []


def test_undecodable_message_is_skipped(
    factory: PushMessageFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A message that can't be decrypted is logged and doesn't raise."""
    received: list[dict[str, Any]] = []
    client = _client(RingFcmPushClient, factory, received)
    msg = factory.message(vapid=False, padded=True)
    msg.raw_data = b"not an encrypted payload"

    with caplog.at_level(logging.ERROR, logger="ring_doorbell.listen.fcmclient"):
        client._handle_data_message(msg)

    assert received == []
    assert f"Unable to handle push message {PERSISTENT_ID}" in caplog.text


def _self_signed_tls(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Return server and client TLS contexts for a localhost certificate."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_file = tmp_path / "cert.pem"
    key_file = tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(cert_file, key_file)
    client = ssl.create_default_context(cafile=cert_file)
    return server, client


@contextlib.asynccontextmanager
async def _connected_client(
    factory: PushMessageFactory, tmp_path: Path
) -> AsyncIterator[tuple[RingFcmPushClient, list[asyncio.Task[Any]]]]:
    """Yield a started client connected to a server that never reads.

    The server never answers the TLS close, so a graceful close of the
    connection waits for the TLS shutdown timeout.
    """
    server_tls, client_tls = _self_signed_tls(tmp_path)
    connected = asyncio.Event()
    server_writers: list[asyncio.StreamWriter] = []

    async def handle(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writer.transport.pause_reading()  # type: ignore[attr-defined]
        server_writers.append(writer)
        connected.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=server_tls)
    port = server.sockets[0].getsockname()[1]
    client = _client(RingFcmPushClient, factory, [])
    assert isinstance(client, RingFcmPushClient)

    async def connect() -> bool:
        client.reader, client.writer = await asyncio.open_connection(
            "127.0.0.1", port, ssl=client_tls, server_hostname="localhost"
        )
        return True

    async def login() -> None:
        client.run_state = FcmPushClientRunState.STARTED

    async def monitor() -> None:
        await connected.wait()

    client._connect_with_retry = connect  # type: ignore[method-assign]
    client._login = login  # type: ignore[method-assign]
    client._do_monitor = monitor  # type: ignore[method-assign]

    await client.start()
    await connected.wait()
    await asyncio.sleep(0.1)
    tasks = list(client.tasks)
    client_writer = client.writer
    try:
        yield client, tasks
    finally:
        for writer in [*server_writers, client_writer]:
            if writer is not None:
                writer.transport.abort()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.nolistenmock
@pytest.mark.allow_hosts(["127.0.0.1"])
async def test_stop_waits_for_listen_task(
    factory: PushMessageFactory, tmp_path: Path
) -> None:
    """stop() returns once the listen task has finished."""
    async with _connected_client(factory, tmp_path) as (client, tasks):
        await asyncio.wait_for(client.stop(), timeout=10)

        assert all(task.done() for task in tasks)


@pytest.mark.nolistenmock
@pytest.mark.allow_hosts(["127.0.0.1"])
async def test_cancelled_listen_task_finishes(
    factory: PushMessageFactory, tmp_path: Path
) -> None:
    """A cancelled listen task finishes without waiting for the TLS close.

    Home Assistant cancels the task directly at shutdown, without calling
    stop(), and reports a task still running after 5 seconds as one that
    could not be canceled.
    """
    async with _connected_client(factory, tmp_path) as (_, tasks):
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=1)

        assert not pending
