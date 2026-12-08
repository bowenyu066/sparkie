"""Other names a meeting uses for Sparkie.

SPARKIE_ALIASES is a comma-separated list, for example the display name the bot joined under.
Every model that decides whether a line is meant for Sparkie is told about them.
"""
import os

MAX_ALIASES = 5
MAX_ALIAS_CHARS = 40


def aliases(env=None):
    env = os.environ if env is None else env
    names = [' '.join(part.split())[:MAX_ALIAS_CHARS] for part in (env.get('SPARKIE_ALIASES') or '').split(',')]
    return [name for name in names if name][:MAX_ALIASES]


def alias_note(env=None):
    """A sentence for a prompt, or '' when the meeting only uses the name Sparkie."""
    names = aliases(env)
    if not names:
        return ''
    quoted = ' or '.join(f'"{name}"' for name in names)
    return f'In this meeting people call Sparkie {quoted}; that name means Sparkie, and it answers to it. '
