"""Reading the skills Codex lists from `codex debug prompt-input`."""

import json

import pytest

from fleet.codex import listed_skill_files


def _prompt(*texts: str, role: str = "developer") -> str:
    return json.dumps(
        [{"type": "message", "role": role, "content": [{"type": "input_text", "text": t}]} for t in texts]
    )


SKILLS = (
    "<skills_instructions>\n## Skills\nA skill is a set of local instructions.\n### Skill roots\n"
    "- `r0` = `/home/u/.codex/skills`\n- `r1` = `/home/u/.codex/skills/.system`\n"
    "### Available skills\n"
    "- My Tool: does things: well (file: r0/claude-code/my-tool/SKILL.md)\n"
    "- imagegen: makes images\nover two lines (file: r1/imagegen/SKILL.md)\n"
    "- project: from the folder Codex runs in (file: /work/.codex/skills/project/SKILL.md)\n"
    "</skills_instructions>"
)


def test_listed_skill_files_read_each_entry_by_its_structure():
    assert listed_skill_files(_prompt("You are Codex.", SKILLS), "here") == [
        ("My Tool", "/home/u/.codex/skills/claude-code/my-tool/SKILL.md"),
        ("imagegen", "/home/u/.codex/skills/.system/imagegen/SKILL.md"),
        ("project", "/work/.codex/skills/project/SKILL.md"),
    ]


def test_listed_skill_files_read_only_the_developers_skills_block():
    agents_md = f"# AGENTS.md instructions\n\nCodex lists skills in <skills_instructions>.\n{SKILLS}"
    prompt = json.loads(_prompt(SKILLS)) + json.loads(_prompt(agents_md, role="user"))
    assert len(listed_skill_files(json.dumps(prompt), "here")) == 3


@pytest.mark.parametrize(
    ("block", "error"),
    [
        (SKILLS.replace("(file: r1/", "(file: r7/"), "root r7, which its table of skill roots lacks"),
        (SKILLS.replace("- imagegen: makes", "- imagegen makes"), "can't read Codex's entry"),
        (SKILLS.replace("### Available skills\n", "### Available skills\nstray text\n"), "can't read Codex's entry"),
        (SKILLS.replace("### Available skills", "### Skills"), "no `### Available skills`"),
    ],
)
def test_listed_skill_files_refuse_a_listing_they_cant_read(block, error):
    with pytest.raises(RuntimeError, match=error):
        listed_skill_files(_prompt(block), "here")


def test_listed_skill_files_refuse_a_prompt_without_one_skills_block():
    with pytest.raises(RuntimeError, match="2 skills blocks"):
        listed_skill_files(_prompt(SKILLS, SKILLS), "here")
