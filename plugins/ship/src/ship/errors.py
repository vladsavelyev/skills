"""The errors ship's code raises on purpose."""


class Refusal(Exception):
    """An expected condition a command can't go past, worded for the person or agent who hit it:
    a branch with no feature issue, an account setup the rule can't resolve. The CLI prints it and
    exits 1; each hook turns it into its own output."""


class NotYet(Refusal):
    """A refusal that clears by itself, once GitHub has caught up with a push. The CLI prints it and
    exits NOT_YET, so its caller runs the command again instead of failing."""


NOT_YET = 75  # sysexits' EX_TEMPFAIL
