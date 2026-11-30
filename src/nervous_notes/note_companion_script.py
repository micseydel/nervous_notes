import os
import sys
import logging
from time import ctime
from typing import TypeVar

from pykka import ActorRef, ActorDeadError
from watchdog.events import FileModifiedEvent, FileCreatedEvent

from .nervous_note import NervousNote, MqttNoteWrapper
from .nervous_note_router import BatchPublishToNervousNote, PublishToNervousNote
from .wrappers.note_api import NoteAPI
from .wrappers.scripting import ScriptHarness, ScriptPath
from .wrappers.external_messages import MqttPublish
from .wrappers.file_watcher import FolderWatcher

NCS = TypeVar("NCS", bound="NoteCompanionScript")


class NoteCompanionScript(NervousNote):
    def __init__(self, note_name, script_path: ScriptPath):
        super().__init__(note_name)

        self.script_path = script_path

        # this is defined in on_start
        self.script_wrapper: ScriptedNoteHarness = None

    def on_start(self):
        # defines note_api
        super().on_start()

        try:
            self.script_wrapper = ScriptedNoteHarness(
                self.actor_ref, self.my_note,
                self.topic, self.mqtt,
                self.support.nervous_note_router,
                self.script_path,
            )
            self.script_wrapper.on_start()
        except Exception as e:
            logging.exception(f"Could not start script {self.script_path} ({e}), stopping this actor...")
            self.stop()

    def on_receive(self, message: object):
        # super on_receive ignored intentionally, those things are managed explicitly here

        if (isinstance(message, FileModifiedEvent)
                # FIXME: on_note_created ?
                or isinstance(message, FileCreatedEvent)):
            self.script_wrapper.on_note_modified()
        elif isinstance(message, MqttPublish):
            self.script_wrapper.on_mqtt_message(message.topic, message.payload)
        elif message == "SCRIPT_MODIFIED":
            logging.info(f"Hot reloading [[{self.note_name}]]")
            self.script_wrapper.compile_script(this_is_a_recompile=True)
        elif isinstance(message, (PublishToNervousNote, BatchPublishToNervousNote)):
            # FIXME: worth renaming script_wrapper.on_other_message if it's really this specific?
            self.script_wrapper.on_other_message(message)
        else:
            try:
                message_type, key, payload = message
                if message_type == "TIMER":
                    self.script_wrapper.on_timer(key, payload)
                else:
                    logging.warning(f"Unexpected type {message_type}:- {message}")
            except ValueError:
                logging.warning(f"Unexpected type {type(message)} {message}")

    def on_stop(self):
        if self.script_wrapper is not None:
            self.script_wrapper.on_stop()


class TemplateScript:
    def __init__(self, script_name: str) -> None:
        """script name is WITHOUT extension (since they're all py right now anyway), located in SCRIPTS/templates"""
        self.script_name = script_name


