"""Tests that .github/dependabot.yml's ignore rules actually match something.

The failure this guards is one that already happened here. The Gradle ignore
rule read `dependency-name: "gradle"` for weeks. It was valid YAML, it raised
no warning, it looked exactly right next to a long comment explaining why it
mattered -- and it never fired once, because Dependabot calls that dependency
`gradle-wrapper` and matches dependency-name whole, anchored at both ends. The
proof arrived when a freshly created repository was handed a 7.6.4 -> 9.9.3
wrapper PR within minutes of its first push: the upgrade the comment said was
being prevented.

An ignore rule that matches nothing is indistinguishable from a working one by
reading it. Nothing validates these strings: GitHub accepts the file, and the
only signal is a PR that should never have been opened, arriving on whatever
schedule the ecosystem block sets -- monthly, here. So these tests encode the
matcher rather than the intention, and a typo fails in CI instead of in a year.

`_wildcard_match` is a faithful port of Dependabot's own comparison in
dependabot-core (common/lib/dependabot/config/update_config.rb): downcase both
sides, treat `*` as the only metacharacter, quote everything else, anchor at
both ends. The `"a" + ... + "a"` padding is theirs too -- it keeps a leading or
trailing `*` from vanishing when the pattern is split.
"""

import re
from pathlib import Path

import pytest
import yaml

CONFIG = Path(__file__).resolve().parents[1] / "dependabot.yml"

# What Dependabot's Gradle updater names the wrapper, hard-coded in
# dependabot-core at gradle/lib/dependabot/gradle/file_parser/
# distributions_finder.rb as `name: "gradle-wrapper"`. Independently confirmed
# by the compatibility-score badge Dependabot put on the 9.9.3 PR against this
# repository, whose query string carried `dependency-name=gradle-wrapper`.
WRAPPER_NAME = "gradle-wrapper"

# Real coordinates from settings.gradle.kts and the module build files. Every
# Gradle name except the wrapper is a groupId:artifactId pair, which is the
# reason bare "gradle" could never have matched anything.
TRIDIUM_COORDINATES = [
    "com.tridium.niagara",
    "com.tridium.vendor",
    "com.tridium.niagara-module",
    "com.tridium.niagara-signing",
    "com.tridium.settings.multi-project",
    "com.tridium.convention.niagara-home-repositories",
]


def _wildcard_match(pattern: str, candidate: str) -> bool:
    """Dependabot's dependency-name comparison, ported verbatim."""
    padded = f"a{pattern.lower()}a"
    joined = ".*".join(re.escape(part) for part in padded.split("*"))
    body = re.sub(r"^a", "", joined)
    body = re.sub(r"a$", "", body)
    return re.fullmatch(body, candidate.lower()) is not None


@pytest.fixture(scope="module")
def gradle_block():
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    blocks = [u for u in config["updates"]
              if u["package-ecosystem"] == "gradle"]
    assert len(blocks) == 1, (
        "An ignore rule lives on one update block and protects only that "
        f"block. Found {len(blocks)} gradle blocks, so the rule has to be "
        "repeated on each and this test taught to check all of them."
    )
    return blocks[0]


def test_the_matcher_reproduces_the_original_bug():
    """Without this, the port could be wrong in the same direction as the bug."""
    assert not _wildcard_match("gradle", WRAPPER_NAME)
    assert _wildcard_match(WRAPPER_NAME, WRAPPER_NAME)


def test_matching_is_anchored_not_a_substring_search():
    assert not _wildcard_match("wrapper", WRAPPER_NAME)
    assert not _wildcard_match("gradle-wrap", WRAPPER_NAME)
    assert _wildcard_match("gradle-*", WRAPPER_NAME)


def test_matching_ignores_case():
    assert _wildcard_match("Gradle-Wrapper", WRAPPER_NAME)


def test_the_gradle_ignore_rule_matches_the_wrapper(gradle_block):
    """The actual point: the shipped rule stops the shipped dependency."""
    rules = gradle_block.get("ignore", [])
    assert rules, "the gradle block has no ignore rule at all"
    matching = [r for r in rules
                if _wildcard_match(r["dependency-name"], WRAPPER_NAME)]
    assert matching, (
        "No ignore rule in the gradle block matches "
        f"{WRAPPER_NAME!r}. Dependabot will propose a major wrapper upgrade, "
        "which breaks Tridium plugin resolution for Niagara 4.15. Patterns "
        f"present: {[r['dependency-name'] for r in rules]}"
    )


def test_the_rule_blocks_major_and_minor_but_still_allows_patch(gradle_block):
    """Holding the 7.6.x line is the intent; freezing it entirely is not.

    A bare dependency-name with no update-types would block patches too, which
    reads like a stricter version of the same rule and is actually a different
    policy.
    """
    matching = [r for r in gradle_block.get("ignore", [])
                if _wildcard_match(r["dependency-name"], WRAPPER_NAME)]
    assert matching, (
        "no rule matches the wrapper, so there is no update-types policy to "
        "check here -- test_the_gradle_ignore_rule_matches_the_wrapper is the "
        "failure to read"
    )
    types = matching[0].get("update-types")
    assert types is not None, (
        "omitting update-types ignores EVERY version of the wrapper, "
        "including the 7.6.x patch updates this project wants"
    )
    assert "version-update:semver-major" in types
    assert "version-update:semver-minor" in types
    assert "version-update:semver-patch" not in types


def test_the_rule_does_not_freeze_the_tridium_plugins(gradle_block):
    """Why the exact name beats the tempting `gradle*`.

    `gradle*` compiles to /^gradle.*$/, which also swallows coordinates like
    `gradle.plugin.<vendor>:<artifact>` -- silently pinning dependencies nobody
    meant to pin. Nothing in this repository starts with "gradle" today, so the
    wildcard would pass unnoticed and bite whoever adds one later.
    """
    rules = gradle_block.get("ignore", [])
    for coordinate in TRIDIUM_COORDINATES:
        caught = [r["dependency-name"] for r in rules
                  if _wildcard_match(r["dependency-name"], coordinate)]
        assert not caught, (
            f"{coordinate} is frozen by {caught}, which was meant to apply "
            "only to the Gradle wrapper"
        )
    assert not any(_wildcard_match(r["dependency-name"],
                                   "gradle.plugin.acme:thing")
                   for r in rules), (
        "an over-broad pattern catches third-party gradle.plugin coordinates"
    )
