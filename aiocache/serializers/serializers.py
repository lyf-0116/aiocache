import hashlib
import hmac
import logging
import os
import pickle  # noqa: S403
import struct
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any, Optional

logger = logging.getLogger(__name__)

try:
    import ujson as json  # noqa: I900
except ImportError:
    logger.debug("ujson module not found, using json")
    import json  # type: ignore[no-redef]

try:
    import msgpack
except ImportError:
    msgpack = None
    logger.debug("msgpack not installed, MsgPackSerializer unavailable")


_NOT_SET = object()
_UNSET = object()


class BaseSerializer(ABC):

    DEFAULT_ENCODING: Optional[str] = "utf-8"

    def __init__(self, *args, encoding=_NOT_SET, **kwargs):
        self.encoding = self.DEFAULT_ENCODING if encoding is _NOT_SET else encoding
        super().__init__(*args, **kwargs)

    @abstractmethod
    def dumps(self, value: Any, /, key: Any = None) -> Any:
        """Serialise the value to be stored in the backend."""

    @abstractmethod
    def loads(self, value: Any, /, key: Any = None) -> Any:
        """Decode the value retrieved from the backend."""


class NullSerializer(BaseSerializer):
    """
    This serializer does nothing. Its only recommended to be used by
    :class:`aiocache.SimpleMemoryCache` because for other backends it will
    produce incompatible data unless you work only with str types because it
    store data as is.

    DISCLAIMER: Be careful with mutable types and memory storage. The following
    behavior is considered normal (same as ``functools.lru_cache``)::

        cache = Cache()
        my_list = [1]
        await cache.set("key", my_list)
        my_list.append(2)
        await cache.get("key")  # Will return [1, 2]
    """

    def dumps(self, value, /, key=None):
        """
        Returns the same value
        """
        return value

    def loads(self, value, /, key=None):
        """
        Returns the same value
        """
        return value


class StringSerializer(BaseSerializer):
    """
    Converts all input values to str. All return values are also str. Be
    careful because this means that if you store an ``int(1)``, you will get
    back '1'.

    The transformation is done by just casting to str in the ``dumps`` method.

    If you want to keep python types, use ``PickleSerializer``. ``JsonSerializer``
    may also be useful to keep type of simple python types.
    """

    def dumps(self, value, /, key=None):
        """
        Serialize the received value casting it to str.

        :param value: obj Anything support cast to str
        :returns: str
        """
        return str(value)

    def loads(self, value, /, key=None):
        """
        Returns value back without transformations
        """
        return value


