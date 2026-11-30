import logging
import argparse

from .knowlons.orchestration import orchestrate
from .orchestration import Orchestrator
from .nervous_note import NervousNote
from .wrappers.external_messages import get_config_from_env


logging.basicConfig(level=logging.INFO,
                    format='[%(asctime)s %(pathname)s:%(lineno)s] - %(message)s',
                    datefmt='%Y-%m-%d %H:%M:%S')

parser = argparse.ArgumentParser()
parser.add_argument("vault_path", help="Path to the vault directory", type=str)

# FIXME: need to make sure this is properly optional, in the Orchestrator
parser.add_argument("--scripts", help="The directory for scripts")

parser.add_argument("--knowlon-scripts", help="The directory for EXPERIMENTAL FUNCTIONAL scripts")

parser.add_argument("--libraries", help="Libraries for scripts to have import access to")

args = parser.parse_args()

if args.knowlon_scripts:
    logging.warning(f"Using experimental knowlon scripts, ignoring --libraries if present...")
    orchestrate(args.vault_path, args.knowlon_scripts)
else:
    logging.info(f"Will attempt to get mqtt config before starting...")
    mqtt_config = get_config_from_env()
    if mqtt_config:
        logging.info(f"Using vault {args.vault_path}, mqtt broker {mqtt_config.broker}:{mqtt_config.port} for user {mqtt_config.username}, and scripts_dir {args.scripts}")
    else:
        logging.info(f"Failed to get mqtt config, proceeding with None config...")

    NervousNote.start_background_actors(args.vault_path, mqtt_config)
    # FIXME: can I delete the password to let it get garbage collected?

    deploy_debug_notes = False
    # pykka.DeadLetterRouter.default_router().start() #?
    orchestrator = Orchestrator.wake("Nervous Notes Orchestrator", args.scripts, args.libraries, deploy_debug_notes)

    try:
        while True:
            input()
    except KeyboardInterrupt:
        logging.info("KeyboardInterrupt detected, stopping...")
    finally:
        logging.info("Orchestrator stopped")
        NervousNote.stop_background_actors()
        orchestrator.stop()
        logging.info("Background actors stopped")
