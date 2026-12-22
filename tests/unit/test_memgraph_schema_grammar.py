"""
Memgraph's schema grammar names a full-text index alike where it makes it and where it drops it, so that one whose name
needs quoting, as a label with a quote or a backslash in it gives, is dropped as it was made (drivine-python#654).
"""

from drivine.schema.full_text_index_spec import FullTextIndexSpec
from drivine.schema.schema_grammar import MEMGRAPH_SCHEMA


def test_a_full_text_index_whose_name_needs_quoting_is_dropped_by_the_name_it_was_made_with() -> None:
    spec = FullTextIndexSpec("It's \\label", ("body",))
    made = MEMGRAPH_SCHEMA.create_full_text(spec)
    assert made == ["CREATE TEXT INDEX `It's \\label_body_fulltext` ON :`It's \\label`(body)"]
    assert MEMGRAPH_SCHEMA.drop_full_text(spec, None) == ["DROP TEXT INDEX `It's \\label_body_fulltext`"]


def test_a_given_name_that_needs_quoting_is_quoted_and_a_plain_one_is_not() -> None:
    spec = FullTextIndexSpec("Article", ("title",))
    assert MEMGRAPH_SCHEMA.drop_full_text(spec, "a name") == ["DROP TEXT INDEX `a name`"]
    assert MEMGRAPH_SCHEMA.drop_full_text(spec, "given_name") == ["DROP TEXT INDEX given_name"]