class PickleSerializer(BaseSerializer):
    """
    Transform data to bytes using pickle.dumps and pickle.loads to retrieve it back.

    Pickle data is only safe to load when its origin and integrity can be established.
    When ``secret_key`` is configured, serialized values are prefixed with a signed
    header containing a format magic value, the serializer id and the cache key. Values
    without a valid header, with a different key, or with a bad MAC are treated as cache
    misses and are never passed to ``pickle.loads``.

    :param protocol: pickle protocol to use. Defaults to ``pickle.DEFAULT_PROTOCOL``.
    :param secret_key: key used to authenticate serialized values. May be ``str`` or
        ``bytes``. It is read from ``AIOCACHE_PICKLE_SECRET_KEY`` when omitted.
    :param serializer_id: identifier stored in the header. Defaults to ``b"pickle"``.
    :param allow_legacy: if true, unsigned values are still accepted. This is intended
        only as a temporary migration escape hatch.
    """

    DEFAULT_ENCODING = None

    MAGIC = b"AIOCACHE-PICKLE\x00"
    HEADER_MAGIC = MAGIC
    VERSION = 1
    SERIALIZER_ID = b"pickle"
    MAC_SIZE = hashlib.sha256().digest_size
    SECRET_ENV_VARS = (
        "AIOCACHE_PICKLE_SECRET_KEY",
        "AIOCACHE_SERIALIZER_SECRET_KEY",
        "AIOCACHE_SECRET_KEY",
    )

    def __init__(
        self,
        *args,
        protocol=pickle.DEFAULT_PROTOCOL,
        secret_key=_UNSET,
        signing_key=_UNSET,
        hmac_key=_UNSET,
        auth_key=_UNSET,
        secret=_UNSET,
        key=_UNSET,
        serializer_id=None,
        allow_legacy=False,
        **kwargs,
    ):
        if len(args) > 1:
            raise TypeError("PickleSerializer accepts at most one positional argument")
        if args and secret_key is _UNSET:
            secret_key = args[0]

        for alias in (signing_key, hmac_key, auth_key, secret, key):
            if alias is not _UNSET:
                if secret_key is not _UNSET:
                    raise TypeError("secret_key was provided more than once")
                secret_key = alias

        if secret_key is _UNSET:
            secret_key = next(
                (os.environ[name] for name in self.SECRET_ENV_VARS if os.environ.get(name)),
                None,
            )

        super().__init__(**kwargs)
        self.protocol = protocol
        self.secret_key = self._key_bytes(secret_key) if secret_key is not None else None
        self.serializer_id = (
            self._key_bytes(serializer_id)
            if serializer_id is not None
            else self._key_bytes(self.SERIALIZER_ID)
        )
        self.allow_legacy = allow_legacy

    @staticmethod
    def _key_bytes(key):
        if key is None:
            return None
        if isinstance(key, Enum):
            key = key.value
        if isinstance(key, str):
            return key.encode("utf-8")
        if isinstance(key, (bytes, bytearray, memoryview)):
            return bytes(key)
        return str(key).encode("utf-8")

    def _pack_header(self, key, payload):
        key = self._key_bytes(key) or b""
        serializer_id = self._key_bytes(self.serializer_id) or b""
        if len(serializer_id) > 255:
            raise ValueError("serializer_id is too long")

        prefix = b"".join(
            (
                self.MAGIC,
                struct.pack(">B", self.VERSION),
                struct.pack(">B", len(serializer_id)),
                serializer_id,
                struct.pack(">I", len(key)),
                key,
            )
        )
        mac = hmac.new(self.secret_key, prefix + payload, hashlib.sha256).digest()
        return prefix + mac + payload

    def _unpack_header(self, value, key):
        if not isinstance(value, (bytes, bytearray, memoryview)):
            return None
        value = bytes(value)

        magic_len = len(self.MAGIC)
        if not value.startswith(self.MAGIC):
            return None

        offset = magic_len
        if len(value) < offset + 2:
            return None
        version = value[offset]
        offset += 1
        if version != self.VERSION:
            return None

        serializer_id_len = value[offset]
        offset += 1
        if len(value) < offset + serializer_id_len + 4:
            return None
        serializer_id = value[offset : offset + serializer_id_len]
        offset += serializer_id_len
        if serializer_id != self.serializer_id:
            return None

        key_len = struct.unpack(">I", value[offset : offset + 4])[0]
        offset += 4
        if len(value) < offset + key_len + self.MAC_SIZE:
            return None
        stored_key = value[offset : offset + key_len]
        offset += key_len
        mac = value[offset : offset + self.MAC_SIZE]
        payload = value[offset + self.MAC_SIZE :]

        if key is None:
            if stored_key:
                return None
        elif not hmac.compare_digest(stored_key, self._key_bytes(key) or b""):
            return None

        prefix = value[:offset]
        expected_mac = hmac.new(self.secret_key, prefix + payload, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected_mac):
            return None

        return payload

    def dumps(self, value, /, key=None):
        """
        Serialize the received value using ``pickle.dumps``.

        :param value: obj
        :param key: str or bytes cache key the value will be stored under
        :returns: bytes
        """
        payload = pickle.dumps(value, protocol=self.protocol)
        if self.secret_key is None:
            return payload
        return self._pack_header(key, payload)

    def loads(self, value, /, key=None):
        """
        Deserialize value using ``pickle.loads``.

        :param value: bytes
        :param key: str or bytes cache key the value was stored under
        :returns: obj
        """
        if value is None:
            return None

        if self.secret_key is not None:
            payload = self._unpack_header(value, key)
            if payload is None:
                if not self.allow_legacy or (
                    isinstance(value, (bytes, bytearray, memoryview))
                    and bytes(value).startswith(self.MAGIC)
                ):
                    return None
                payload = value
        else:
            payload = value

        try:
            return pickle.loads(payload)  # noqa: S301
        except Exception:
            logger.warning("Could not deserialize cached pickle value")
            return None


class JsonSerializer(BaseSerializer):
    """
    Transform data to json string with json.dumps and json.loads to retrieve it back. Check
    https://docs.python.org/3/library/json.html#py-to-json-table for how types are converted.

    ujson will be used by default if available. Be careful with differences between built in
    json module and ujson:
        - ujson dumps supports bytes while json doesn't
        - ujson and json outputs may differ sometimes
    """

    def dumps(self, value, /, key=None):
        """
        Serialize the received value using ``json.dumps``.

        :param value: dict
        :returns: str
        """
        return json.dumps(value)

    def loads(self, value, /, key=None):
        """
        Deserialize value using ``json.loads``.

        :param value: str
        :returns: output of ``json.loads``.
        """
        if value is None:
            return None
        return json.loads(value)


class MsgPackSerializer(BaseSerializer):
    """
    Transform data to bytes using msgpack.dumps and msgpack.loads to retrieve it back. You need
    to have ``msgpack`` installed in order to be able to use this serializer.

    :param encoding: str. Can be used to change encoding param for ``msg.loads`` method.
        Default is None (backends pass raw bytes directly to loads without decoding).
    :param use_list: bool. Can be used to change use_list param for ``msgpack.loads`` method.
        Default is True.
    """

    DEFAULT_ENCODING = None

    def __init__(self, *args, use_list=True, **kwargs):
        if not msgpack:
            raise RuntimeError("msgpack not installed, MsgPackSerializer unavailable")
        self.use_list = use_list
        super().__init__(*args, **kwargs)

    def dumps(self, value, /, key=None):
        """
        Serialize the received value using ``msgpack.dumps``.

        :param value: obj
        :returns: bytes
        """
        return msgpack.dumps(value)

    def loads(self, value, /, key=None):
        """
        Deserialize value using ``msgpack.loads``.

        :param value: bytes
        :returns: obj
        """
        raw = self.encoding not in (None, "utf-8")
        if value is None:
            return None
        return msgpack.loads(value, raw=raw, use_list=self.use_list)
