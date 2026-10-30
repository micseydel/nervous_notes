"""
used for typing, not at runtime

runtime comes from scriping.ScriptHarness.script_scope
"""

import logging
import json
import datetime
import re
from time import ctime, sleep
from typing import Any

import requests
from pykka import ActorRef

from .note_companion_script import TemplateScript
from .util import TimeUtil, Clock

from .nervous_note import MqttWrapper
from .wrappers.note_api import datetimestamped_markdown_list_line, timestamped_markdown_list_line, NoteAPI


my_note: NoteAPI
note_name: str
topic: str
default_topic: str
mqtt: MqttWrapper

_clock = Clock()
_timeutils = TimeUtil(_clock)
next_occurrence = _timeutils.next_occurrence
seconds_until = _timeutils.seconds_until
today = _clock.today


# may be expanded beyond template scripts
def wake(notename: str, template_script_name: TemplateScript) -> ActorRef: pass


def set_timer(delay_seconds: float | int, payload: bytes | None = None, key: str | None = None) -> None: pass


def cancel_timer(key: str) -> None: pass


def subscribe_internal(topic: str, subscriber) -> None: pass


def publish_internal(topic: str, payload: bytes) -> None: pass


def on_mqtt_message(topic: str, payload: bytes) -> None: pass


def on_note_modified() -> None: pass


def on_start() -> None: pass


def on_timer(key: str, payload: object) -> None: pass


def publish_to_ntfy(channel: str, message: str) -> None: pass


def batch_publish_to_nervous_note(note_id: str, messages: list[Any]) -> None:
    pass
