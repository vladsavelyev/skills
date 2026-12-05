"""The one error ship's code raises on purpose."""


class Refusal(Exception):
    """An expected condition a command can't go past, worded for the person or agent who hit it:
    a branch with no feature issue, an account setup the rule can't resolve. The CLI prints it
    (`worded`) and exits 1; each hook turns it into its own output."""

    @property
    def worded(self) -> str:
        """The refusal as the CLI prints it: its message, then each note its callers added on its way up (`add_note`),
        such as which feature issue it was about."""
        return "\n".join([str(self), *getattr(self, "__notes__", ())])
