import json

import pytest
from google.api_core.exceptions import PreconditionFailed

import main
from conftest import FakeBucket


def test_load_returns_none_when_nothing_is_stored(state_bucket: FakeBucket) -> None:
    assert main.load_posted_guids(state_bucket) is None


def test_saved_guids_load_back_with_their_generation(state_bucket: FakeBucket) -> None:
    generation = main.save_posted_guids(state_bucket, {"b", "a"}, 0)

    assert main.load_posted_guids(state_bucket) == ({"a", "b"}, generation)


def test_saves_a_sorted_json_list(state_bucket: FakeBucket) -> None:
    main.save_posted_guids(state_bucket, {"b", "a"}, 0)

    data, _ = state_bucket.objects[main.STATE_OBJECT_NAME]
    assert json.loads(data) == ["a", "b"]


def test_each_save_returns_the_generation_the_next_save_needs(state_bucket: FakeBucket) -> None:
    first = main.save_posted_guids(state_bucket, {"a"}, 0)
    second = main.save_posted_guids(state_bucket, {"a", "b"}, first)

    assert main.load_posted_guids(state_bucket) == ({"a", "b"}, second)


def test_save_fails_if_another_run_wrote_first(state_bucket: FakeBucket) -> None:
    generation = main.save_posted_guids(state_bucket, {"a"}, 0)
    main.save_posted_guids(state_bucket, {"a", "other-run"}, generation)

    with pytest.raises(PreconditionFailed):
        main.save_posted_guids(state_bucket, {"a", "b"}, generation)


def test_first_save_fails_if_the_object_already_exists(state_bucket: FakeBucket) -> None:
    main.save_posted_guids(state_bucket, {"a"}, 0)

    with pytest.raises(PreconditionFailed):
        main.save_posted_guids(state_bucket, {"b"}, 0)


@pytest.mark.parametrize("content", [b"{}", b'["a", 1]', b'"a"'])
def test_load_rejects_content_that_is_not_a_list_of_strings(
    state_bucket: FakeBucket, content: bytes
) -> None:
    state_bucket.objects[main.STATE_OBJECT_NAME] = (content, 1)

    with pytest.raises(ValueError, match="must be a JSON list of strings"):
        main.load_posted_guids(state_bucket)