class NoteCompanionScriptsManager(NervousNote):
    def __init__(self, note_name: str, scripts_dir: str, libraries_dir: str, deploy_debug_notes: bool, *args, **kwargs):
        super().__init__(note_name, *args, **kwargs)
        self.scripts_dir = scripts_dir
        self.libraries_dir = libraries_dir
        self.scripts_watcher = None
        self.nervous_notes = {}  # from note name to ActorRef
        self.deploy_debug_notes = deploy_debug_notes

    def on_start(self):
        super().on_start()

        # FIXME: need to receive NEW file creations too! not just modified!
        self.scripts_watcher = FolderWatcher.start(self.scripts_dir, ".py", self.actor_ref)

        # FIXME: this was intended to be libraries_dir, which is currently unused, but in retrospect this may fit IDE
        #   imports better, or require less config, so need to revisit carefully
        sys.path.append(os.path.abspath(self.scripts_dir))

        python_scripts = [script for script in os.listdir(self.scripts_dir) if script.lower().endswith(".py")]
        note_names_for_scripts = [os.path.splitext(script)[0] for script in python_scripts]

        logging.info(f"Starting with scripts {python_scripts}; spawning NervousNotes now")

        for note_name in note_names_for_scripts:
            actor_ref = NoteCompanionScript.wake(note_name, ScriptPath(self.scripts_dir, note_name))
            self.nervous_notes[note_name] = actor_ref

        self.__update_note()

    def on_receive(self, message: object):
        if isinstance(message, FileModifiedEvent):
            if message.src_path.startswith(self.support.vault_path):
                self.on_note_modified()
            elif message.src_path.startswith(self.scripts_dir):
                file_dir, filename = os.path.split(message.src_path)
                maybe_note_name, maybe_md = os.path.splitext(filename)
                if maybe_md.lower() == ".py":
                    if file_dir == self.scripts_dir:
                        try:
                            self.nervous_notes[maybe_note_name].tell("SCRIPT_MODIFIED")
                        except KeyError:
                            logging.warning(f"{maybe_note_name} was not in {list(self.nervous_notes.keys())}")
                        except ActorDeadError:
                            logging.exception(f"{maybe_note_name} is dead, could not send a FileModifiedEvent to it - look for a recent traceback")
                        except Exception as e:
                            logging.error(f"NOT HOT RELOADING {message.src_path}, SOMETHING HAS GONE TERRIBLY WRONG", e)
                    else:
                        logging.warning(f"Path {message.src_path} not eligible for hot reloading, restart the app to reload")
                else:
                    logging.info(f"Did not recognize file ext {maybe_md}, ignoring {message.src_path}")
            else:
                logging.warning(
                    f"unexpected modified path `{message.src_path}` (did not start with scripts dir `{self.scripts_dir}` or vault dir `{self.support.vault_path}`)")
        elif isinstance(message, FileCreatedEvent):
            if message.src_path.startswith(self.support.vault_path):
                pass  # FIXME - on_note_created event?
            elif message.src_path.startswith(self.scripts_dir):
                # FIXME: gate starting new .py scripts behind [[Note Companion Scripts Manager]]
                logging.warning(f"Ignoring {message.src_path}, restart the app to load the new script")
                # script_path_to_wake = message.src_path
                # note_name: str = os.path.splitext(os.path.split(script_path_to_wake)[1])[0]
                # if note_name in self.nervous_notes:
                #     logging.warning(f"Got a file created event for script {script_path_to_wake} but it was already created (ignoring)")
                # else:
                #     logging.info(f"Detected new script {script_path_to_wake}, loading it and adding it for hotreloading...")
                #     actor_ref = NoteCompanionScript.wake(
                #         note_name,
                #         ScriptPath(self.scripts_dir, note_name)
                #     )
                #     self.nervous_notes[note_name] = actor_ref
                #     self.__update_note()
            else:
                logging.warning(f"unexpected new path `{message.src_path}` (did not start with scripts dir `{self.scripts_dir}` or "
                                f"vault dir `{self.support.vault_path}`)")
        elif isinstance(message, MqttPublish):
            self.on_mqtt_message(message.topic, message.payload)
        else:
            logging.warning(f"Unexpected message, type {type(message)}: {message}")

    def on_note_modified(self) -> None:
        pass  # does not matter to this orchestrator right now

    def __update_note(self) -> None:
        if not self.deploy_debug_notes:
            return

        scripted_notes_list = "\n".join(f"    - [[{nn}]]" for nn in self.nervous_notes.keys())
        self.my_note.set_file_contents(f"""- generated {ctime()}
- scripted notes:
{scripted_notes_list}
""")

    def on_stop(self):
        self.scripts_watcher.stop()
        logging.info(f"Stopped scripts watcher, stopping {len(self.nervous_notes)} notes...")
        for actor in self.nervous_notes.values():
            actor.stop()
        logging.info("Successfully stopped!")


class ScriptedNoteHarness(ScriptHarness):
    def __init__(self, actor_ref: ActorRef, my_note: NoteAPI, topic: str, mqtt: MqttNoteWrapper, nervous_note_router: ActorRef, script_path: ScriptPath):
        super().__init__(actor_ref, my_note, topic, mqtt, nervous_note_router, script_path)
        self._scripts = []
        self.script_scope["wake"] = self.__wake
        self.script_scope["TemplateScript"] = TemplateScript

    def __wake(self, filename: str, template_script: TemplateScript) -> ActorRef:
        if isinstance(template_script, TemplateScript):
            script = NoteCompanionScript.wake(
                filename,
                ScriptPath(os.path.join(self.script_path.scripts_dir, "templates"), template_script.script_name)
            )
            self._scripts.append(script)
            return script
        else:
            raise NotImplementedError(f"Only TemplateScript templates are supported currently")

    def get_script(self) -> str:
        with open(self.script_path.script_path) as f:
            script = f.read()

        return script

    def on_stop(self) -> None:
        super().on_stop()
        logging.info(f"stopping ScriptedNoteHarness for [[{self.my_note.note_name}]]")
        try:
            for subordinate in self._scripts:
                subordinate.stop()
            self.script_scope["on_stop"]()
        except Exception as e:
            logging.exception(f"on_stop call failed {e}")
        logging.info(f"stopped ScriptedNoteHarness for [[{self.my_note.note_name}]]")
