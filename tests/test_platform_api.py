"""Contract regressions for https://new-api.genolyx.com/api/docs/openapi.json."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from app import auth_client, platform_client
from app.auth_client import AuthClient
from app.config import Settings, settings
from app.models import NotificationStatus


class PlatformApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.reply = lambda request: httpx.Response(200, json={"body": {}})
        self.real_client = httpx.AsyncClient

        def handle(request):
            self.requests.append(request)
            return self.reply(request)

        self.transport = httpx.MockTransport(handle)
        self.client_patch = patch.object(httpx, "AsyncClient", side_effect=lambda **kw: self.real_client(transport=self.transport, **kw))
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        for key, value in {
            "platform_api_base": "https://new-api.genolyx.com/api",
            "auth_url": "https://new-api.genolyx.com/api/auth/login",
            "platform_api_enabled": True,
            "api_access_key": None,
        }.items():
            original = getattr(settings, key)
            setattr(settings, key, value)
            self.addCleanup(setattr, settings, key, original)
        self.token_patch = patch.object(auth_client._auth_client, "get_token", return_value="platform-token")
        self.token_patch.start()
        self.addCleanup(self.token_patch.stop)
        self.client = platform_client.PlatformClient()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "report.pdf"
        self.file.write_bytes(b"test-output")

    def paths(self):
        return [(r.method, r.url.path) for r in self.requests]

    async def test_default_and_custom_base_login(self):
        config = Settings(_env_file=None, platform_api_base="https://example.test/api/", auth_url=None)
        self.assertEqual(config.platform_api_base, "https://example.test/api")
        self.assertEqual(config.auth_url, "https://example.test/api/auth/login")
        self.assertEqual(Settings(_env_file=None).platform_api_base, "https://new-api.genolyx.com/api")

    async def test_auth_body_and_refresh_logout_contract(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"accessToken": "new-token", "refreshToken": "refresh"}})
        client = AuthClient()
        self.assertEqual(await client._perform_login(), "new-token")
        self.assertTrue(await client._refresh_access_token())
        await client.logout()
        self.assertEqual(self.paths(), [("POST", "/api/auth/login"), ("POST", "/api/auth/refresh"), ("POST", "/api/auth/logout")])
        self.assertEqual(json.loads(self.requests[-1].content), {"refreshToken": "refresh"})
        self.assertFalse(client.has_valid_token)

    async def test_order_service_data(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"id": "ORDER", "hospitalName": "Hospital", "serviceData": {"patientName": "Patient", "templateKey": "NIPT"}}})
        order = await platform_client.get_order_detail("ORDER")
        self.assertEqual(order.patientName, "Patient")
        self.assertEqual(order.hospital, {"name": "Hospital"})
        self.assertEqual(self.paths(), [("GET", "/api/orders/ORDER")])

    async def test_sequencing_list_and_download(self):
        def reply(r):
            if r.url.host == "storage.test":
                self.assertNotIn("authorization", r.headers)
                return httpx.Response(200, content=b"FASTQ")
            if r.url.path.endswith("/orders/ORDER"):
                return httpx.Response(200, json={"body": [{"id": "SEQ", "orderId": None, "filename": "R1.fastq.gz"}]})
            return httpx.Response(200, json={"body": {"url": "https://storage.test/fastq"}})
        self.reply = reply
        records = await platform_client.get_order_sequencing_data("ORDER")
        self.assertEqual(records[0].asset.path, "R1.fastq.gz")
        path = await platform_client._download_single_fastq("SEQ", records[0].asset.path, self.temp.name)
        self.assertEqual(Path(path).read_bytes(), b"FASTQ")
        self.assertEqual(self.paths()[:2], [("GET", "/api/sequencing-data/orders/ORDER"), ("GET", "/api/sequencing-data/SEQ")])

    async def test_organization_paths_and_prefix(self):
        self.reply = lambda r: httpx.Response(200, json={"body": {"id": "CLIENT", "name": "Client", "prefix": "GX"}})
        self.assertEqual((await platform_client.get_client_detail("CLIENT")).identifier, "GX")
        self.assertEqual((await platform_client.get_client_by_partner("PARTNER")).identifier, "GX")
        self.assertEqual(self.paths(), [("GET", "/api/organization/clients/CLIENT"), ("GET", "/api/organization/partners/PARTNER/client")])

    async def test_results_and_failed_paths(self):
        self.reply = lambda r: httpx.Response(201 if r.method == "POST" else 200, json={"body": {}})
        self.assertEqual((await self.client.notify_analysis_result("ORDER", "nipt")).status, NotificationStatus.SUCCESS)
        await self.client.notify_analysis_failed("ORDER", "nipt", "analysis failed")
        self.assertEqual(self.paths(), [("POST", "/api/analysis-results/ORDER"), ("PATCH", "/api/orders/ORDER/failed")])
        self.assertEqual(json.loads(self.requests[-1].content), {"failedReason": "analysis failed"})

    async def test_progress_has_no_documented_endpoint(self):
        result = await self.client.update_order_status("ORDER", "nipt", "RUNNING", 50)
        self.assertEqual(result.status, NotificationStatus.SKIPPED)
        self.assertEqual(self.requests, [])

    async def test_tar_presigned_upload_and_complete(self):
        def reply(r):
            if r.method == "PUT":
                self.assertNotIn("authorization", r.headers)
                self.assertEqual(r.content, self.file.read_bytes())
                return httpx.Response(200)
            return httpx.Response(202 if r.url.path.endswith("/complete") else 201, json={"body": {"key": "tar-key", "url": "https://storage.test/tar"}})
        self.reply = reply
        result = await self.client.upload_analysis_file("ORDER", str(self.file))
        self.assertEqual(result.status, NotificationStatus.SUCCESS)
        self.assertEqual(result.response_code, 202)
        self.assertEqual(self.paths(), [("POST", "/api/analysis-results/ORDER/tar"), ("PUT", "/tar"), ("POST", "/api/analysis-results/ORDER/tar/complete")])

    async def test_pdf_presigned_upload_for_normal_and_signed(self):
        for signed in (False, True):
            self.requests.clear()
            def reply(r):
                if r.method == "PUT":
                    self.assertNotIn("authorization", r.headers)
                    self.assertEqual(r.headers["content-type"], "application/pdf")
                    self.assertEqual(r.content, self.file.read_bytes())
                    return httpx.Response(200)
                return httpx.Response(201, json={"body": {"assetId": "asset", "uploadUrl": "https://storage.test/pdf", "contentType": "application/pdf"}})
            self.reply = reply
            result = await self.client.upload_pdf_report("ORDER", str(self.file), signed=signed)
            self.assertEqual(result.status, NotificationStatus.SUCCESS)
            self.assertEqual(result.response_code, 201)
            self.assertEqual(self.paths(), [("POST", "/api/orders/ORDER/report-upload"), ("PUT", "/pdf"), ("POST", "/api/orders/ORDER/report")])
            metadata = json.loads(self.requests[0].content)
            self.assertEqual(metadata["signed"], signed)
            self.assertEqual(json.loads(self.requests[-1].content), {**metadata, "assetId": "asset"})

    async def test_failed_storage_upload_does_not_store_report(self):
        self.reply = lambda r: httpx.Response(403) if r.method == "PUT" else httpx.Response(201, json={"body": {"uploadUrl": "https://storage.test/pdf", "contentType": "application/pdf", "assetId": "asset"}})
        result = await self.client.upload_pdf_report("ORDER", str(self.file))
        self.assertEqual(result.status, NotificationStatus.FAILED)
        self.assertEqual(len(self.requests), 2)

    async def test_disabled_and_missing_file_do_not_call_api(self):
        settings.platform_api_enabled = False
        self.assertEqual((await self.client.upload_analysis_file("ORDER", str(self.file))).status, NotificationStatus.SKIPPED)
        settings.platform_api_enabled = True
        self.assertEqual((await self.client.upload_pdf_report("ORDER", "/missing.pdf")).status, NotificationStatus.NOT_FOUND)
        self.assertEqual(self.requests, [])

    async def test_empty_submit_metadata_from_order_client_and_labs(self):
        with patch.object(settings, 'api_username', 'test-user'), patch.object(settings, 'api_password', 'test-password'):
            def reply(request):
                if request.url.path == '/api/orders/ORDER':
                    body = {'id':'ORDER', 'clientId':'CLIENT', 'sampleId':'sample', 'serviceData':{'patientBirthDate':'1990-01-01'}}
                elif request.url.path.endswith('/labs'):
                    body = [{'identifier':'lab'}, {'identifier':None}]
                else:
                    body = {'id':'CLIENT','sequencingDataMethod':'REMOTE'}
                return httpx.Response(200, json={'body':body})
            self.reply = reply
            dto = await platform_client.resolve_portal_submit('ORDER','NIPT',{})
        self.assertEqual(dto.type,'NIPT')
        self.assertEqual(dto.patientBirthDate,'1990-01-01')
        self.assertEqual(dto.sampleBarcode,'sample')
        self.assertEqual(dto.sequencingDataMethod,'REMOTE')
        self.assertEqual(dto.labIdentifier,['lab'])
        self.assertEqual(self.paths(), [('GET','/api/orders/ORDER'),('GET','/api/organization/clients/CLIENT'),('GET','/api/organization/clients/CLIENT/labs')])

    async def test_partner_metadata_and_birth_alias(self):
        with patch.object(settings, 'api_username', 'test-user'), patch.object(settings, 'api_password', 'test-password'):
            def reply(request):
                if request.url.path == '/api/orders/ORDER':
                    body = {'partnerId':'PARTNER', 'serviceData':{'patientBirth':'1990-01-01','labIdentifier':['lab']}}
                else:
                    body = {'id':'CLIENT','sequencingDataMethod':'LOCAL'}
                return httpx.Response(200,json={'body':body})
            self.reply = reply
            dto = await platform_client.resolve_portal_submit('ORDER','NIPT',{})
        self.assertEqual(dto.sequencingDataMethod,'LOCAL')
        self.assertEqual(self.paths()[-1],('GET','/api/organization/partners/PARTNER/client'))

    async def test_submit_missing_credentials_does_not_call_platform(self):
        with patch.object(settings, 'api_username', None), patch.object(settings, 'api_password', None):
            with self.assertRaisesRegex(RuntimeError,'API_ACCESS_KEY'):
                await platform_client.resolve_portal_submit('ORDER','NIPT',{})
        self.assertEqual(self.requests,[])

    async def test_complete_submit_needs_no_metadata_lookup(self):
        data = {'patientBirthDate':'1990-01-01','sequencingDataMethod':'REMOTE','labIdentifier':['lab']}
        dto = await platform_client.resolve_portal_submit('ORDER','NIPT',data)
        self.assertEqual(dto.type,'NIPT')
        self.assertEqual(self.requests,[])

    async def test_access_key_auth_never_logs_in(self):
        with patch.object(settings, 'api_access_key', 'test-daemon-key'):
            client = AuthClient()
            with patch.object(client, '_perform_login', side_effect=AssertionError('must not login')):
                headers = await client.get_auth_headers()
                self.assertEqual(headers['X-API-KEY'],'test-daemon-key')
                self.assertNotIn('Authorization',headers)
                await client.auth_request('GET','https://new-api.genolyx.com/api/orders/ORDER')
                await client.logout()
        self.assertEqual(self.requests[0].headers['X-API-KEY'],'test-daemon-key')
        self.assertNotIn('Authorization',self.requests[0].headers)
        self.assertEqual(len(self.requests),1)

    async def test_access_key_401_does_not_attempt_jwt_refresh(self):
        self.reply = lambda r: httpx.Response(401,json={'message':'Unauthorized'})
        with patch.object(settings, 'api_access_key', 'test-daemon-key'):
            client = AuthClient()
            with patch.object(client, 'get_token', side_effect=AssertionError('must not request JWT')):
                with self.assertRaises(httpx.HTTPStatusError):
                    await client.auth_request('GET','https://new-api.genolyx.com/api/orders/ORDER')
        self.assertEqual(len(self.requests),1)


if __name__ == "__main__":
    unittest.main()
