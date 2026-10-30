import logging
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from pykka import ActorRef, ThreadingActor


@dataclass
class NervousNoteSubscription:
    note_id: str
    subscriber: ActorRef


@dataclass
class PublishToNervousNote:
    note_id: str  # important for snoopers
    payload: Any


@dataclass
class MessageBatch:
    messages: list[Any]


@dataclass
class BatchPublishToNervousNote:
    note_id: str  # important for snoopers
    messages: MessageBatch

    @staticmethod
    def of(note_id: str, messages: list[Any]):
        return BatchPublishToNervousNote(note_id, MessageBatch(messages))


class NervousNoteRouter(ThreadingActor):
    def __init__(self):
        super().__init__()
        # FIXME since I'm changing things up anyway, a NervousNoteRef (or whatever) should probably include note_id
        self.subscribers: dict[str, set[ActorRef]] = defaultdict(set)

    def on_receive(self, message):
        if isinstance(message, NervousNoteSubscription):
            # a NervousNote subscribes to its own [[Note Name]] by default, but we allow for snoopers (for now)
            self.subscribers[message.note_id].add(message.subscriber)
        elif isinstance(message, (PublishToNervousNote, BatchPublishToNervousNote)):
            for subscriber in self.subscribers[message.note_id]:
                subscriber.tell(message)
        else:
            logging.warning(f"Unknown message type: {type(message)}")
