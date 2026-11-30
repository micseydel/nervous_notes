import logging
import random
import typing
from collections import defaultdict
from dataclasses import dataclass

import pykka
import watchdog.events
import watchdog.observers
from paho.mqtt import client as paho_mqtt_client
from paho.mqtt.client import Client

from nervous_notes.wrappers.external_messages import MqttConfig


BROADCAST_INCOMING_MQTT_MSG = "BROADCAST_INCOMING_MQTT_MSG"
SUBSCRIBE_MQTT_TOPIC = "SUBSCRIBE_MQTT_TOPIC"
PUBLISH_OUTGOING_MQTT_MSG = "PUBLISH_OUTGOING_MQTT_MSG"


class Event:
    pass


@dataclass(frozen=True)
class Message(Event):
    message: typing.Any


@dataclass(frozen=True)
class MessageBatch(Event):
    messages: list[typing.Any]


@dataclass(frozen=True)
class TimerUp(Event):
    key: str
    payload: typing.Any


@dataclass(frozen=True)
class NoteEvent(Event):
    filesystem_event: watchdog.events.FileSystemEvent


@dataclass
class Hotreload(Event):
    stored_state: dict[str, typing.Any] | None = None


@dataclass(frozen=True)
class IncomingMqttMessage(Event):
    message: paho_mqtt_client.MQTTMessage


# classes wrapping external events


class WatchDogEventHandler(watchdog.events.FileSystemEventHandler):
    def __init__(self, actor_ref):
        super().__init__()
        self.actor_ref = actor_ref

    def on_any_event(self, event: watchdog.events.FileSystemEvent) -> None:
        self.actor_ref.tell(event)


class WatchDogActor(pykka.ThreadingActor):
    def __init__(self, watch_dir, watcher, recursive: bool = False, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.observer = None
        self.watch_dir = watch_dir
        self.watcher = watcher
        self.recursive = recursive

    def on_start(self):
        handler = WatchDogEventHandler(self.watcher)
        observer = watchdog.observers.Observer()
        observer.schedule(handler, self.watch_dir, recursive=self.recursive)
        observer.start()

        self.observer = observer

    def on_stop(self):
        if self.observer is not None:
            self.observer.stop()


class KnowlonMqttActor(pykka.ThreadingActor):
    def __init__(self, config: MqttConfig):
        super().__init__()

        self.mqtt_config = config
        self.subscribers: dict[str, set[pykka.ActorRef]] = defaultdict(set)
        # not None after on_start()
        # noinspection PyTypeChecker
        self.mqtt_client: Client = None

        self.mqtt_connected = False

    # actor stuff

    def on_start(self):
        logging.basicConfig(level=logging.INFO,
                            format='[%(asctime)s %(pathname)s:%(lineno)s] - %(message)s',
                            datefmt='%Y-%m-%d %H:%M:%S')
        if self.mqtt_config is not None:
            client_num = random.randint(0, 100)
            client_id = f'knowlon-mqtt-client-{client_num}'
            self.mqtt_client = paho_mqtt_client.Client(paho_mqtt_client.CallbackAPIVersion.VERSION2, client_id)
            self.mqtt_client.username_pw_set(self.mqtt_config.username, self.mqtt_config.password)

            self.mqtt_client.on_connect = self.on_mqtt_connect
            self.mqtt_client.connect(self.mqtt_config.broker, self.mqtt_config.port)

            # starts mqtt thread in the background (necessary for keep alive)
            self.mqtt_client.loop_start()

    def on_receive(self, msg):
        if msg and isinstance(msg, tuple):
            msg_type = msg[0]
            if msg_type == SUBSCRIBE_MQTT_TOPIC:
                _, topic, subscriber = msg
                if self.mqtt_client is not None:
                    logging.debug(f"Subscribing to {topic}: {subscriber}")
                    self.mqtt_client.subscribe(topic)
                    self.subscribers[topic].add(subscriber)
                else:
                    logging.warning(f"Ignoring subscription to {topic}, no mqtt config")
            elif msg_type == PUBLISH_OUTGOING_MQTT_MSG:
                _, topic, payload = msg
                if self.mqtt_client is not None:
                    try:
                        self.mqtt_client.publish(topic, payload)
                    except Exception as e:
                        logging.exception(f"Failed to publish {topic} ({type(topic)}): {e}")
                    else:
                        logging.debug(f"published {len(payload)} bytes to `{topic}`")
                else:
                    logging.warning(f"Ignoring publish to {topic}, no mqtt config")
            elif msg_type == BROADCAST_INCOMING_MQTT_MSG:
                mqtt_message: paho_mqtt_client.MQTTMessage
                _, mqtt_message = msg
                topic_subscribers = self.subscribers[mqtt_message.topic]
                if not topic_subscribers:
                    logging.warning(f"Received an mqtt message of size {len(mqtt_message.payload)} "
                                    f"for topic {mqtt_message.topic} but there are no subscribers ({self.subscribers})")

                for sub in topic_subscribers:
                    sub.tell(IncomingMqttMessage(mqtt_message))
            else:
                logging.warning(f"Unknown message type: {msg_type}")
        else:
            logging.warning(f"Ignoring message of type {type(msg)}")

    def on_stop(self):
        logging.info(f"[on_stop] calling loop_stop()")
        if self.mqtt_client is not None:
            self.mqtt_client.loop_stop()
        logging.info(f"[on_stop] stopped mqtt_client")

    # mqtt stuff

    def on_mqtt_message(self, client: paho_mqtt_client.Client, userdata: typing.Any, msg: paho_mqtt_client.MQTTMessage):
        self.actor_ref.tell((BROADCAST_INCOMING_MQTT_MSG, msg))

    def on_mqtt_connect(self, client, userdata, flags, reason_code, properties):
        logging.info(f"[on_connect] previously_connected={self.mqtt_connected} | "
                     f"various={client, userdata, flags, reason_code, properties}")
        self.mqtt_client.on_message = self.on_mqtt_message
        self.mqtt_connected = True
