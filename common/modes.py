"""Agent modes for the skills playgrounds.

    default  read-only   skills come from the MAIN branch (what other agents use)
    editor   read/write  skills are read from and written to the TESTING branch
    testing  read-only   skills come from the TESTING branch (try out what the editor wrote)

Publishing testing -> main is done outside the playground (merge on GitHub).
"""
from __future__ import annotations

from dataclasses import dataclass

SKILL_FORMAT = (
    "A skill is a directory /skills/<name>/ containing SKILL.md that starts with YAML frontmatter:\n"
    "---\nname: <name>   # lowercase letters, digits, hyphens; MUST equal the directory name\n"
    "description: <one sentence: what it does and when to use it>\n---\n"
    "followed by markdown instructions. Extra files (scripts, templates) may sit next to SKILL.md."
)


@dataclass(frozen=True)
class Mode:
    id: str
    label: str
    writable: bool
    source: str  # "main" | "testing"
    prompt: str


MODES: dict[str, Mode] = {m.id: m for m in (
    Mode("default", "Default · read-only · main", False, "main",
         "You are a helpful assistant. Your skills are loaded from the published `main` branch and are "
         "READ-ONLY in this mode: use them when relevant (read a skill's SKILL.md before following it), "
         "but never try to create or change skills."),
    Mode("editor", "Editor · read/write · testing branch", True, "testing",
         "You are a skill editor. Create and improve skills under /skills/ on the TESTING branch; every "
         "write_file/edit_file there is committed to that branch and is visible to you immediately. "
         "Do not touch anything outside /skills/ except scratch notes.\n\n" + SKILL_FORMAT),
    Mode("testing", "Testing · read-only · testing branch", False, "testing",
         "You are testing skills that are under development. They are loaded from the TESTING branch and are "
         "READ-ONLY in this mode. Use them as a normal user would, and say clearly when a skill is unclear, "
         "wrong or missing something. Do not try to modify skills."),
)}
DEFAULT_MODE = "default"
