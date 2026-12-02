# FlickDock Cloud

TypeScript Workers + D1 + private R2. Runtime/API/security details: ../CLOUD_SYNC.md.

Local: npm ci; npm run typecheck; npm test. Tests use isolated actual local workerd/D1/R2, no cloud credentials or emails. Integration covers auth challenges, Unicode uniqueness, R2-verified 3 MB single-part transfers, persisted static-WASM whole-file SHA256 for multipart, 65 MiB original-byte transfers, same-account instant reuse and last-reference deletion, commit/cancel races, device expiry, quotas and read leases.

For migration 0005, privately export D1 before applying migrations, then deploy the matching Worker. The first authentication challenge atomically indexes existing account names with the same Unicode library as new registrations; users do not need to retry through partial batches. Check `complete=1`, `pending_keys=0` and `pending_aliases=0` using the count-only query below. Existing sessions/content remain intact. Colliding old accounts receive stable aliases only; their original identity columns are not rewritten. New registrations cannot use the reserved alias namespace. Do not run SQL `lower()` over old usernames or merge duplicate rows.

```sql
SELECT (SELECT COUNT(*) FROM accounts) account_count,
 (SELECT COUNT(*) FROM accounts WHERE username_key IS NULL) pending_keys,
 (SELECT COUNT(*) FROM (SELECT username_key FROM accounts WHERE username_key IS NOT NULL GROUP BY username_key HAVING COUNT(*)>1)) collision_groups,
 (SELECT COUNT(*) FROM accounts WHERE login_alias IS NULL AND username_key IN (SELECT username_key FROM accounts GROUP BY username_key HAVING COUNT(*)>1)) pending_aliases,
 (SELECT complete FROM account_name_migration WHERE id=1) complete;
```

Deployment is restricted to the authorized FlickDock account. wrangler.jsonc contains the dedicated non-secret D1 database ID and private bucket name. No source contains provider credentials. Provision AUTH_PEPPER (random >=32 chars) using wrangler secret put with stdin, apply migrations to the dedicated DB, then deploy. Never rotate AUTH_PEPPER after users exist without a deliberate account migration. This service does not enable Workers Paid or R2 public access. No separate 64 MiB/file cap; 8 GiB globally shared storage cap, provider quotas and monthly R2 API budgets remain. An exhausted provider quota suspends cloud requests until its reset while local shelf use continues. Committed files >500 MiB expire after 24 hours; local originals are kept. The final live reference deletion reclaims R2 objects and reserved space, with reader leases and scheduled retries. Existing clients retain 4 MiB single parts and 1 MiB multipart on Workers Free; updated clients opt in to the streamed fast path described below.

EMAIL_PROVIDER remains disabled. The production UI hides email binding at the user’s request. For a future free optional email binding, configure a verified sender domain via Resend, EMAIL_FROM, RESEND_API_KEY and random EMAIL_CODE_SECRET. For Cloudflare arbitrary-recipient Email Sending, the operator must first authorize/onboard the paid capability and sender domain; then add the EMAIL binding. No fake email success, test-recipient mail or registration verification.

The application sends derived password-equivalent auth material only over TLS; never log request bodies, authorization headers, codes, content or provider responses. Observability is disabled in config. Scheduled cleanup runs every 15 minutes and must be monitored. Authenticated password change requires the current password and a fresh device-bound challenge; the account verifier update and revocation of every other device are atomic. The current session remains signed in. This is password change, not recovery without the old password.

Pending uploads appear in the account-private `transfers` catalog before commit, including verified received bytes and the uploading device. `GET /v1/sync/changes` includes the same catalog, so clients need no extra polling request. Pending bytes are never exposed through content download endpoints. Cancel, commit and expiry remove the pending metadata; cancelling an in-flight R2 write reclaims its bytes as soon as the writer releases its lease. An identical original already stored by the same account creates a second item without sending its bytes again, and both items retain the content until the final live reference is deleted.

Updated clients explicitly opt in with `fast_upload: true`. For files up to 90 MiB, the Worker streams one request body to R2 with the file's SHA-256 as a storage checksum. This stays below the Workers Free 100 MB request-body limit without buffering the file or hashing 80 MiB within one Free CPU window. Updated clients request a single streamed original-byte download with `X-FlickDock-Fast-Content: 1`; older clients see a 1 MiB virtual range view and continue to work. A failed fast PUT or GET retries the whole file; larger files retain the resumable 1 MiB multipart protocol. Local workerd throughput is not a prediction of a user's internet speed. Run `bench_cloud_transfer_v188.py --allow-remote-usage --output <path>` only after deployment to measure the actual route with disposable 3 MB and 80 MiB data, SHA checks, and cleanup.

Manual cancellation retains an account-private UUID receipt for seven days. Initialization, status, part writes and commit return `410 UPLOAD_CANCELLED` for that UUID even after all R2 parts and allocations are removed. Cancelling an unknown UUID is idempotent and prevents a delayed initialization from reserving space; a database trigger closes the concurrent initialization race. Receipts do not block uploads in another account and are expired in bounded scheduled batches. An intentional retry starts a new upload UUID. Natural incomplete-upload expiry remains distinct from manual cancellation.

