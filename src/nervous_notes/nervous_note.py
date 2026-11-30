import os
import logging
import threading
from typing import TypeVar, Any, ClassVar

import pykka
from pykka import Actor, ActorRef
from watchdog.events import FileModifiedEvent, FileCreatedEvent

from .nervous_note_router import NervousNoteRouter, MessageBatch, NervousNoteSubscription
from .wrappers.note_api import NoteAPI, PrimitiveNoteAPI
from .wrappers.external_messages import MqttPublish, MqttSubscription, MqttConfig, ExternalMessages
from .wrappers.file_watcher import VaultWatcher, VaultNoteSubscription


class MqttNoteWrapper:
    def __init__(self, mqtt_actor: pykka.ActorRef, note_actor: pykka.ActorRef):
        self.mqtt_actor = mqtt_actor
        self.note_actor = note_actor

    def publish(self, topic, msg):
        self.mqtt_actor.tell(MqttPublish(topic, msg))

    def subscribe(self, topic):
        self.mqtt_actor.tell(MqttSubscription(topic, self.note_actor))


# FIXME "WN" -> "NN"?
WN = TypeVar("WN", bound="NervousNote")


class NervousNoteSupport:
    vault_path: str = None
    vault_name: str = None
    file_path = None
    external_messages_actor_ref = None
    nervous_note_router = None

    actor_cache: dict[str, ActorRef] = {}
    lock = threading.Lock()

    def __init__(self, vault_path: str, mqtt_config: MqttConfig):
        self.vault_path = vault_path
        # rstrip() here is a hacky way to get os.path.split to treat the directory like a file
        self.vault_name = os.path.split(vault_path.rstrip("/"))[1]
        self.vault_watcher = VaultWatcher.start(self.vault_path)
        self.file_path = os.path.join(self.vault_path, "Nervous Notes Mqtt Orchestrator.md")
        self.external_messages_actor_ref = ExternalMessages.start(mqtt_config, self.file_path)
        self.nervous_note_router = NervousNoteRouter.start()

    def wake(self, cls, note_name: str, *args: Any, **kwargs: Any):
        with self.lock:
            if note_name in self.actor_cache:
                logging.warning(f"[nervous_note.wake] Fetching {note_name} from cache, ignoring *args and **kwargs: {args} {kwargs}")
                # FIXME: send *args and **kwargs to the actor to let it know about the double-wake?
                #  should also document/rename wake being different from start() (which also answers the uniform interface question)
                return self.actor_cache[note_name]
            else:
                actor_ref = cls.start(note_name, *args, **kwargs)
                self.actor_cache[note_name] = actor_ref
                return actor_ref

    def stop(self):
        self.vault_watcher.stop()
        self.external_messages_actor_ref.stop()
        self.nervous_note_router.stop()


class NervousNote(pykka.ThreadingActor):
    support: ClassVar[NervousNoteSupport] = None

    @classmethod
    def start_background_actors(
            cls: type[WN],
            vault_path: str,
            mqtt_config: MqttConfig,
    ):
        # FIXME: make this idempotent? probably not, but document in a [[Design Decisions]] note
        assert cls.support is None, "Background actors already started"
        cls.support = NervousNoteSupport(vault_path, mqtt_config)

    @classmethod
    def stop_background_actors(cls):
        cls.support.stop()
        cls.support = None

    # FIXME: because a user might accidentally call start(), I should consider NOT subclassing ThreadingActor here
    #   ...that might fit the multiprocessing model better anyway
    @classmethod
    def wake(
            cls: type[WN],
            note_name: str,
            *args: Any,
            **kwargs: Any,
    ) -> ActorRef[Actor]:
        assert cls.support is not None, "Did you run NervousNote.start_background_actors(vault_path, mqtt_config)?"

        # idempotency - grab from cache if existing
        actor_ref = cls.support.wake(cls, note_name,
                                     # e.g. this is where e.g. ScriptedNote.scripts_dir gets passed through
                                     *args, **kwargs)

        # a NervousNote adds events from mqtt and note updates
        # FIXME: ...and timers??!
        # FIXME: this is more convenient for a batch publisher anyway since the default_topic is more complicated than the note name
        cls.support.vault_watcher.tell(VaultNoteSubscription(note_name, actor_ref))

        cls.support.nervous_note_router.tell(NervousNoteSubscription(note_name, actor_ref))

        default_topic = _default_topic(cls.support.vault_name, note_name)
        cls.support.external_messages_actor_ref.tell(MqttSubscription(default_topic, actor_ref))

        return actor_ref

    def __init__(self, note_name: str, default_topic=None, *args, **kwargs):
        assert self.support is not None, "Did you forget to run NervousNote.configure(vault_path, mqtt_config)?"
        # runs in the spawner's context, whereas on_start runs in the actor thread
        super().__init__(*args, **kwargs)
        self.note_name = note_name

        # FIXME: sus out "topic" vs "default*"
        self.default_topic = self.topic = default_topic or _default_topic(self.support.vault_name, note_name)
        self.mqtt = MqttNoteWrapper(self.support.external_messages_actor_ref, self.actor_ref)

        self.note_path = os.path.join(self.support.vault_path, f"{note_name}.md")

        # defined in on_start - consider wrapping in a getter so that an assert of on_start can happen
        self.my_note: NoteAPI = None

    def on_start(self):
        """Initializes logging for the thread and creates my_note"""
        logging.basicConfig(level=logging.INFO,
                            format='[%(asctime)s %(pathname)s:%(lineno)s] - %(message)s',
                            datefmt='%Y-%m-%d %H:%M:%S')
        self.my_note = NoteAPI(PrimitiveNoteAPI(self.note_path))

    def on_receive(self, message):
        # logging.debug(f"[[{self.note_name}]] Receive {message}")
        if isinstance(message, (FileModifiedEvent, FileCreatedEvent)):
            self.on_note_modified()
        elif isinstance(message, MqttPublish):
            self.on_mqtt_message(message.topic, message.payload)
        else:
            # FIXME: pull on_timer up to here? the most basic messages:
            #  note modified (stateless message), timer up (Python), mqtt (bytes), pykka (other/Python)
            self.on_other_message(message)

    # Nervous Note default on_receive API

    def on_note_modified(self):
        logging.info(f"[nervous_note.on_note_modified] override this {self}")

    def on_mqtt_message(self, topic: str, payload: bytes):
        logging.info(f"[nervous_note.on_mqtt_message] override this {self} (ignoring ({len(payload)} on {topic})")

    def on_other_message(self, message):
        logging.warning(f"Unexpected type {type(message)} {message} (self={type(self)}/{self})")

    # actor

    def on_stop(self):
        pass  # FIXME close note? (after updating the note API/wrapper)


def _default_topic(vault_name, note_name):
    return f"{vault_name}/[[{note_name}]]"
