import json

import httpx
import pytest

from app.ai import openai_client, usage
from tests.fakes import install

DONE = {'status': 'completed', 'usage': {'input_tokens': 1000, 'output_tokens': 200,
                                          'input_tokens_details': {'cached_tokens': 100}},
        'output': [{'type': 'reasoning', 'id': 'r1'},
                   {'type': 'message', 'content': [{'type': 'output_text', 'text': 'Answer.'}]}]}


@pytest.fixture
def ledger(monkeypatch):
    """Budget calls recorded in memory instead of the database."""
    state = {'reserved': [], 'settled': [], 'refuse': None}

    def reserve(job_id, job, model, amount):
        if state['refuse']:
            raise usage.BudgetRefused(state['refuse'])
        state['reserved'].append((job_id, job, model, amount))
        return len(state['reserved'])

    monkeypatch.setattr(usage, 'reserve', reserve)
    monkeypatch.setattr(usage, 'settle', lambda usage_id, ok, *args, **kwargs: state['settled'].append((ok, args, kwargs)))
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test-not-real')
    monkeypatch.setenv('OPENAI_MODEL', 'gpt-6-astra')
    monkeypatch.setenv('OPENAI_REASONING_EFFORT', 'low')
    return state


def test_not_configured_sends_nothing(monkeypatch, ledger):
    monkeypatch.setenv('OPENAI_MODEL', '')
    calls = install(monkeypatch, openai_client, [])
    with pytest.raises(openai_client.CloudAIError, match='not_configured'):
        openai_client.respond('j', 'deep_question', 'x', [])
    assert calls == [] and ledger['reserved'] == []


def test_budget_refusal_happens_before_any_request(monkeypatch, ledger):
    ledger['refuse'] = 'monthly_budget'
    calls = install(monkeypatch, openai_client, [DONE])
    with pytest.raises(usage.BudgetRefused):
        openai_client.respond('j', 'deep_question', 'x', [{'role': 'user', 'content': 'q'}])
    assert calls == []


def test_success_reserves_then_settles_measured_tokens(monkeypatch, ledger):
    calls = install(monkeypatch, openai_client, [DONE])
    data = openai_client.respond('job-1', 'deep_question', 'be brief', [{'role': 'user', 'content': 'q'}],
                                 tools=[{'type': 'function', 'name': 'get_news'}])
    body = calls[0]['json']
    assert calls[0]['url'] == 'https://api.openai.com/v1/responses'
    assert body['model'] == 'gpt-6-astra' and body['store'] is False and body['reasoning'] == {'effort': 'low'}
    assert body['include'] == ['reasoning.encrypted_content'] and body['tool_choice'] == 'auto'
    assert ledger['reserved'][0][:3] == ('job-1', 'deep_question', 'gpt-6-astra') and ledger['reserved'][0][3] > 0
    ok, args, _ = ledger['settled'][0]
    assert ok is True and args[:3] == (1000, 200, 100)
    assert openai_client.output_text(data) == 'Answer.' and openai_client.function_calls(data) == []


@pytest.mark.parametrize('reply,code,billed', [
    (httpx.ReadTimeout('slow'), 'timeout', True),
    (httpx.ConnectError('down'), 'unavailable', True),
    (httpx.Response(429, json={}), 'http_429', False),
    (httpx.Response(401, json={}), 'http_401', False),
    (httpx.Response(503, json={}), 'http_503', True),
    (httpx.Response(200, content=b'oops'), 'invalid_response', True),
    ({'status': 'failed', 'usage': {}}, 'response_failed', True),
])
def test_failures_are_never_assumed_free_unless_rejected_upfront(monkeypatch, ledger, reply, code, billed):
    install(monkeypatch, openai_client, [reply])
    with pytest.raises(openai_client.CloudAIError) as error:
        openai_client.respond('j', 'deep_question', 'x', [])
    assert error.value.code == code
    ok, _, kwargs = ledger['settled'][0]
    assert ok is False and kwargs['billed_unknown'] is billed