The current receiving-code contract is four uppercase characters containing both a letter and a digit. Ambiguous characters are excluded. The server and both desktop builds must be switched together; obsolete numeric custom codes and eight-character codes are no longer accepted. Code expiry, the refresh deadline, single-use epochs, early reservations and request/IP rate limits remain enforced.

`POST /v1/clipboard/:id/delivery` records only delivery metadata for the current committed clipboard ID and SHA-256. The originating device may register a plan of active account devices and routes; a receiving device may acknowledge only itself, after saving, checking and applying the content. Routes are `lan`, `p2p`, `relay` and `cloud`. Duplicate acknowledgements do not write or notify again. The account WebSocket sends a separate `clipboard_delivery` event; it never republishes the clipboard version or reads an R2 body. `GET /v1/clipboard` includes the latest receipt snapshot for reconnect recovery. Replacing or expiring the slot discards its old receipt snapshot.

Publishing an installer or deploying this service is a separate operation. The build-only review workflow does not deploy these protocol changes.

## 服务配置后台

后台通过官网 Worker 的服务绑定访问云端，在官网同源的 `/admin` 提供页面与 API。Cloudflare Access 仅保护该路径和子路径。Worker 同时校验原始 Access 签名、租户、应用受众、有效期和单一管理员邮箱。通过其他主机直接访问后台将得到 404。官网公开页面、下载和原有客户端接口沿用现有入口。

配置步骤

1. 在官网所在的 Cloudflare Zero Trust 租户创建自托管应用。目的地是 `flickdock.cc.cd/admin`，同时覆盖 `/admin/` 下的页面、资源和 API。Allow 策略只包含指定管理员的邮箱，并启用该邮箱可使用的登录方式。未经登录时检查首页、`/admin` 和 `/admin/api/config`，确认仅后台入口要求验证。
2. 为云端 Worker 设置 `SERVICE_ADMIN_ORIGIN`（官网 HTTPS 源，不带路径或尾斜杠）、`SERVICE_ADMIN_ACCESS_ISSUER`（该租户的 `https://<team>.cloudflareaccess.com`）、`SERVICE_ADMIN_ACCESS_AUD`（后台应用 AUD）、`SERVICE_ADMIN_EMAIL`（单一登录邮箱）和 `SERVICE_CONFIG_SECRET`（独立随机 32 字节，以 64 位十六进制配置为 Worker Secret）。保管该加密密钥以便后续读取现有版本。
3. 翻译默认接受 DeepSeek、OpenAI、OpenRouter 的 HTTPS 源，语音默认接受 BreezeBlue。要接其他服务，配置 `SERVICE_TRANSLATION_ORIGINS` 或 `SERVICE_SPEECH_ORIGINS`，填写逗号分隔的完整 HTTPS 源。翻译支持 Chat Completions 和使用 `text`、`target_language` 的 `/v1/translate` 接口。专用接口处理普通和增量翻译，润色和划词对齐需要支持 Chat Completions 的服务。语音使用 BreezeBlue 兼容的音色目录及带时间戳的音频接口。

在管理后台应用第一版配置前，可用 Worker 变量 `TRANSLATION_PRIMARY_ENDPOINT`、`TRANSLATION_PRIMARY_MODEL` 和 Worker Secret `TRANSLATION_PRIMARY_API_KEY` 设置主翻译服务。接口域名必须在 `SERVICE_TRANSLATION_ORIGINS` 中。已有的 `DEEPSEEK_API_KEY` 提供备用翻译及润色、划词对齐服务。
4. 对当前 D1 先检查迁移记录，在授权后应用 `0009_service_configuration.sql`，发布云端 Worker 再发布同仓库匹配的官网 Worker。保留既有绑定、密钥和客户端路由。未应用后台配置时仍使用原来的环境变量配置。首次上线后，用管理员登录验证后台，用未登录会话验证拒绝访问，并检查公开健康页和下载仍可访问。

编辑后点击「测试草稿」会向各已启用接口发送短固定内容。只有通过的草稿可在 10 分钟内应用。应用和回退都进行版本检查，旧页面无法覆盖新配置。后台读取配置时只返回密钥是否存在。D1 加密保存生效版、上一版和测试草稿，回退恢复上一版的完整地址、密钥、模型和默认音色。

翻译、润色、分段翻译和划词对齐优先尝试主接口。限流、密钥失效、不可用、超时或无效译文触发一次备接口尝试。取消、内容限制和普通请求格式错误维持原有处理。应用后每小时自动运行小样本文字与语音检查，结果供后台查看。测试请求是否计费以供应商规则为准。

验证命令：`npm run typecheck`、`npm run test:service-admin`、`node test/translation-route.mjs`、`node test/speech-route.mjs`。官网路由使用 `npm --prefix website run check`（从仓库根目录执行）。
