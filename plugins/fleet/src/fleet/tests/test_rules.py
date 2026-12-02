"""The skills the shared rules name."""

from fleet.rules import SkillId, named_skills

RULES_NAMING_SKILLS = (
    "In navari, load the `navari-stack` skill first.\n"
    "Mark what changed (the `cdt:annotate` skill (Claude Code only: it drives cdt)).\n"
    "On the laptop, the `dev-browser` skill. The `navari-stack` skill again.\n"
)


def _ids(*names: str) -> list[SkillId]:
    return [SkillId.parse(name) for name in names]


def test_named_skills_are_the_ones_codex_gets_and_the_claude_only_ones():
    named = named_skills(RULES_NAMING_SKILLS)
    assert named.for_every_agent == _ids("navari-stack", "dev-browser")
    assert named.claude_code_only == _ids("cdt:annotate")
    assert named_skills("Use `Skill(x)`, the skills directory, and a `code` block.\n") == ([], [], [])


def test_named_skills_read_a_reflowed_paragraph_the_same():
    reflowed = RULES_NAMING_SKILLS.replace(" ", "\n")
    assert named_skills(reflowed) == named_skills(RULES_NAMING_SKILLS)
    assert named_skills("the `foo`  skill (Claude  Code\n only: x)") == ([], _ids("foo"), [])


def test_named_skills_are_only_the_documented_form_in_prose():
    rules = (
        "Write a `verify-app` skill, or any `foo` skill.\n"
        "```md\nLoad the `example` skill.\n```\n"
        "~~~\nthe `tilde` skill\n~~~\n"
        "Then load the `real` skill.\n"
    )
    assert named_skills(rules) == (_ids("real"), [], [])


def test_named_skills_skip_plurals_and_longer_words():
    assert named_skills("the `foo` skills, a `bar` skillset, the `baz` skill-based one\n") == ([], [], [])


def test_skill_ids_name_distinct_codex_directories():
    plugin, plain = SkillId.parse("cdt:annotate"), SkillId.parse("cdt-annotate")
    assert (plugin.plugin, plugin.skill, plain.plugin, plain.skill) == ("cdt", "annotate", None, "cdt-annotate")
    assert str(plugin) != str(plain)


def test_named_skills_skip_what_markdown_shows_rather_than_says():
    rules = (
        "<!-- Next month, load the `future` skill. -->\n\n"
        "> ```\n> load the `example` skill\n> ```\n\n"
        "    indented: the `indented` skill\n\n"
        "- a list item\n\n      the `nested-code` skill\n\n"
        "Write ``the `cdt:annotate` skill`` like that, and see <!-- the `inline` skill -->.\n\n"
        "Then the `real` skill.\n"
    )
    assert named_skills(rules) == (_ids("real"), [], [])


def test_named_skills_read_prose_after_a_line_opening_with_a_code_span():
    rules = "```bash``` and then\n\nIn navari, load the `navari-stack` skill.\n"
    assert named_skills(rules) == (_ids("navari-stack"), [], [])


def test_named_skills_read_prose_in_lists_and_quotes():
    rules = (
        "- the `first` skill\n"
        "  and lazily\nthe `second`\nskill\n\n"
        "    - after a blank line, the `third` skill\n\n"
        "> quoted, the `fourth` skill\n"
        "1. ordered, the `fifth` skill\n"
        "* * *\n"
        "## The `sixth` skill\n"
        "Escaped, the \\`seventh` skill\n"
    )
    assert named_skills(rules) == (_ids("first", "second", "third", "fourth", "fifth", "sixth"), [], [])


def test_named_skills_report_a_mention_fleet_cant_take():
    named = named_skills("Load the `my_skill` skill, the `Tool.x` skill, and the `bare` skill (Claude Code only).\n")
    assert (named.for_every_agent, named.claude_code_only) == ([], [])
    assert [u.mention for u in named.unreadable] == [
        "the `my_skill` skill",
        "the `Tool.x` skill",
        "the `bare` skill (Claude Code only)",
    ]
