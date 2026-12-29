"""Synthetic provider-description active embed refusal (MJ-REQ-172)."""
from services.discovery.sources.structured_text import structured_text


def test_embedded_active_content_is_removed_but_role_text_remains():
    description = (
        '<h2>Responsibilities</h2><p>Build reliable systems.</p>'
        '<iframe src="https://fixture.invalid/"><p>embedded frame fallback</p></iframe>'
        '<object data="https://fixture.invalid/"><p>embedded object fallback</p></object>'
        '<p>Collaborate with teammates.</p>'
    )
    assert structured_text(description) == (
        'Responsibilities\nBuild reliable systems.\nCollaborate with teammates.'
    )


def test_lever_description_discards_encoded_embeds_without_losing_role_text():
    from services.discovery.sources.lever import Lever

    posting_id = '00000000-0000-4000-8000-000000000173'
    raw = {
        'id': posting_id,
        'text': 'Platform engineer',
        'hostedUrl': f'https://jobs.lever.co/example/{posting_id}',
        'categories': {'location': 'Remote'},
        'description': ('<p>Build resilient services.</p>'
                        '&lt;iframe&gt;hidden embedded text&lt;/iframe&gt;'
                        '<p>Work with a team.</p>'),
    }
    assert Lever('global:example').normalize(raw)['description'] == (
        'Build resilient services.\nWork with a team.'
    )
