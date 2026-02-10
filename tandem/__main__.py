"""Entry point for python -m tandem."""

import logging
import sys

from tandem.config import parse_args


def main(argv: list[str] | None = None) -> None:
    config = parse_args(argv)

    # Configure logging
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


if __name__ == "__main__":
    main()
