"""In-process regression for the synthetic OCR runner's queued readback helper."""
import copy
import unittest
from unittest.mock import patch

from cli import profile_ocr_e2e as runner

OPERATION = 'op-synthetic-0001'
REQUEST = 'req-synthetic-0000000001'
ENDPOINT = '/profiles/ocr-synthetic/resumes/res-synthetic/extract/queued/' + OPERATION


class _Url:
    def render_as_string(self, hide_password=False):
        return 'sqlite:///synthetic-only.db'


class _Engine:
    url = _Url()


class _Store:
    engine = _Engine()


class _Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = repr(body)
        self._body = body

    def json(self):
        return copy.deepcopy(self._body)


class _Client:
    def __init__(self, response):
        self.response = response
        self.paths = []

    def get(self, path):
        self.paths.append(path)
        return self.response


def _readback(**overrides):
    body = {'operation_id': OPERATION, 'request_id': REQUEST, 'state': 'COMPLETED',
            'result': {'status': 'READY_FOR_REVIEW', 'facts': []}}
    body.update(overrides)
    return body


ADMITTED = {'operation_id': OPERATION, 'request_id': REQUEST}


class FinishQueuedExtractionTests(unittest.TestCase):
    def _run(self, client, admitted=ADMITTED, execution=None):
        calls = []

        def fake_execute(operation_id):
            calls.append(operation_id)
            return {'status': 'COMPLETED'} if execution is None else execution

        with patch.object(runner, 'execute_operation', side_effect=fake_execute):
            try:
                result = runner.finish_queued_extraction(
                    client, _Store(), None, 'ocr-synthetic', 'res-synthetic', admitted)
            except AssertionError as error:
                return calls, error, None
        return calls, None, result

    def test_completed_admission_reads_back_its_exact_operation_once(self):
        client = _Client(_Response(200, _readback()))
        calls, error, result = self._run(client)
        self.assertIsNone(error)
        self.assertEqual(calls, [OPERATION])
        self.assertEqual(client.paths, [ENDPOINT])
        self.assertEqual(result['operation_id'], OPERATION)
        self.assertEqual(result['request_id'], REQUEST)

    def test_refuses_when_direct_worker_does_not_complete(self):
        client = _Client(_Response(200, _readback()))
        calls, error, _ = self._run(client, execution={'status': 'FAILED'})
        self.assertIsNotNone(error)
        self.assertEqual(calls, [OPERATION])
        self.assertEqual(client.paths, [])

    def test_refuses_non_completed_readback(self):
        client = _Client(_Response(200, _readback(state='RUNNING')))
        _, error, _ = self._run(client)
        self.assertIsNotNone(error)

    def test_refuses_readback_for_another_operation(self):
        client = _Client(_Response(200, _readback(operation_id='op-other')))
        _, error, _ = self._run(client)
        self.assertIsNotNone(error)

    def test_refuses_readback_for_another_request(self):
        client = _Client(_Response(200, _readback(request_id='req-other-00000000001')))
        _, error, _ = self._run(client)
        self.assertIsNotNone(error)

    def test_refuses_readback_without_result(self):
        body = _readback()
        del body['result']
        _, error, _ = self._run(_Client(_Response(200, body)))
        self.assertIsNotNone(error)

    def test_refuses_non_200_readback(self):
        _, error, _ = self._run(_Client(_Response(404, {'detail': 'missing'})))
        self.assertIsNotNone(error)

    def test_refuses_admission_without_operation_or_request_before_worker_runs(self):
        for admitted in ({'request_id': REQUEST}, {'operation_id': OPERATION},
                         {'operation_id': '', 'request_id': REQUEST},
                         {'operation_id': OPERATION, 'request_id': None}):
            with self.subTest(admitted=admitted):
                client = _Client(_Response(200, _readback()))
                calls, error, _ = self._run(client, admitted=admitted)
                self.assertIsNotNone(error)
                self.assertEqual(calls, [])
                self.assertEqual(client.paths, [])


if __name__ == '__main__':
    unittest.main()
