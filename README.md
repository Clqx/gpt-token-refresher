# GPT Token Refresher

独立 WebUI：输入 ChatGPT Web 会话 accessToken，经 **GrizzlySMS 全自动接码**完成手机验证，
走 Codex OAuth（本地 PKCE）输出 **refresh_token**。

本工程是 [turb-gpt-free-register](../turb-gpt-free-register) 的伴生前端，
核心逻辑（协议 / Sentinel / 接码 / OAuth）全部复用主项目 `core/phone_verify_refresh.py`。

## 运行

```bash
# 直接使用主项目的虚拟环境（推荐，依赖完全一致）
..\turb-gpt-free-register\.venv\Scripts\python.exe app.py --port 8100

# 打开 http://127.0.0.1:8100
```

主项目定位规则：环境变量 `TURB_ROOT` 优先，否则默认本工程同级目录下的 `turb-gpt-free-register`。

## 前置条件（页面 ⚙️ 配置中心 全 API 化管理，无人工操作）

1. 主项目已安装依赖（`pip install -r requirements.txt`，Python 3.10+）；
2. **代理池**：配置中心粘贴代理列表（每行一个），任务运行时随机抽取；
   也可在任务里单独指定；本地池为空时回落主项目 `PROXY_POOL`；
3. **GrizzlySMS**：配置中心填写 API Key / Service / Country，保存立即生效
   （持久化到本地 `settings.json`，运行时热覆盖主项目 config）。
   支持官方 getNumber 全部可选参数（https://grizzlysms.com/docs）：
   `maxPrice` 价格上限、`providerIds` 运营商白名单、`exceptProviderIds` 运营商黑名单，
   Country 传 `any` 由平台按库存/价格/到达率自动选国家。
   **注意：OpenAI/ChatGPT 的服务代码是 `dr`（API 名称 "AI Chat"），不是 `openai`。**

   配置中心内置 **📊 实时价格速查**：国家下拉列表实时拉自 `getCountries`（206 国，含中英文名称），
   查询结果按价格升序展示 `服务/价格/库存`，`dr` 行高亮标注 ✅ OpenAI；
   每行"应用"按钮一键把 `service + country + maxPrice=该行价格` 写入配置并保存生效
   （非 `dr` 服务会弹确认，防止误切成其他平台导致收不到 OpenAI 短信）。
   页面同时提供余额查询（getBalance）。国家/服务列表内存缓存 1 小时；
4. **邮箱池（OTP 全 API）**：配置中心批量导入通用 API 邮箱，格式 `email----取码地址`，
   写入主项目邮箱池后，登录 OTP 由 `generic_api_mail_client` 全自动 API 收取；
   本工具启动时强制 `USE_EMAIL_SERVICE=True`，不提供任何人工输入步骤
   （`/api/otp` 人工接口仅作极端兜底保留）。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/settings` | 代理池 / GrizzlySMS 状态（含 maxPrice/providerIds）/ 邮箱池统计 |
| GET | `/api/grizzly/balance` | GrizzlySMS 余额查询（官方 getBalance） |
| GET | `/api/grizzly/prices?service&country` | 实时价格（官方 getPricesV3；仅传 service 时拉全量客户端过滤） |
| GET | `/api/grizzly/countries` | 国家列表（官方 getCountries，1h 缓存） |
| GET | `/api/grizzly/services` | 服务列表（官方 getServicesList，1h 缓存） |
| PUT | `/api/settings/proxies` | 整体替换代理池（多行文本或数组） |
| POST | `/api/settings/grizzly` | 更新 GrizzlySMS 配置（热生效） |
| GET | `/api/emails` | 邮箱池列表（取码地址脱敏） |
| POST | `/api/emails` | 批量导入 `email----取码地址` |
| DELETE | `/api/emails/<email>` | 删除邮箱 |
| POST | `/api/jobs` | 创建刷新任务 |
| GET | `/api/jobs/<id>` | 任务状态 / 日志 / 结果 |
| GET/DELETE | `/api/history` | 历史记录查询 / 清空 |

## 流程

```
accessToken
  → 本地解析 JWT（提取 email、拦截过期）
  → 可选：AT 调 accounts/check 在线校验
  → 全新干净会话 + PKCE → Codex authorize → 邮箱 OTP 登录
  → GrizzlySMS 接码（取号→发短信→收码→验码，失败自动 cancel 换号）
  → workspace/select → authorization code → 换 token
  → 输出 refresh_token（可选落盘主项目 codex_accounts/）
```

## 文件

| 文件 | 说明 |
|---|---|
| `app.py` | Flask 应用 + 任务管理（线程池、逐任务日志捕获、历史落盘 history.json） |
| `templates/index.html` | 单页界面（提交任务 / 实时日志 / 结果复制 / 历史记录） |
| `history.json` | 运行历史（自动生成，含 refresh_token，注意本地保密） |
