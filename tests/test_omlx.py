"""oMLX wiring: offline catalog + disabled boundary, then OpenAI protocol against a fake server only."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from storyagent.api.app import create_app
from storyagent.config import ConfigError, load_settings
from storyagent.llm import LLMError, LLMRouter

from .conftest import FAKE_MODELS, FAKE_SERVICES
from .fakes.http_server import FakeServer

MODEL = 'Qwen4-35B-A3B-Uncensored-oQ6e-mtp'


def configured(tmp_path: Path, url: str, *, enabled: bool):
    cfg = tmp_path / 'config'
    cfg.mkdir(parents=True)
    (cfg / 'services.toml').write_text(FAKE_SERVICES + f'\n[services.omlx]\nurl = "{url}"\n'
                                      f'enabled = {str(enabled).lower()}\n')
    (cfg / 'models.toml').write_text(FAKE_MODELS)
    # All ordinary roles keep their baseline. Select oMLX only in the test that calls it explicitly.
    return load_settings({'STORY_AGENT_HOME': str(tmp_path)})


def test_omlx_is_registered_but_disabled_without_changing_shipped_default_routes(tmp_path):
    settings = load_settings({'STORY_AGENT_HOME': str(tmp_path)})
    assert settings.llm_backends['omlx'].kind == 'openai_compat'
    assert settings.llm_backends['omlx'].service == 'omlx'
    assert settings.llm_backends['omlx'].options['configured_models'] == [MODEL]
    assert not settings.services['omlx'].enabled
    assert all(role.backend != 'omlx' for role in settings.llm_roles.values())
    assert 'omlx' not in settings.launch  # cannot be started by bulk launch


def test_disabled_omlx_never_contacts_server_on_catalog_test_or_routed_call(tmp_path):
    with FakeServer() as srv:
        settings = configured(tmp_path, srv.url, enabled=False)
        with TestClient(create_app(settings)) as client:
            state = client.get('/api/llm')
            assert state.status_code == 200
            backend = next(b for b in state.json()['backends'] if b['name'] == 'omlx')
            assert backend['state'] == 'disabled' and backend['models'] == []
            assert backend['configured_models'] == [MODEL]
            assert client.post('/api/llm/test', json={'backend': 'omlx', 'model': MODEL}).status_code == 409
            # Offline configuration is allowed, but selecting it must not bypass the disabled gate.
            r = client.put('/api/llm/roles/prompter', json={'backend': 'omlx', 'model': MODEL})
            assert r.status_code == 200
            r = client.post('/api/ai/prompt', json={'action': 'suggest', 'text': 'a lake'})
            assert r.status_code == 409
            assert r.json()['error']['code'] == 'llm_backend_disabled'
        router = LLMRouter(settings)
        with pytest.raises(LLMError, match='disabled'):
            router.client('omlx')
        assert srv.requests == []  # no discovery, completion, load or unload request


def test_enabled_omlx_uses_exact_model_schema_and_non_thinking_template(tmp_path):
    from storyagent.config import LLMRole

    with FakeServer() as srv:
        srv.route('GET', '/v1/models', {'data': [{'id': MODEL}]})
        srv.route('POST', '/v1/chat/completions', {
            'choices': [{'message': {'content': '{"title":"Lake"}'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 8, 'completion_tokens': 6}})
        settings = configured(tmp_path, srv.url, enabled=True)
        settings.llm_roles['writer'] = LLMRole('writer', 'omlx', MODEL)
        router = LLMRouter(settings)
        assert router.check_role('writer') == ('omlx', MODEL)
        schema = {'type': 'object', 'properties': {'title': {'type': 'string'}}, 'required': ['title']}
        assert router.json('writer', 'Describe a lake', schema=schema) == {'title': 'Lake'}
        calls = [req for req in srv.requests if req.path == '/v1/chat/completions']
        assert len(calls) == 1
        assert calls[0].json['model'] == MODEL
        assert calls[0].json['chat_template_kwargs'] == {'enable_thinking': False}
        assert calls[0].json['response_format']['json_schema']['schema'] == schema
        assert all(req.path in {'/v1/models', '/v1/chat/completions'} for req in srv.requests)


@pytest.mark.parametrize('entry', ['configured_models = "model"', 'configured_models = [""]',
                                   'chat_template_kwargs = "not-a-table"'])
def test_invalid_omlx_catalog_or_template_is_refused(tmp_path, entry):
    cfg = tmp_path / 'config'
    cfg.mkdir()
    (cfg / 'llm.toml').write_text('[llm.backends.omlx]\n' + entry + '\n')
    with pytest.raises(ConfigError):
        load_settings({'STORY_AGENT_HOME': str(tmp_path)})


def test_local_default_profile_is_lazy_and_covers_all_base_roles(tmp_path):
    cfg = tmp_path / 'config'
    cfg.mkdir()
    root = Path(__file__).resolve().parents[1] / 'docs/examples/omlx'
    for name in ('llm.toml', 'services.toml'):
        (cfg / name).write_text((root / name).read_text())
    settings = load_settings({'STORY_AGENT_HOME': str(tmp_path)})
    router = LLMRouter(settings)
    assert settings.services['omlx'].enabled
    assert 'omlx' not in settings.launch
    for role in settings.llm_roles:
        assert router.resolve(role)[:2] == ('omlx', MODEL)
    assert router._clients == {}  # selecting a configured default never constructs a client or loads anything


def test_registered_model_can_be_selected_before_server_inventory_rescan(tmp_path):
    with FakeServer() as srv:
        srv.route('GET', '/v1/models', {'data': [{'id': 'other-model'}]})
        settings = configured(tmp_path, srv.url, enabled=True)
        with TestClient(create_app(settings)) as client:
            response = client.put('/api/llm/roles/writer', json={'backend': 'omlx', 'model': MODEL})
            assert response.status_code == 200
            chosen = next(r for r in response.json()['roles'] if r['name'] == 'writer')
            assert (chosen['backend'], chosen['model']) == ('omlx', MODEL)
            assert client.put('/api/llm/roles/writer', json={'backend': 'omlx', 'model': 'typo'}).status_code == 422
        assert all(req.method == 'GET' and req.path == '/v1/models' for req in srv.requests)
