from utils.direct_public_scrape import html_to_text


def test_html_to_text_excludes_scripts_and_preserves_service_evidence():
    assert html_to_text("<main>Botox $12 per unit</main><script>ignore()</script>") == "Botox $12 per unit"
