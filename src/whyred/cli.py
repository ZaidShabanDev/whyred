import argparse

from whyred import __version__


def main(argv: list[str] | None = None) -> int:
    """Run the whyred command line and return the process exit code.

    argv excludes the program name; None reads the real command line.
    """
    parser = argparse.ArgumentParser(
        prog="whyred",
        description="Explain why a CI pipeline failed.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="show the version and exit",
    )

    args = parser.parse_args(argv)

    if args.version:
        print(f"whyred {__version__}")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
