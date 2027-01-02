"""Check the issue assignment query against GitHub's current GraphQL schema."""

# GraphQL-core 3.3 rejects GitHub's schema because some types deprecate
# fields that their interfaces still support.
# /// script
# dependencies = ["graphql-core~=3.2.15"]
# ///

from pathlib import Path
from urllib.request import urlopen

from graphql import (
    NoDeprecatedCustomRule,
    Source,
    build_schema,
    parse,
    specified_rules,
    validate,
)

SCHEMA_URL = (
    "https://docs.github.com/public/fpt/schema.docs.graphql"  # codespell:ignore fpt
)
QUERY = Path(__file__).with_name("check_issue_assignment.graphql")


def main() -> None:
    query = parse(Source(QUERY.read_text(encoding="utf-8"), name=QUERY.name))

    with urlopen(SCHEMA_URL, timeout=30) as response:
        schema = build_schema(response.read().decode("utf-8"))

    errors = validate(schema, query, rules=(*specified_rules, NoDeprecatedCustomRule))
    if errors:
        raise SystemExit("\n\n".join(map(str, errors)))


if __name__ == "__main__":
    main()
