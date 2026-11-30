import logging
import os
from typing import Any

import pykka
import watchdog.events
from pykka import ActorRef

from nervous_notes.knowlons import events
from nervous_notes.knowlons.events import WatchDogActor, Hotreload
from nervous_notes.knowlons.knowlons import KnowlonSystem, Initializer, KnowlonActor, Knowlon, KnowlonContext
from nervous_notes.wrappers.external_messages import get_config_from_env


def compile_from_disk(script_path) -> dict:
    with open(script_path) as f:
        script = f.read()
    compiled_script = compile(script, script_path, "exec")

    script_scope = {"TYPE_CHECKING": True}  # FIXME: better way to do this? is it even needed?
    exec(compiled_script, script_scope)

    return script_scope


def hot_reloading_initializer(script_path) -> Initializer:
    def initializer_from_script_path(context: KnowlonContext, **kwargs) -> Knowlon:
        script_scope = compile_from_disk(script_path)

        behavior_from_disk: Knowlon
        if (initializer := script_scope.get("initializer")) is not None:
            if callable(initializer):
                try:
                    if kwargs:
                        # noinspection PyTypeChecker
                        behavior_from_disk = initializer(context, **kwargs)
                    else:
                        # noinspection PyTypeChecker
                        behavior_from_disk = initializer(context)
                except TypeError as e:
                    err_msg = f"Initializer for {script_path} did not have expected arguments (context, **kwargs)"
                    raise RuntimeError(err_msg) from e
            else:
                raise RuntimeError(f"initializer in {script_path} is not callable")
        else:
            # noinspection PyTypeChecker
            behavior_from_disk = script_scope.get("behavior")
            if behavior_from_disk is None or not callable(initializer):
                raise RuntimeError(f"no callable behavior(...) in {script_path} (and no initializer)")

        return behavior_from_disk

    def wrap_behavior_from_disk(behavior_from_disk: Knowlon) -> Knowlon:
        def hot_reloading_behavior(context, event: events.Event) -> Knowlon:
            # pass through any messages that are not hot reloads
            new_behavior: Knowlon
            if isinstance(event, Hotreload):
                should_be_none = behavior_from_disk(context, event)
                if should_be_none is not None:
                    logging.warning(f"Hot reload event for {script_path} should return None")
                if event.stored_state:
                    new_behavior = initializer_from_script_path(context, **event.stored_state)
                else:
                    new_behavior = initializer_from_script_path(context)
            else:
                new_behavior = behavior_from_disk(context, event)

            if new_behavior is not None:
                return wrap_behavior_from_disk(new_behavior)
            else:
                return wrap_behavior_from_disk(behavior_from_disk)  # FIXME update signature? I think I like this pattern - cleaner scripts

        return hot_reloading_behavior

    def wrapped(context: KnowlonContext, **kwargs) -> Knowlon:
        behavior_from_disk = initializer_from_script_path(context, **kwargs)
        # FIXME a behavior that waits for an initializer
        return wrap_behavior_from_disk(behavior_from_disk)

    return wrapped


class Orchestrator(pykka.ThreadingActor):
    def __init__(self, scripts_dir, system: KnowlonSystem, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scripts_dir = scripts_dir
        self.system = system

        self.watchdog: ActorRef[WatchDogActor] | None = None
        self.knowlons: dict[str, ActorRef[KnowlonActor]] = {}

    def on_start(self):
        to_spawn = os.listdir(self.scripts_dir)
        logging.debug(f"Starting, planning to spawn {to_spawn}")
        for script in to_spawn:
            filepath, filename = os.path.split(script)
            if filename.lower().endswith(".py"):
                script_name = filename[:-3]
                script_path = os.path.join(self.scripts_dir, script)
                if os.path.isfile(script_path):
                    try:
                        initializer = hot_reloading_initializer(script_path)
                    except RuntimeError:
                        logging.exception(f"Loading behavior from {script_path} failed, none loaded")
                    else:
                        logging.debug(f"Spawning Knowlon for {script_path}")
                        knowlon = self.system.spawn(script_name, initializer)
                        self.knowlons[script_name] = knowlon
                else:
                    raise RuntimeError(f"Path {script_path} is not a .py file, but is a directory")
            else:
                logging.warning(f"Ignoring non-.py {script}")

        self.watchdog = WatchDogActor.start(self.scripts_dir, self.actor_ref)

    def on_receive(self, message: Any) -> None:
        if isinstance(message, watchdog.events.FileSystemEvent):
            if isinstance(message, watchdog.events.FileModifiedEvent):
                if message.src_path.lower().endswith(".py"):
                    # noinspection PyTypeChecker
                    script_name = os.path.split(message.src_path)[1][:-3]
                    knowlon = self.knowlons.get(script_name)
                    if knowlon is not None:
                        knowlon.tell(Hotreload())
                    else:
                        logging.warning(f"{script_name} had a modified event, but wasn't in knowlon cache!")
                else:
                    # noinspection PyStringConversionWithoutDunderMethod
                    logging.debug(f"Ignoring {type(message)} for {message.src_path}, did not end with .py")
            elif isinstance(message, watchdog.events.FileCreatedEvent):
                if message.src_path.lower().endswith(".py"):
                    # noinspection PyTypeChecker
                    script_name = os.path.split(message.src_path)[1][:-3]
                    try:
                        initializer = hot_reloading_initializer(message.src_path)
                    except RuntimeError:
                        logging.exception(f"Loading behavior from {message.src_path} failed, retaining existing")
                    else:
                        knowlon = self.system.spawn(script_name, initializer)
                        self.knowlons[script_name] = knowlon
                else:
                    logging.debug(f"Ignoring {type(message)} for {message.src_path}, did not end with .py")
            elif isinstance(message, (watchdog.events.FileDeletedEvent, watchdog.events.FileMovedEvent)):
                logging.warning(f"Unexpected script event {message} for {message.src_path}")
            else:
                logging.debug(f"Ignoring message of type {type(message)}")
        else:
            logging.warning(f"Unexpected message of type {type(message)} - only expected watchdog.events.FileSystemEvent subtypes")

    def on_stop(self) -> None:
        if self.watchdog is not None:
            self.watchdog.stop()


def orchestrate(vault_dir: str, scripts_dir: str) -> None:
    logging.debug(f"starting orchestration with vault_dir={vault_dir}, scripts_dir={scripts_dir}")
    system = KnowlonSystem(os.path.abspath(vault_dir), get_config_from_env())
    orchestrator = Orchestrator.start(os.path.abspath(scripts_dir), system)

    try:
        while True:
            input()
    except KeyboardInterrupt:
        logging.info("KeyboardInterrupt detected, stopping...")
    finally:
        system.stop()
        orchestrator.stop()
