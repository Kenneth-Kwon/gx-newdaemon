"""Portal inbound route contract without executing pipelines or platform requests."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from app import main


class PortalSubmitTests(unittest.TestCase):
    def setUp(self):
        self.qm = MagicMock()
        self.qm.enqueue = AsyncMock()
        self.background = AsyncMock()
        self.patches = [
            patch.object(main, 'get_queue_manager', return_value=self.qm),
            patch.object(main, 'get_plugin', return_value=object()),
            patch.object(main, '_enqueue_nipt_order', self.background),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.headers = {'X-API-Key': main.ACCESS_KEY} if main.ACCESS_KEY else {}
        self.payload = {
            'patientBirthDate': '1990-01-01',
            'sequencingDataMethod': 'REMOTE',
            'labIdentifier': ['lab'],
            'sampleBarcode': 'barcode',
        }

    def post(self, path, body):
        return self.client.post(path, json=body, headers=self.headers)

    def test_nipt_route_without_redundant_body_type(self):
        response = self.post('/orders/NIPT/TEST_ORDER', self.payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['order_id'], 'TEST_ORDER')
        self.background.assert_awaited_once()
        self.assertEqual(self.background.call_args.args[-1].service_code, 'nipt')
        self.assertEqual(self.background.call_args.args[-2].type, 'NIPT')
        self.qm.enqueue.assert_not_awaited()

    def test_service_routing(self):
        for type_, expected in [('SGNIPT','sgnipt'),('CARRIER_SCREENING','carrier_screening'),('WHOLE_EXOME','whole_exome'),('HEALTH_SCREENING','health_screening')]:
            self.qm.enqueue.reset_mock()
            self.background.reset_mock()
            response = self.post(f'/orders/{type_}/TEST_ORDER', self.payload)
            self.assertEqual(response.status_code, 200, response.text)
            target = self.background if expected == 'sgnipt' else self.qm.enqueue
            self.assertEqual(target.call_args.args[-1].service_code, expected)

    def test_full_analysis_mode_is_accepted(self):
        response = self.post('/orders/NIPT/TEST_ORDER', {**self.payload, 'analysisMode': 'full'})
        self.assertEqual(response.status_code, 200, response.text)
        self.background.assert_awaited_once()

    def test_algorithm_only_is_not_silently_run_as_full(self):
        with patch.object(main, 'resolve_portal_submit') as resolver:
            response = self.post('/orders/NIPT/TEST_ORDER', {'analysisMode': 'algorithm_only'})
        self.assertEqual(response.status_code, 501, response.text)
        resolver.assert_not_called()
        self.background.assert_not_awaited()
        self.qm.enqueue.assert_not_awaited()

    def test_unknown_analysis_mode_is_rejected(self):
        response = self.post('/orders/NIPT/TEST_ORDER', {**self.payload, 'analysisMode': 'invalid'})
        self.assertEqual(response.status_code, 422, response.text)
        self.background.assert_not_awaited()

    def test_legacy_route_still_works(self):
        response = self.post('/analysis/order/TEST_ORDER/submit', {**self.payload, 'type':'NIPT'})
        self.assertEqual(response.status_code, 200, response.text)
        self.background.assert_awaited_once()

    def test_unknown_and_mismatching_types_rejected(self):
        for type_,body in [('UNKNOWN',self.payload),('NIPT',{**self.payload,'type':'SGNIPT'})]:
            response = self.post(f'/orders/{type_}/TEST_ORDER', body)
            self.assertEqual(response.status_code, 400, response.text)
        self.background.assert_not_awaited()
        self.qm.enqueue.assert_not_awaited()

    def test_metadata_error_does_not_enqueue(self):
        with patch.object(main, 'resolve_portal_submit', side_effect=ValueError('Order metadata is missing')):
            response = self.post('/orders/NIPT/TEST_ORDER', {})
        self.assertEqual(response.status_code, 422)
        self.background.assert_not_awaited()

    def test_empty_and_omitted_body_resolve_order_metadata(self):
        from app.models import SubmitOrderDto
        for omit in (False, True):
            self.background.reset_mock()
            resolved = SubmitOrderDto(**self.payload, type='NIPT')
            with patch.object(main, 'resolve_portal_submit', return_value=resolved) as resolver:
                if omit:
                    response = self.client.post('/orders/NIPT/TEST_ORDER', headers=self.headers)
                else:
                    response = self.post('/orders/NIPT/TEST_ORDER', {})
            self.assertEqual(response.status_code, 200, response.text)
            resolver.assert_awaited_once()
            self.background.assert_awaited_once()

    def test_unconfigured_auth_returns_503_before_enqueue(self):
        with patch.object(main, 'resolve_portal_submit', side_effect=RuntimeError('Configure API_USERNAME and API_PASSWORD')):
            response = self.post('/orders/NIPT/TEST_ORDER', {})
        self.assertEqual(response.status_code, 503)
        self.background.assert_not_awaited()

    def test_unsupported_service_preserves_client_error(self):
        with patch.object(main,'get_plugin',return_value=None):
            response = self.post('/orders/NIPT/TEST_ORDER', self.payload)
        self.assertEqual(response.status_code, 400, response.text)
        self.background.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
