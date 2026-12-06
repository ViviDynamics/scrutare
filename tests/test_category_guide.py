"""Code, not persona wording, defines what each finding category means."""

from test_review_inputs import CONFIG
from test_review_inputs import capture as capture

from scrutare.config import parse_config
from scrutare.engine import persona_inputs
from scrutare.engine.review_inputs import prepare_review_inputs
from scrutare.personas import PersonaDefinition


def test_every_persona_gets_code_owned_category_definitions(capture):
    inputs = prepare_review_inputs(capture, parse_config(CONFIG))
    entries = (*parse_config(CONFIG).personas, PersonaDefinition("custom", "Review docs.\n"))
    for view in persona_inputs.prepare_persona_inputs(inputs, entries):
        assert persona_inputs.CATEGORY_GUIDE in view.prompt
    guide = persona_inputs.CATEGORY_GUIDE
    for category in ("correctness", "security", "regression", "docs", "consistency", "style"):
        assert f"{category} for" in guide
    assert "A missing or wrong step in prose is docs, not correctness." in guide
