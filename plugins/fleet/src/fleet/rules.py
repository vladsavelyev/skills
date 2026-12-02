"""The skills the shared rules name, read from their prose."""

import re
from dataclasses import dataclass
from typing import NamedTuple

SKILL_MENTION = re.compile(
    r"\b(?i:the)\s+`(?P<id>[a-z0-9-]+(?::[a-z0-9-]+)?)`\s+skill(?![\w-])"
    r"(?P<claude_code_only>\s+\(Claude\s+Code\s+only\b)?"
)
# A fenced code block, which shows text rather than saying it; one left open runs to the end, as in CommonMark.
CODE_FENCE = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[`~]*[ \t]*$|\Z)", re.MULTILINE | re.DOTALL
)


@dataclass(frozen=True)
class SkillId:
    plugin: str | None
    skill: str

    @classmethod
    def parse(cls, text: str) -> "SkillId":
        plugin, _, skill = text.rpartition(":")
        return cls(plugin or None, skill)

    def __str__(self) -> str:
        return f"{self.plugin}:{self.skill}" if self.plugin else self.skill


class NamedSkills(NamedTuple):
    for_every_agent: list[SkillId]
    claude_code_only: list[SkillId]


def named_skills(rules: str) -> NamedSkills:
    prose = CODE_FENCE.sub("", rules)
    mentions = [(SkillId.parse(m["id"]), bool(m["claude_code_only"])) for m in SKILL_MENTION.finditer(prose)]
    claude_code_only = list(dict.fromkeys(skill for skill, only in mentions if only))
    every = [skill for skill in dict.fromkeys(skill for skill, _ in mentions) if skill not in claude_code_only]
    return NamedSkills(every, claude_code_only)
