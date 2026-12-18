import pytest

from src.core.editorial_templates import resolve_template


def test_whitelisted_templates_keep_isolated_duration_ranges():
    assert resolve_template({})[1]["duration_range"] == (45.0, 65.0)
    assert resolve_template({"options": {"editorial_template": "b0807_original_segmented_15_25"}})[1]["duration_range"] == (15.0, 25.0)


@pytest.mark.parametrize("spec", [
    {"options": {"editorial_template": "anything"}},
    {"options": {"editorial_template": "legacy_45_65", "template_id": "b0807_original_segmented_15_25"}},
])
def test_unknown_or_conflicting_template_ids_rejected(spec):
    with pytest.raises(ValueError):
        resolve_template(spec)
