#!/usr/bin/env python3
"""Work on a KILAI code book in a local git folder: `start`, `finish`, `push`. The program, with its full description,
is `ops/_codebook_dev.py`; `--help` prints it.

THIS FILE IS SMALL ON PURPOSE. Python reads and compiles a whole script before it runs the first line of it, and a
Ctrl-C in that time ends in a bare `KeyboardInterrupt` with exit code 1, which no code of the script can change. So
what is started is these few lines, and the program is compiled after they have taken over Ctrl-C. Only a press before
that, while Python itself starts, is out of reach: Python answers it, as a rule by ending, with nothing sent.
"""


def _too_early(*_signal) -> None:
    """Ctrl-C while the program is still loading: nothing has been started, so there is nothing to look up."""
    import os
    os.write(2, b"\nSTOPPED by Ctrl-C. This run sent nothing.\n")
    os._exit(130)


if __name__ == "__main__":
    try:
        import _signal          # built in; `signal` is a file that imports others, and a press can come in between
        if _signal.getsignal(_signal.SIGINT) is _signal.default_int_handler:
            _signal.signal(_signal.SIGINT, _too_early)
    except KeyboardInterrupt:
        _too_early()

    import os
    import sys

    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)

    import _codebook_dev

    _codebook_dev.leave(_codebook_dev.main(ends=True))
