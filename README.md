# GX-Daemon

Headless genomics analysis daemon that integrates with the Genolyx Platform.

Combines:
- **Platform integration** from nipt-daemon (authentication, FASTQ download, result/report upload)
- **Carrier Screening analysis** from service-daemon (Nextflow pipeline, VCF annotation, review, reporting)

No embedded Portal UI — operates as an API-only service that receives orders from the Genolyx Platform.

## Quick Start

```bash
cp .env.example .env
# Edit .env with your platform credentials and paths

pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Docker

prod/dev는 nipt-daemon과 동일하게 **env 파일 + 포트**로 구분합니다. compose 파일은 `docker-compose.yml` 하나를 공유하고, dev Portal용 reload 개발만 `docker-compose-dev.yml`을 씁니다.

```bash
cp .env.example .env          # prod Portal (new-api.genolyx.com, host :8010)
cp .env.dev.example .env.dev  # dev Portal  (new-api.genolyx.com, host :8011)

make run-prod    # prod-gx-daemon @ :8010, 로그 session/prod/
make run-dev     # dev-gx-daemon  @ :8011, 로그 session/dev/
make reload-dev  # dev + uvicorn --reload (로컬 코딩)
```

데몬 애플리케이션 로그 (날짜별):

```bash
tail -f session/prod/$(date +%Y%m%d).log   # prod
tail -f session/dev/$(date +%Y%m%d).log    # dev
```

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Health check |
| `POST` | `/analysis/order/{order_id}/submit` | Submit order from Platform |
| `GET` | `/status/{order_id}` | Order status |
| `GET` | `/queue/summary` | Queue summary |
| `GET` | `/order/{order_id}/result` | Analysis result (result.json) |
| `POST` | `/order/{order_id}/report` | Generate PDF report |
| `POST` | `/analysis/order/{order_id}/report` | Generate + upload report to Platform |

## Architecture

```
Platform API ──POST submit──▶ gx-daemon ──▶ Carrier Screening Pipeline
                                   │
                                   ├── Download FASTQ (remote) or use local
                                   ├── Run Nextflow pipeline
                                   ├── VCF annotation + result.json
                                   ├── Upload TAR + notify Platform
                                   └── Review APIs for Portal integration
```

## Platform API (new-api)

Outbound calls follow https://new-api.genolyx.com/api/docs/scalar
(OpenAPI: https://new-api.genolyx.com/api/docs/openapi.json).

Set `PLATFORM_API_BASE=https://new-api.genolyx.com/api`; the `/api` prefix is
part of the base URL. `AUTH_URL` defaults to `${PLATFORM_API_BASE}/auth/login`
when unset. Both example env files target this API; daemon ports remain separate.
Configure credentials in the ignored `.env.dev` or `.env` before startup.
This checkout uses the separate `gx-newdaemon:${APP_ENV}` image. On this server,
`.env.dev` uses host port 8011 and stores orders/literature in `/data/gx-newdaemon/dev`.

Relative outbound routes:

- Authentication: `POST /auth/login`, `/auth/refresh`, `/auth/logout`.
- Orders: `GET /orders/{orderId}`; `PATCH /orders/{orderId}/failed`.
- Sequencing: `GET /sequencing-data/orders/{orderId}` and `/sequencing-data/{id}`.
- Organizations: `GET /organization/clients/{id}` and `/organization/partners/{id}/client`.
- Results: `POST /analysis-results/{orderId}` using `X-API-KEY`.
- TAR: `POST /analysis-results/{orderId}/tar`, PUT bytes to the returned storage URL,
  then `POST /analysis-results/{orderId}/tar/complete` (202 means extraction accepted).
- PDF: `POST /orders/{orderId}/report-upload`, PUT bytes to `uploadUrl`, then
  `POST /orders/{orderId}/report` with `assetId` and the original metadata.
  Signed reports use the same flow with `signed=true`.

Responses use `body`. Patient/report fields in `serviceData` are flattened into
internal order details; sequencing filenames are adapted to the internal asset model.
Storage PUTs carry no platform bearer token. The documented `/signed-pdf` operation
requests signing; it is not the endpoint for uploading an already signed report.

The new API exposes no daemon progress/status mutation endpoint. Progress updates
return `SKIPPED` locally instead of calling the obsolete `/analysis/order/.../status`.
Failure notifications and result/report uploads still use their documented routes.
Inbound daemon routes listed above remain supported. The current Portal submits
 to `POST /orders/{service_type}/{order_id}` (for example `/orders/NIPT/DGNPR26120002`).
The normal body is `{"analysisMode":"full"}`; an omitted or empty body defaults to full.
`algorithm_only` currently returns HTTP 501 before metadata lookup or scheduling, rather than incorrectly running the full pipeline. Missing submit metadata is read from the order's
`serviceData` and its client/partner organization and labs. These lookup APIs require
authorized Bearer credentials under the current backend contract. `API_ACCESS_KEY`
alone cannot authorize these reads; a metadata-only submit can therefore return 502
with the current key-only configuration. A complete legacy metadata body is also accepted;
`type` is inferred from the URL when omitted. Metadata/auth failures are returned before
any analysis is scheduled.

Regression tests: `python -m unittest tests.test_platform_api tests.test_portal_submit -v`.
These are mocked contract tests, not confirmation of live backend authorization or a completed analysis.

Outbound daemon authentication uses `API_ACCESS_KEY` as the `X-API-KEY` header.
It does not log in, refresh JWTs, or send a logout request in this mode.
`API_KEY` is separate: it protects incoming requests to this daemon.
The published spec explicitly permits daemon-key auth for analysis-result POST;
order lookup and sequencing reads require a permitted Bearer token, while failed/TAR/PDF
operations require ADMIN Bearer authorization. The current auth client selects key mode
when `API_ACCESS_KEY` is configured; it does not switch credentials per endpoint.
Endpoint-specific authentication or a backend key-permission change remains necessary
for a complete key-only workflow. Do not assume all outbound operations are authorized
because analysis-result POST accepts the key.
