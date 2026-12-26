import logging
import os
import sys
from contextlib import contextmanager

BLACK, RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = range(8)

RESET_SEQ = "\033[0m"
COLOR_SEQ = "\033[%dm"
BOLD_SEQ = "\033[1m"

# Custom "STATUS" level sits between INFO (20) and WARNING (30). It is the
# default-visible level: concise, docker-compose-style progress lines. Regular
# info() chatter is hidden until the user asks for it with -v.
STATUS = 25
logging.addLevelName(STATUS, "STATUS")

# Single source of truth for the default verbosity.
DEFAULT_LEVEL = STATUS


def formatter_message(message, use_color=True):
    if use_color:
        message = message.replace("$RESET", RESET_SEQ).replace("$BOLD", BOLD_SEQ)
    else:
        message = message.replace("$RESET", "").replace("$BOLD", "")
    return message


COLORS = {
    'WARNING': YELLOW,
    'INFO': GREEN,
    'DEBUG': BLUE,
    'CRITICAL': MAGENTA,
    'ERROR': RED,
    'STATUS': CYAN,
}

# Rich, diagnostic format — only used at DEBUG (-vv and above).
RICH_FORMAT = (
    "[%(asctime)s %(levelname)s "
    "$BOLD%(filename)s{%(lineno)d}$RESET:%(funcName)s()] "
    "%(message)s"
)


#: What the console's colour follows, a command's ``--color``: ``auto``
#: (the default), ``yes`` or ``no``. Set by :func:`set_color`.
_color = "auto"


def colour_wanted(stream, color="auto"):
    """Whether what is written to *stream* is coloured.

    *color* is a command's ``--color``: ``yes`` always, ``no`` never.
    ``auto`` colours only a terminal, and nothing while ``NO_COLOR`` is set
    to anything but nothing (https://no-color.org): a pipe or a file gets
    no escape codes unless asked for them.
    """
    if color != "auto":
        return color == "yes"
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        # a stand-in with no isatty(), or a closed stream
        return False


class ColoredFormatter(logging.Formatter):
    """Level-aware, colorized formatter.

    - DEBUG: full ``[time LEVEL file{line}:func()] message`` diagnostic line.
    - WARNING/ERROR/CRITICAL: ``LEVEL: message`` with a colorized level tag.
    - STATUS/INFO: just ``message`` (docker-compose-style).

    *use_color* colours always or never. Given *stream*, a callable that
    returns the stream the lines go to, the formatter asks
    :func:`colour_wanted` of that stream for each line instead: the console
    handler's is moved to stderr by :func:`to_stderr`, and its lines are
    judged by where they are written then.
    """

    def __init__(self, use_color=True, stream=None):
        logging.Formatter.__init__(self)
        self.use_color = use_color
        self._stream = stream
        self._rich = {colour: formatter_message(RICH_FORMAT, colour)
                      for colour in (True, False)}

    def _coloured(self):
        if self._stream is None:
            return bool(self.use_color)
        return colour_wanted(self._stream(), _color)

    @staticmethod
    def _colorize(levelname, colour):
        if colour and levelname in COLORS:
            color_code = 30 + COLORS[levelname]
            return COLOR_SEQ % color_code + BOLD_SEQ + levelname + RESET_SEQ
        return levelname

    def format(self, record):
        colour = self._coloured()
        if record.levelno <= logging.DEBUG:
            self._style._fmt = self._rich[colour]
            pad = max(0, 8 - len(record.levelname))
            record.levelname = self._colorize(record.levelname, colour) + " " * pad
        elif record.levelno >= logging.WARNING:
            self._style._fmt = "%(levelname)s: %(message)s"
            record.levelname = self._colorize(record.levelname, colour)
        else:  # STATUS, INFO
            self._style._fmt = "%(message)s"
        return logging.Formatter.format(self, record)


# create logger
logger = logging.getLogger('boxman')
logger.setLevel(DEFAULT_LEVEL)

# Only configure the logger if it doesn't have handlers already
if not logger.handlers:
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)

    # handler stays wide open; the *logger* level is the effective gate
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.DEBUG)

    # coloured only where it writes to a terminal, asked line by line:
    # to_stderr() moves it to another stream
    formatter = ColoredFormatter(stream=lambda: ch.stream)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    # Prevent propagation to avoid duplicate logs if this is a child logger
    logger.propagate = False


def status(self, message, *args, **kws):
    """``logger.status(...)`` — emit at the default-visible STATUS level."""
    if self.isEnabledFor(STATUS):
        self._log(STATUS, message, args, **kws)


logging.Logger.status = status


def set_verbosity(count):
    """Map a -v count to a level and apply it. 0->STATUS, 1->INFO, >=2->DEBUG."""
    if count <= 0:
        level = DEFAULT_LEVEL
    elif count == 1:
        level = logging.INFO
    else:
        level = logging.DEBUG
    logger.setLevel(level)
    return level


def set_quiet():
    """Silence everything below WARNING (used by -q/--quiet)."""
    logger.setLevel(logging.WARNING)
    return logging.WARNING


def is_verbose(level=logging.DEBUG):
    """True if the boxman logger currently emits at ``level`` (default DEBUG)."""
    return logger.isEnabledFor(level)


@contextmanager
def suppressed(level=logging.CRITICAL + 1):
    """Temporarily raise the boxman logger level, restoring the prior level after.

    Replaces the old pattern of hardcoding a restore to logging.DEBUG, which
    clobbered any user-selected verbosity.
    """
    prev = logger.level
    logger.setLevel(level)
    try:
        yield
    finally:
        logger.setLevel(prev)


def _console():
    """The handlers that print what the boxman logger logs."""
    return [handler for handler in logger.handlers
            if type(handler) is logging.StreamHandler]


def to_stderr():
    """Write what the boxman logger prints to stderr from now on.

    Its console handler writes to stdout, where a command prints its own
    output too. A command that prints a document there for a program to read
    (``--json``) keeps stdout for the document alone; its log lines, warnings
    and errors included, still reach the user. :func:`streams_kept` puts the
    handler back.
    """
    for handler in _console():
        handler.setStream(sys.stderr)


def set_color(color="auto"):
    """Colour what the console handler prints as a command's ``--color``
    says: ``auto`` only on a terminal (:func:`colour_wanted`), ``yes``
    always, ``no`` never. :func:`streams_kept` puts the one before back."""
    global _color
    _color = color


@contextmanager
def streams_kept():
    """Put the console handler back on the stream it writes to now when the
    block ends, wherever :func:`to_stderr` moved it in between, and its
    colour back to the one :func:`set_color` has set now."""
    global _color
    streams = [(handler, handler.stream) for handler in _console()]
    color = _color
    try:
        yield
    finally:
        for handler, stream in streams:
            handler.setStream(stream)
        _color = color
