import logging
import os
import threading
import types
import typing

import pykka
import watchdog.events

from nervous_notes.knowlons import events
from nervous_notes.util import Clock, TimeUtil
from nervous_notes.wrappers.external_messages import MqttConfig
from nervous_notes.wrappers import note_api
from nervous_notes.wrappers.scripting import publish_to_ntfy

# it takes a context and event, and produces a newly updated Knowlon
# the context contains access to its note, and the larger system
Knowlon = typing.Callable[["KnowlonContext", events.Event], "Knowlon"]

SPAWN = "SPAWN"
SEND_MESSAGE = "SEND_MESSAGE"
SEND_MESSAGE_BATCH = "SEND_MESSAGE_BATCH"


class Initializer(typing.Protocol):
    def __call__(self, context: "KnowlonContext", **kwargs) -> Knowlon:
        # is there a simpler way? ref: https://stackoverflow.com/a/61583234/1157440
        pass


class KnowlonSystemActor(pykka.ThreadingActor):
    def __init__(self, vault_path, system_wrapper, mqtt_config: MqttConfig | None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.vault_path = vault_path
        self.vault_name = os.path.split(vault_path.rstrip("/"))[1]
        self.mqtt_config = mqtt_config
        self.system_wrapper = system_wrapper

        self.actor_cache: dict[str, pykka.ActorRef[KnowlonActor]] = {}

        self.watchdog = None
        self.mqtt_actor_ref = None

        # self.mqtt: MqttWrapper | None = None

    def on_start(self):
        logging.basicConfig(level=logging.INFO,
                            format='[%(asctime)s %(pathname)s:%(lineno)s] - %(message)s',
                            datefmt='%Y-%m-%d %H:%M:%S')

        logging.debug("Starting KnowlSystemActor, spawning watchdog...")

        self.watchdog = events.WatchDogActor.start(self.vault_path, self.actor_ref, recursive=True)

        if self.mqtt_config is not None:
            logging.debug(f"Spawning mqtt for system...")
            self.mqtt_actor_ref = events.KnowlonMqttActor.start(self.mqtt_config)

            # just to make garbage collection of creds more possible
            self.mqtt_config = None

    def on_stop(self):
        #  pykka.ActorRegistry.stop_all() is intentionally NOT used, to support multiple non-overlapping systems
        for knowlon in self.actor_cache.values():
            # recursively stops timers, closes notes
            knowlon.stop()

        if self.watchdog is not None:
            self.watchdog.stop()

        if self.mqtt_actor_ref is not None:
            self.mqtt_actor_ref.stop()

    def on_receive(self, message):
        if isinstance(message, watchdog.events.FileSystemEvent):
            if message.src_path is not None:
                # noinspection PyTypeChecker
                filepath, filename = os.path.split(message.src_path)
                if filename:
                    filename_without_ext, ext = os.path.splitext(filename)
                    if ext.lower() == ".md":
                        cached_actor = self.actor_cache.get(filename_without_ext)
                        if cached_actor is not None:
                            cached_actor.tell(events.NoteEvent(message))
                        else:
                            msg = f"Ignoring {type(message)} because there's no [[{filename_without_ext}]] in the cache"
                            logging.debug(msg)
                    else:
                        logging.debug(f"Ignoring extension {ext} for {message.src_path}")
                else:
                    logging.debug(f"Ignoring path update for {message.src_path}")
        elif isinstance(message, tuple):
            if message[0] == SPAWN:
                _, name, initializer, knowlon_kwargs = message

                if name in self.actor_cache:
                    return None

                logging.info(f"Spawning Knowlon for {name}")
                actor_ref = KnowlonActor.start(name, self.system_wrapper, initializer, knowlon_kwargs)
                self.actor_cache[name] = actor_ref

                if self.mqtt_actor_ref is not None:
                    topic = f"{self.vault_name}/[[{name}]]"
                    logging.info(f"Subscribing {name} to mqtt topic {topic}")
                    topic_to_subscribe_to = topic
                    self.mqtt_actor_ref.tell((events.SUBSCRIBE_MQTT_TOPIC, topic_to_subscribe_to, actor_ref))

                return actor_ref
            elif message[0] == SEND_MESSAGE:
                _, target_name, payload = message
                target = self.actor_cache.get(target_name)
                if target is None:
                    return False
                else:
                    target.tell(events.Message(payload))
                    return True
            elif message[0] == SEND_MESSAGE_BATCH:
                _, target_name, messages = message
                target = self.actor_cache.get(target_name)
                if target is None:
                    return False
                else:
                    target.tell(events.MessageBatch(messages))
                    return True
            elif message[0] == events.SUBSCRIBE_MQTT_TOPIC:
                _, topic, subscriber = message
                self.mqtt_actor_ref.tell((events.SUBSCRIBE_MQTT_TOPIC, topic, subscriber))
            elif message[0] == events.PUBLISH_OUTGOING_MQTT_MSG:
                _, topic, payload = message
                self.mqtt_actor_ref.tell((events.PUBLISH_OUTGOING_MQTT_MSG, topic, payload))
            else:
                logging.warning(f"Expected a tuple to start with one of"
                                f" {{SPAWN, SEND_MESSAGE, SEND_MESSAGE_BATCH, SUBSCRIBE_MQTT_TOPIC, PUBLISH_OUTGOING_MQTT_MSG}} "
                                f"but got {message[0]}")
        else:
            logging.warning(f"Unknown message type {type(message)}")

        return None


class KnowlonSystem:
    def __init__(self, vault_path, mqtt_config: MqttConfig | None = None):
        self.vault_path = vault_path
        logging.debug(f"Spawning Knowlon system with vault_path {self.vault_path}")
        self.system_actor = KnowlonSystemActor.start(vault_path, self, mqtt_config)

    def spawn(
            self,
            name: str,
            initializer: Initializer,
            **knowlon_kwargs
    ) -> pykka.ActorRef["KnowlonActor"]:
        # noinspection PyTypeChecker
        result: pykka.ActorRef["KnowlonActor"] | None = \
            self.system_actor.ask((SPAWN, name, initializer, knowlon_kwargs))

        if result is None:
            raise RuntimeError(f"Knowlon with name {name} already spawned")
        return result

    def send_message(self, target_name: str, message: typing.Any) -> bool:
        """
        returns True if the target existed, else False
        """
        result = self.system_actor.ask((SEND_MESSAGE, target_name, message))
        if not isinstance(result, bool):
            raise RuntimeError(f"System actor should have return a bool but returned {type(result)}")
        return result

    def send_message_batch(self, target_name: str, messages: typing.List[typing.Any]) -> bool:
        """
        returns True if the target existed, else False
        """
        result = self.system_actor.ask((SEND_MESSAGE_BATCH, target_name, messages))
        if not isinstance(result, bool):
            raise RuntimeError(f"System actor should have return a bool but returned {type(result)}")
        return result

    def publish_mqtt_message(self, topic: str, payload: bytes) -> None:
        self.system_actor.tell((events.PUBLISH_OUTGOING_MQTT_MSG, topic, payload))

    def subscribe_mqtt_topic(self, topic: str, subscriber) -> None:
        self.system_actor.tell((events.SUBSCRIBE_MQTT_TOPIC, topic, subscriber))

    def stop(self) -> None:
        self.system_actor.stop()


class KnowlonContext:
    system: "KnowlonSystem"
    my_note: note_api.NoteAPI
    # FIXME: consider adding json as well as note? using vault_path/json/note_name(without.md).json (or maybe WITH .md? whynot)

    clock: Clock
    timeutil: TimeUtil

    def __init__(
            self,
            system: "KnowlonSystem",
            my_note: note_api.NoteAPI,
            knowlon: pykka.ActorRef["KnowlonActor"]
    ) -> None:
        self.system = system
        self.my_note = my_note
        self.knowlon = knowlon
        self.timers: dict[str, threading.Timer] = {}

        self.clock = Clock()
        self.timeutil = TimeUtil(self.clock)

    def send_message(self, target_name: str, message: typing.Any) -> bool:
        return self.system.send_message(target_name, message)

    def send_message_batch(self, target_name: str, messages: typing.List[typing.Any]) -> bool:
        return self.system.send_message_batch(target_name, messages)

    def set_timer(self, delay: float | int, key: str, payload: typing.Any) -> None:
        logging.debug(f"[[{self.my_note.note_name}]] setting a timer for {key} with delay {delay}s")
        if (existing_timer := self.timers.get(key)):
            existing_timer.cancel()

        timer_up = events.TimerUp(key, payload)
        timer = threading.Timer(delay, lambda: self.knowlon.tell(timer_up))
        timer.start()
        self.timers[key] = timer

    def cancel_timer(self, key: str) -> None:
        """idempotent timer cancellation"""
        if key in self.timers:
            self.timers[key].cancel()
            del self.timers[key]

    def close(self) -> None:
        """
        cancel all timers
        """
        logging.debug(f"[[{self.my_note.note_name}]] closing context")
        for timer in self.timers.values():
            timer.cancel()

    def publish_to_ntfy(self, channel: str, message: str) -> None:
        publish_to_ntfy(channel, message)

    def publish_mqtt_message(self, topic: str, payload: bytes) -> None:
        self.system.publish_mqtt_message(topic, payload)

    def subscribe_to_mqtt_topic(self, topic: str) -> None:
        self.system.subscribe_mqtt_topic(topic, self.knowlon)


class KnowlonActor(pykka.ThreadingActor):
    context: KnowlonContext
    behavior: Knowlon

    def __init__(
            self,
            name: str,
            system: KnowlonSystem,
            initializer: Initializer,
            knowlon_kwargs: dict[str, typing.Any],
            # these are for threads, not the Knowlon behavior
            *args, **kwargs
    ):
        super().__init__(*args, **kwargs)

        logging.debug(f"[[{name}]] initializing")

        self.system = system
        self.initializer = lambda ctx: initializer(ctx, **knowlon_kwargs)

        note_path = os.path.join(system.vault_path, f"{name}.md")
        self.my_note = note_api.PrimitiveNoteAPI(note_path)

    def on_start(self):
        logging.basicConfig(level=logging.INFO,
                            format='[%(asctime)s %(pathname)s:%(lineno)s] - %(message)s',
                            datefmt='%Y-%m-%d %H:%M:%S')
        logging.debug(f"[[{self.my_note.note_name}]] starting")

        self.context = KnowlonContext(
            self.system,
            note_api.NoteAPI(self.my_note),
            self.actor_ref
        )

        self.behavior: Knowlon = self.initializer(self.context)

    def on_receive(self, message: typing.Any):
        logging.debug(f"[[{self.my_note.note_name}]] received a message of type {type(message)}")
        try:
            new_behavior = self.behavior(self.context, message)
        except Exception as e:
            logging.exception(f"[[{self.my_note.note_name}]] Something unexpected ({e}) went wrong when running the behavior")
        else:
            self.behavior = new_behavior

    def on_stop(self):
        logging.debug(f"[[{self.my_note.note_name}]] stopping")
        try:
            self.my_note.close()
        finally:
            self.context.close()

    def on_failure(
            self,
            exception_type: type[BaseException] | None,
            exception_value: BaseException | None,
            traceback: types.TracebackType | None
    ) -> None:
        logging.error(f"[[{self.my_note.note_name}]] An unexpected error (exception_type) occurred",
                      exc_info=exception_value)
        try:
            self.my_note.close()
        finally:
            self.context.close()
