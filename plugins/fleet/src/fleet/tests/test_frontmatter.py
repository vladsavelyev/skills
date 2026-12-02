import pytest

from fleet import frontmatter

# (SKILL.md, what fleet says of it). None: Codex lists the skill, as codex-cli 0.172.0 did for each; "can't read":
# Codex lists it, but fleet doesn't read that YAML; anything else: Codex skipped it, and fleet says why.
CASES = [
    ("---\nname: x\ndescription: plain\n---\nbody\n", None),
    ("---\nname: x\ndescription: plain\n---  \n", None),
    ("---  \r\nname: x\r\ndescription: plain\r\n---\r\n", None),
    ('---\n"name": x\n"description": quoted keys\n---\n', None),
    ("---\nname: 'x'\ndescription: 'it''s'\n---\n", None),
    ('---\nname: x\ndescription: " a "\n---\n', None),
    ('---\nname: x\ndescription: "a\n  b"\n---\n', None),
    ("---\nname: x\ndescription: >\n  folded text\n---\n", None),
    ("---\nname: x\ndescription: >-\n  a\n  b\n---\n", None),
    ("---\nname: x\ndescription: |\n  line1\n  line2\n---\n", None),
    ("---\nname: x\ndescription:\n  Use it.\n---\n", None),
    ("---\nname: x\ndescription: first\n  second\n---\n", None),
    ("---\n# a comment\nname: x\ndescription: a #b\n---\n", None),
    ("---\nname: x\ndescription: a: b\n---\n", None),
    ("---\nname:\tx\ndescription: y\n---\n", None),
    ("---\n  name: x\n  description: indented\n---\n", None),
    ("---\nname: 123\ndescription: 1.5\n---\n", None),
    ("---\nname: x\ndescription: true\n---\n", None),
    ("---\ndescription: no name\n---\n", None),
    ("---\nname: ~\ndescription: x\n---\n", None),
    ('---\nname: ""\ndescription: x\n---\n', None),
    ("---\nname: has spaces\ndescription: x\n---\n", None),
    (f"---\nname: {'é' * 64}\ndescription: x\n---\n", None),
    ("---\nname: x\ndescription: x\nmetadata:\n  a: [1, 2]\n---\n", None),
    ("---\nname: x\ndescription: x\nfoo: [unclosed\n---\n", None),
    ("---\nname: &a x\ndescription: *a\n---\n", "fleet can't read"),
    ("---\nname: !!str x\ndescription: x\n---\n", "fleet can't read"),
    ("---\n{name: x, description: flow}\n---\n", "fleet can't read"),
    ("no frontmatter\n", "has no frontmatter"),
    ("\n---\nname: x\ndescription: x\n---\n", "has no frontmatter"),
    ("\ufeff---\nname: x\ndescription: x\n---\n", "has no frontmatter"),
    ("---\nname: x\ndescription: x\n", "has no --- closing"),
    ("---\nname: x\ndescription: x\n----\n", "has no --- closing"),
    ("---\nname: x\ndescription: x\n...\n", "has no --- closing"),
    ("---\n---\n", "isn't valid YAML"),
    ("---\nname: x\n---\n", "has no description"),
    ("---\nname: x\ndescription:\n---\n", "has no description"),
    ('---\nname: x\ndescription: ""\n---\n', "has no description"),
    ('---\nname: x\ndescription: "  "\n---\n', "has no description"),
    ("---\nname: x\ndescription: ~\n---\n", "has no description"),
    ("---\nname: x\ndescription: null\n---\n", "has no description"),
    ("---\nname: x\ndescription: >\n---\n", "has no description"),
    ("---\nname: x\ndescription: |\n   \n---\n", "has no description"),
    ("---\nname: x\ndescription:\n  # comment\n---\n", "has no description"),
    ("---\nname: x\ndescription:\n  - a\n---\n", "has a description that isn't text"),
    ("---\nname: x\ndescription:\n  a: b\n---\n", "has a description that isn't text"),
    ("---\nname: [a]\ndescription: x\n---\n", "has a name that isn't text"),
    ("---\nname: -\ndescription: x\n---\n", "isn't valid YAML"),
    (f"---\nname: {'b' * 65}\ndescription: x\n---\n", "longer than 64 characters"),
    ('---\nname: x\ndescription: "unclosed\n---\n', "isn't valid YAML"),
    ("---\nname: x\ndescription: 'unclosed\n---\n", "isn't valid YAML"),
    ('---\nname: x\ndescription: x\nfoo: "unclosed\n---\n', "isn't valid YAML"),
    ("---\nname:value\ndescription: x\n---\n", "isn't valid YAML"),
    ("---\nname: x\nname: y\ndescription: x\n---\n", "isn't valid YAML"),
    ("---\nname: x\ndescription: x\n foo: y\n---\n", "isn't valid YAML"),
    ("---\nname: x\ndescription:\n\tx\n---\n", "isn't valid YAML"),
    ("---\n%YAML 1.2\nname: x\ndescription: x\n---\n", "isn't valid YAML"),
]


@pytest.mark.parametrize(("skill_md", "verdict"), CASES)
def test_frontmatter_is_read_as_codex_reads_it(skill_md, verdict):
    why = frontmatter.problem(skill_md, "x")
    assert why is None if verdict is None else verdict in why


def test_frontmatter_without_a_name_takes_its_folders_up_to_64_characters():
    assert frontmatter.problem("---\ndescription: x\n---\n", "a" * 64) is None
    assert "its folder's is longer than 64" in frontmatter.problem("---\ndescription: x\n---\n", "a" * 65)
