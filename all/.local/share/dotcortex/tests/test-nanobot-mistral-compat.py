"""Offline regressions for Mistral subscription history and safe validation errors."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import unittest

from nanobot.config.schema import ProviderConfig
from nanobot.providers import factory
from nanobot.providers import openai_compat_provider as compat
from nanobot.providers.registry import find_by_name

root = os.environ.get('NANOBOT_PROVIDER_TEST_ROOT')
if root:
    def load(name, rel):
        spec = importlib.util.spec_from_file_location(name, Path(root) / rel)
        module = importlib.util.module_from_spec(spec)
        import sys
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    factory = load('nanobot.providers.factory', 'providers/factory.py')
    compat = load('nanobot.providers.openai_compat_provider', 'providers/openai_compat_provider.py')

class MistralCompatibilityTests(unittest.TestCase):
    def spec(self, name='mistral_vibe', endpoint='https://api.mistral.ai/v1'):
        return factory._provider_spec_for_config(name, ProviderConfig(api_key='subscription-fixture', api_base=endpoint))

    def test_subscription_alias_uses_mistral_wire_contract(self):
        for base in ('https://api.mistral.ai/v1', 'https://api.mistral.ai/v1/'):
            with self.subTest(base=base):
                self.assertEqual(self.spec(endpoint=base).name, 'mistral')

    def test_custom_alias_endpoints_do_not_inherit_contract(self):
        for base in ('https://fixture.invalid/v1', 'https://api.mistral.ai/v1/proxy',
                     'http://api.mistral.ai/v1', 'https://api.mistral.ai/v1?redirect=1'):
            with self.subTest(base=base):
                self.assertIsNone(self.spec(endpoint=base))

    def test_history_filter_preserves_original_and_tool_linkage(self):
        provider = compat.OpenAICompatProvider(api_key='subscription-fixture',
            api_base='https://api.mistral.ai/v1', default_model='mistral-vibe-cli-latest',
            provider_name='mistral_vibe', spec=self.spec())
        history = [{'role':'assistant','content':'Saved visible answer',
            'reasoning_content':'PRIVATE-HISTORY-FIXTURE', 'tool_calls':[{
                'id':'call_very_long_fixture_id','type':'function',
                'function':{'name':'read_file','arguments':'{}'}}]},
            {'role':'tool','tool_call_id':'call_very_long_fixture_id','content':'Saved tool result'},
            {'role':'user','content':'Continue'}]
        before=copy.deepcopy(history)
        result=provider._sanitize_messages(history)
        self.assertNotIn('reasoning_content',result[0])
        self.assertEqual(history,before)
        self.assertEqual(result[0]['content'],'Saved visible answer')
        self.assertEqual(result[1]['content'],'Saved tool result')
        self.assertEqual(result[0]['tool_calls'][0]['id'], result[1]['tool_call_id'])
        self.assertEqual(len(result[1]['tool_call_id']),9)
        self.assertEqual(provider.provider_name,'mistral_vibe')
        self.assertEqual(provider.api_key,'subscription-fixture')

    def test_factory_keeps_subscription_key_separate_from_studio(self):
        from nanobot.config.schema import Config, ModelPresetConfig
        config = Config.model_validate({'providers': {
            'mistral_vibe': {'apiKey': 'subscription-fixture', 'apiBase': 'https://api.mistral.ai/v1'},
            'mistral': {'apiKey': 'studio-fixture', 'apiBase': 'https://api.mistral.ai/v1'}}})
        provider = factory._make_provider_core(config, preset=ModelPresetConfig(
            model='mistral-vibe-cli-latest', provider='mistral_vibe'))
        self.assertEqual(provider.provider_name, 'mistral_vibe')
        self.assertEqual(provider.api_key, 'subscription-fixture')
        self.assertEqual(provider._spec.name, 'mistral')

    def test_standard_mistral_is_unchanged(self):
        self.assertIs(self.spec(name='mistral'),find_by_name('mistral'))

    def test_deepseek_keeps_its_own_reasoning_contract(self):
        self.assertEqual(self.spec(name='deepseek').name,'deepseek')
        self.assertFalse(find_by_name('deepseek').strip_history_reasoning_content)

    def test_validation_errors_do_not_echo_rejected_history(self):
        for stringify in (False,True):
            with self.subTest(stringify=stringify):
                body={'detail':[{'type':'extra_forbidden','loc':['body','messages',2,'assistant','reasoning_content'],
                    'msg':'Extra inputs are not permitted','input':'PRIVATE-HISTORY-FIXTURE'}]}
                e=ValueError('PRIVATE-HISTORY-FIXTURE')
                e.body=json.dumps(body) if stringify else body
                e.status_code=422
                result=compat.OpenAICompatProvider._handle_error(e)
                self.assertNotIn('PRIVATE-HISTORY-FIXTURE',result.content)
                self.assertIn('request schema',result.content)
                self.assertEqual(result.finish_reason,'error')
                self.assertEqual(result.error_status_code,422)

    def test_normal_provider_error_remains_actionable(self):
        e=ValueError('fixture failure');e.body={'error':{'message':'Model not available'}}
        self.assertIn('Model not available',compat.OpenAICompatProvider._handle_error(e).content)

if __name__=='__main__':
    unittest.main()
