"""Run a scripted WhatsApp conversation through the staging pipeline.

Usage inside the staging API container:

    python -m app.tools.simulate --scenario /app/scenarios/conv464_like.yaml

The command refuses unless ENVIRONMENT=staging and SIMULATOR_ENABLED is on
(the flag defaults on for staging). It does not schedule a Celery job, so
run it in the API container. Redis must be the staging Redis the API uses.
Outbound WhatsApp and Chatwoot customer sends are captured and printed.
They are not delivered.
"""

import argparse
import json
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Staging conversation simulator")
    parser.add_argument("--scenario", required=True, help="Path to a scenario YAML file")
    parser.add_argument(
        "--stub-vision",
        action="store_true",
        help="Use the scenario vision_text instead of the vision model. For tests.",
    )
    args = parser.parse_args(argv)
    from app.services.conversation_simulator import SimulatorRefused, load_scenario, require_simulator, run_scenario

    try:
        require_simulator()
        report = run_scenario(load_scenario(args.scenario), stub_vision=args.stub_vision)
    except SimulatorRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(report.get("markdown") or "")
    print("--- json ---")
    public = {key: value for key, value in report.items() if key != "markdown"}
    print(json.dumps(public, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
