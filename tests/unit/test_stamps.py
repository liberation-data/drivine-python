"""The stamp a save hands back (stamps.handed_back), as drivine4j's Stamps.handedBack, the reference, decides it."""

from drivine.model import stamps

D1, D2, D3 = "1111111111111111", "2222222222222222", "3333333333333333"
L1, L2, L3 = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc"


def test_hands_back_what_the_node_now_carries_when_the_object_carried_what_it_found():
    assert stamps.handed_back(f"{D1}:{L1}", f"{D1}:{L1}", f"{D2}:{L2}") == f"{D2}:{L2}"


def test_hands_back_only_the_tokens_that_were_as_the_object_said():
    assert stamps.handed_back(f"{D1}:{L1}", f"{D1}:{L3}", f"{D2}:{L3}") == f"{D2}:{L1}"
    assert stamps.handed_back(f"{D1}:{L1}", f"{D3}:{L1}", f"{D2}:{L2}") == f"{D1}:{L2}"


def test_hands_an_object_without_a_stamp_the_whole_stamp_of_a_node_it_made_and_the_data_token_of_one_it_found():
    assert stamps.handed_back(None, "", f"{D2}:{L2}") == f"{D2}:{L2}"
    assert stamps.handed_back(None, f"{D1}:{L1}", f"{D2}:{L1}") == f"{D2}:"
    assert stamps.handed_back(None, stamps.NEVER_STAMPED, f"{D2}:{L2}") == f"{D2}:"


def test_hands_an_object_whose_stamp_has_no_links_token_the_data_token_alone_of_a_node_it_found():
    # drivine-cypher-spec#581: as the SQL stores compare them, two missing links tokens are not equal ones.
    assert stamps.handed_back("abc", stamps.NEVER_STAMPED, f"{D2}:{L2}") == "abc:"
    assert stamps.handed_back(f"{D1}:", stamps.NEVER_STAMPED, f"{D2}:{L2}") == f"{D1}:"
    assert stamps.handed_back(f"{D1}:", D1, f"{D2}:{L2}") == f"{D2}:"
    assert stamps.handed_back(f"{D1}:", f"{D1}:{L1}", f"{D2}:{L2}") == f"{D2}:"


def test_hands_an_object_whose_stamp_has_no_links_token_the_links_token_of_a_node_the_save_made():
    assert stamps.handed_back(f"{D1}:", "", f"{D2}:{L2}") == f"{D1}:{L2}"
    assert stamps.handed_back(f"{D1}:", f"{D1}:", f"{D2}:{L2}") == f"{D2}:{L2}"
