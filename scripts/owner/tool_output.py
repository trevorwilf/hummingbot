"""What the owner's Python tools print, read as arguments, and return.

The tools of this folder run in a container of the bot image, for example

    docker exec -it CONTAINER python /home/hummingbot/scripts/owner/open_orders.py --pair XMR-USDT

If a folder of the NAS is mounted over scripts, the same tools are in scripts-copy/owner.

They print counts, yes or no, pass or fail, times, and amounts. They never print a key, an address, a name, an order, or
what a server has answered. So nothing here prints a text that is not written down in a tool: a value is a number, a
time, a yes or no, or one of the texts that a tool has announced with fixed_texts(). An error prints its own fixed text
or, if it is an unexpected one, only its type.

What a tool returns: 0 for a pass, 1 for a check that did not pass, 2 if the tool could not do its work.
"""

import argparse
import logging
import re
import signal
import sys
import warnings
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

# The tools use code of the bot. Python only knows the folder of the tool itself.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))

# A last look at every line. Keys, tokens, ids and addresses are long rows of letters and digits, or have one of these
# signs. No line of a tool does.
LOOKS_SECRET = re.compile(r"(?=[A-Za-z_+/=]*\d)[A-Za-z0-9_+/=]{20,}|\d+\.\d+\.\d+\.\d+|@|://|::")

_FIXED_TEXTS = {"pass", "fail"}


class ToolError(Exception):
    """The tool cannot do its work. The text is printed, so it is always one that is written down in the code."""


def fixed_texts(*texts):
    """Announce the texts that a tool may print as a value."""
    _FIXED_TEXTS.update(texts)
    return texts


def _write(line):
    if LOOKS_SECRET.search(line):
        line = "A line was held back, because it looked like it has a secret."
    print(line, flush=True)


def _text_of(value):
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return f"{value.quantize(Decimal('0.00000001')).normalize() + 0:f}"
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    if value in _FIXED_TEXTS:
        return value
    raise TypeError("A tool can only print a number, a time, a yes or no, or a fixed text")


def say(label, value):
    """Print one line. The label is written down in the tool, only the value comes from outside."""
    _write(f"{label}: {_text_of(value)}")


class _Arguments(argparse.ArgumentParser):
    def error(self, message):
        # The usual message repeats the arguments, and somebody could have typed a key.
        _write("fail: the arguments are not right, see --help")
        sys.exit(2)


def arguments(description):
    return _Arguments(description=description, allow_abbrev=False)


def pair(text):
    """The type of an argument that names a pair, for example XMR-USDT."""
    if not re.fullmatch(r"[A-Z0-9]{1,15}-[A-Z0-9]{1,15}", text):
        raise ValueError
    return text


def moment(text):
    """The type of an argument that is a time. It has to name its time zone, for example 2026-12-28T09:30:00Z."""
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError
    return value


def decimal_number(text):
    """The type of an argument that is an amount."""
    value = Decimal(text) if re.fullmatch(r"[+-]?\d{1,12}(\.\d{1,12})?", text) else None
    if value is None:
        raise ValueError
    return value


def _stop(*_):
    raise KeyboardInterrupt


def run(main, given=None):
    """Run a tool and return its exit code. `main` returns whether the check has passed."""
    was_disabled = logging.root.manager.disable
    logging.disable(logging.CRITICAL)  # the code of the bot logs names, amounts and the answers of servers
    try:
        # "docker stop" sends this signal. A tool with an open order still has to cancel it.
        old_handler = signal.signal(signal.SIGTERM, _stop)
    except ValueError:
        old_handler = None  # not in the main thread
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            passed = main(given)
        _write(f"result: {'pass' if passed else 'fail'}")
        return 0 if passed else 1
    except ToolError as error:
        _write(f"fail: {error}")
    except KeyboardInterrupt:
        _write("fail: the tool was interrupted")
    except Exception as error:
        _write(f"fail: an unexpected error of the type {type(error).__name__}")
    finally:
        logging.disable(was_disabled)
        if old_handler is not None:
            signal.signal(signal.SIGTERM, old_handler)
    return 2
