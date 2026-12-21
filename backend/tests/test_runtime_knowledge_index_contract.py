"""Offline checks for the managed index messages. No index provider required."""
import json
from pathlib import Path
import re
import unittest

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[2]


class KnowledgeIndexContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = json.loads((ROOT / 'contracts/runtime/knowledge-index-v1.json').read_text('utf-8'))
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)
        doc = (ROOT / 'docs/design/knowledge-provider-39.md').read_text('utf-8')
        section = doc.split('## 手动索引任务与受限发布', 1)[1].split('\n## ', 1)[0]
        examples = re.findall(r'```json\n(.*?)\n```', section, re.S)
        cls.submit, cls.cancel, cls.publish, cls.status = map(json.loads, examples)

    def test_examples_are_distinct_message_types(self):
        for name in ('submit', 'cancel', 'publish', 'status'):
            example = getattr(self, name)
            self.validator.validate(example)
            self.validator.evolve(schema={'$ref': f'#/$defs/{name}'}).validate(example)
        self.assertEqual(self.submit['target'], self.status['target'])

    def test_caller_cannot_supply_authority_or_release_fields(self):
        for field in ('actor', 'scope', 'run_id', 'generation_id', 'verification_ref'):
            self.assertFalse(self.validator.is_valid({**self.submit, field: 'unexpected'}))
        target = dict(self.submit['target'], source_revision=0)
        self.assertFalse(self.validator.is_valid(dict(self.submit, target=target)))
        self.assertFalse(self.validator.is_valid(dict(self.cancel, expected_version=0)))

    def test_publish_requires_explicit_precondition_and_evidence(self):
        self.validator.validate(dict(self.publish, expected_generation_id=None))
        for field in ('expected_generation_id', 'verification_ref', 'invocation_id', 'attempt_id'):
            incomplete = self.publish.copy()
            del incomplete[field]
            self.assertFalse(self.validator.is_valid(incomplete), field)

    def test_status_evidence_matches_state(self):
        state = self.status.copy()
        del state['receipt']
        self.assertFalse(self.validator.is_valid(state))
        self.assertFalse(self.validator.is_valid(dict(self.status, state='cancelled')))
        self.assertFalse(self.validator.is_valid(dict(state, state='failed')))
        failure = {'stage': 'verify', 'code': 'INCOMPLETE'}
        self.validator.validate(dict(state, state='failed', failure=failure))
        self.assertFalse(self.validator.is_valid(dict(state, state='queued', failure=failure)))
        del state['attempt_id']
        self.validator.validate(dict(state, state='queued'))
        for phase in ('building', 'verifying', 'publishing'):
            self.assertFalse(self.validator.is_valid(dict(state, state=phase)), phase)
