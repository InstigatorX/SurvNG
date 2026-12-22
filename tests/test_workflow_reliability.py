"""Regression coverage for audited workflow failures."""
import json
from pathlib import Path

import pytest
import yaml

from survng.app.security import required_api_scope
from survng.app.support_bundle import _safe_value


def test_text_search_is_read_only_but_mutations_remain_admin():
    assert required_api_scope('POST', '/api/semantic-search') == 'read'
    for method, path in [('DELETE', '/api/semantic-search'), ('POST', '/api/semantic-search/reindex'), ('PUT', '/api/tls')]:
        assert required_api_scope(method, path) == 'admin'


@pytest.mark.parametrize('value', [
    '/Users/example/models/person.xml', '/private/tmp/session/database.sqlite3',
    '/Volumes/Recordings/gate/clip.mp4', '/custom-root/video.mp4',
    'open failed: "/Users/Example Person/private/model.xml"',
    r'failed: C:\Users\Example\model.xml', r'failed: \\server\private\model.xml',
])
def test_support_paths_are_redacted_across_platforms(value):
    sanitized = _safe_value({'message': value, 'model_xml': value})
    assert 'example' not in json.dumps(sanitized).lower()
    assert 'model.xml' not in json.dumps(sanitized)
    assert 'clip.mp4' not in json.dumps(sanitized)
    assert sanitized['model_xml'] == '[redacted]'
    assert '[redacted-path]' in sanitized['message']


def test_both_compose_examples_forward_go2rtc_settings():
    root = Path(__file__).resolve().parents[1]
    documented = (root / 'README.install.docker.md').read_text().split('cat > /tmp/survng.compose.yaml <<EOF\n', 1)[1].split('\nEOF', 1)[0]
    for text in [(root / 'compose.yaml').read_text(), documented.replace('\\$', '$')]:
        env = yaml.safe_load(text)['services']['survng']['environment']
        assert env['SURVNG_GO2RTC'] == '${SURVNG_GO2RTC:-1}'
        assert env['SURVNG_GO2RTC_CONFIG'] == '${SURVNG_GO2RTC_CONFIG:-/config/go2rtc.yaml}'
        # Exercise default, disabled bundled process, and a custom mounted path.
        import re
        for selected in ({}, {'SURVNG_GO2RTC': '0', 'SURVNG_GO2RTC_CONFIG': '/config/external.yaml'}):
            resolved = {key: re.sub(r'\$\{([^:}]+):-([^}]+)\}', lambda m: selected.get(m[1]) or m[2], value) for key, value in env.items() if key.startswith('SURVNG_GO2RTC')}
            assert resolved['SURVNG_GO2RTC'] == selected.get('SURVNG_GO2RTC', '1')
            assert resolved['SURVNG_GO2RTC_CONFIG'] == selected.get('SURVNG_GO2RTC_CONFIG', '/config/go2rtc.yaml')