def test_function_calls_are_extracted():
    data = {'output': [{'type': 'function_call', 'call_id': 'c1', 'name': 'get_news', 'arguments': '{}'},
                       {'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'no'}]}]}
    assert [item['call_id'] for item in openai_client.function_calls(data)] == ['c1']
    assert openai_client.output_text(data) == ''


GEMINI_CALL = {'candidates': [{'finishReason': 'STOP', 'content': {'role': 'model', 'parts': [
    {'functionCall': {'id': 'g1', 'name': 'get_news', 'args': {'days': 2}}, 'thoughtSignature': 'sig'}]}}],
    'usageMetadata': {'promptTokenCount': 300, 'candidatesTokenCount': 20, 'thoughtsTokenCount': 80,
                      'cachedContentTokenCount': 50}}
GEMINI_DONE = {'candidates': [{'finishReason': 'STOP', 'content': {'role': 'model', 'parts': [
    {'text': 'thinking', 'thought': True}, {'text': 'Answer.'}]}}],
    'usageMetadata': {'promptTokenCount': 400, 'candidatesTokenCount': 30}}


@pytest.fixture
def gemini(monkeypatch, ledger):
    monkeypatch.delenv('OPENAI_API_KEY')
    monkeypatch.delenv('CLOUD_AI_PROVIDER', raising=False)
    monkeypatch.setenv('GEMINI_API_KEY', 'gemini-test-not-real')
    monkeypatch.setenv('GEMINI_MODEL', 'gemini-test-flash')
    monkeypatch.setenv('GEMINI_THINKING_LEVEL', 'low')
    return ledger


def test_provider_choice(monkeypatch, ledger):
    monkeypatch.setenv('GEMINI_API_KEY', 'g')
    assert openai_client.provider() == 'openai'                 # both keys: OpenAI unless told otherwise
    monkeypatch.setenv('CLOUD_AI_PROVIDER', 'gemini')
    assert openai_client.provider() == 'gemini' and openai_client.name() == 'Gemini'
    monkeypatch.delenv('CLOUD_AI_PROVIDER')
    monkeypatch.delenv('OPENAI_API_KEY')
    assert openai_client.provider() == 'gemini'
    monkeypatch.delenv('GEMINI_MODEL', raising=False)
    assert openai_client.configured() == (False, 'GEMINI_MODEL is not set')


def test_gemini_tool_round_trip_keeps_signatures_and_budget(monkeypatch, gemini):
    calls = install(monkeypatch, openai_client, [GEMINI_CALL, GEMINI_DONE])
    tool = [{'type': 'function', 'name': 'get_news', 'description': 'news', 'parameters': {'type': 'object'}}]
    items = [{'role': 'assistant', 'content': 'earlier'}, {'role': 'user', 'content': 'q'}]
    data = openai_client.respond('job-g', 'deep_question', 'be brief', items, tools=tool)
    assert calls[0]['url'].endswith('/models/gemini-test-flash:generateContent')
    body = calls[0]['json']
    assert body['systemInstruction'] == {'parts': [{'text': 'be brief'}]}
    assert body['contents'] == [{'role': 'model', 'parts': [{'text': 'earlier'}]}, {'role': 'user', 'parts': [{'text': 'q'}]}]
    assert body['tools'][0]['functionDeclarations'][0]['parametersJsonSchema'] == {'type': 'object'}
    assert body['toolConfig'] == {'functionCallingConfig': {'mode': 'AUTO'}}
    assert body['generationConfig']['thinkingConfig'] == {'thinkingLevel': 'low'}
    assert gemini['reserved'][0][:3] == ('job-g', 'deep_question', 'gemini-test-flash')
    assert gemini['settled'][0][1][:3] == (300, 100, 50)        # thinking tokens count as output
    [call] = openai_client.function_calls(data)
    assert (call['name'], call['call_id'], call['arguments']) == ('get_news', 'g1', '{"days": 2}')
    # The deep loop appends the output and the tool result, then asks again with tools off.
    items += data['output'] + [{'type': 'function_call_output', 'call_id': 'g1', 'output': '[1,2]'}]
    final = openai_client.respond('job-g', 'deep_question', 'be brief', items, tools=tool, tool_choice='none')
    contents = calls[1]['json']['contents']
    assert contents[2] == GEMINI_CALL['candidates'][0]['content']            # replayed with its signature
    assert contents[3] == {'role': 'user', 'parts': [{'functionResponse': {'id': 'g1', 'name': 'get_news',
                                                                           'response': {'result': [1, 2]}}}]}
    assert calls[1]['json']['toolConfig'] == {'functionCallingConfig': {'mode': 'NONE'}}
    assert openai_client.output_text(final) == 'Answer.'                     # thoughts never shown


@pytest.mark.parametrize('reply,code', [
    ({'candidates': [], 'promptFeedback': {'blockReason': 'SAFETY'}}, 'response_failed'),
    ({'candidates': [{'finishReason': 'SAFETY', 'content': {}}]}, 'response_failed'),
])
def test_gemini_blocked_answers_fail(monkeypatch, gemini, reply, code):
    install(monkeypatch, openai_client, [reply])
    with pytest.raises(openai_client.CloudAIError, match=code):
        openai_client.respond('j', 'deep_question', 'x', [{'role': 'user', 'content': 'q'}])


def test_gemini_output_limit_is_incomplete_not_failed(monkeypatch, gemini):
    reply = {'candidates': [{'finishReason': 'MAX_TOKENS', 'content': {'parts': [{'text': 'Part'}]}}]}
    install(monkeypatch, openai_client, [reply])
    data = openai_client.respond('j', 'deep_question', 'x', [{'role': 'user', 'content': 'q'}])
    assert data['status'] == 'incomplete' and openai_client.output_text(data) == 'Part'


def test_gemini_structured_answers_use_json_mode_with_the_schema_in_the_instructions(monkeypatch, gemini):
    calls = install(monkeypatch, openai_client, [GEMINI_DONE])
    schema = {'type': 'object', 'properties': {'decision': {'type': 'string'}}}
    openai_client.respond('j', 'chart_signal', 'read the chart', [{'role': 'user', 'content': '{}'}], schema=schema)
    body = calls[0]['json']
    assert body['generationConfig']['responseMimeType'] == 'application/json'
    assert 'responseJsonSchema' not in body['generationConfig'] and 'responseSchema' not in body['generationConfig']
    assert body['systemInstruction']['parts'][0]['text'].endswith(json.dumps(schema, separators=(',', ':')))
