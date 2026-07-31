"""Entry point for python -m tandem / the `tandem` console script."""

import logging
import sys


def main(argv: list[str] | None = None) -> None:
    from tandem.config import build_parser, config_from_args

    args = build_parser().parse_args(argv)
    command = args.command or "start"

    if command == "pairings":
        _cmd_pairings()
        return
    if command == "unpair":
        _cmd_unpair(args)
        return
    if command == "doctor":
        from tandem.doctor import run_doctor

        sys.exit(run_doctor())

    # start
    config = config_from_args(args)

    logging.basicConfig(
        level=getattr(logging, config.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    # Import app here so logging is configured before any module-level logs
    from tandem.app import TandemApp

    app = TandemApp(config)
    try:
        app.run()
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()


def _cmd_pairings() -> None:
    from tandem.security import list_pairings

    pairings = list_pairings()
    if not pairings:
        print("No saved pairings.")
        return
    for hostname in pairings:
        print(hostname)


def _cmd_unpair(args) -> None:
    from tandem.security import delete_pairing, list_pairings

    if args.all:
        removed = [h for h in list_pairings() if delete_pairing(h)]
        if removed:
            print(f"Removed {len(removed)} pairing(s): {', '.join(removed)}")
        else:
            print("No saved pairings.")
        return

    if delete_pairing(args.hostname):
        print(f"Removed pairing for {args.hostname}.")
    else:
        print(f"No pairing found for {args.hostname}.")
        sys.exit(1)


if __name__ == "__main__":
    main()
