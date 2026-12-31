from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from redis.client import PubSubWorkerThread

from howler.common.logging import get_logger
from howler.remote.datatypes import get_client, retry_call

if TYPE_CHECKING:
    pass


logger = get_logger(__name__)


MessageType = TypeVar("MessageType")


class EventSender(Generic[MessageType]):
    def __init__(
        self,
        prefix: str,
        host: str | None = None,
        port: int | None = None,
        private: bool | None = None,
        serializer: Callable[[MessageType], str] = json.dumps,
    ):
        self.client: Any = get_client(host, port, bool(private))
        self.prefix = prefix.lower()
        if not self.prefix.endswith("."):
            self.prefix += "."
        self.serializer = serializer

    def send(self, name: str, data: MessageType):
        path = self.prefix + name.lower().lstrip(".")
        retry_call(self.client.publish, path, self.serializer(data))


class EventWatcher(Generic[MessageType]):
    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        private: bool | None = None,
        deserializer: Callable[[str], MessageType] = json.loads,
    ):
        client: Any = get_client(host, port, bool(private))
        self.pubsub = retry_call(client.pubsub)
        self.worker: PubSubWorkerThread | None = None
        self.deserializer = deserializer

    def register(self, path: str, callback: Callable[[MessageType], None]):
        def _callback(message: dict[str, Any]):
            if message["type"] == "pmessage":
                data = self.deserializer(message.get("data", ""))
                callback(data)

        self.pubsub.psubscribe(**{path.lower(): _callback})

    def start(self):
        self.worker = self.pubsub.run_in_thread(0.01, daemon=True)

    def stop(self):
        if self.worker is not None:
            self.worker.stop()
