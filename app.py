# -*- coding: utf-8 -*-
"""
GPT Token Refresher —— 独立 WebUI

输入 ChatGPT Web 会话 accessToken，经 GrizzlySMS 全自动接码完成手机验证，
走 Codex OAuth 输出 refresh_token。

本工程是 turb-gpt-free-register 的伴生前端：核心逻辑（协议/接码/OAuth）
全部复用主项目 core 模块，通过 TURB_ROOT 环境变量或同级目录自动定位主项目。

运行：
    ..\turb-gpt-free-register\.venv\Scripts\python.exe app.py [--port 8100]
"""
import argparse
import json
import logging
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ==================== 定位并挂载主项目 ====================
_HERE = Path(__file__).resolve().parent
TURB_ROOT = Path(os.environ.get("TURB_ROOT", _HERE.parent / "turb-gpt-free-register")).resolve()
if not (TURB_ROOT / "core" / "phone_verify_refresh.py").exists():
    raise RuntimeError(
        f"未找到主项目 turb-gpt-free-register（期望路径: {TURB_ROOT}）。\n"
        "请把本工程放到与主项目同级目录，或设置环境变量 TURB_ROOT 指向主项目根目录。"
    )
if str(TURB_ROOT) not in sys.path:
    sys.path.insert(0, str(TURB_ROOT))

from config import codex as _codex_cfg  # noqa: E402
from core.phone_verify_refresh import run_phone_verify_refresh  # noqa: E402
from flask import Flask, jsonify, render_template, request  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("gtr")

# ==================== 任务管理 ====================
_TLS = threading.local()
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.RLock()
_HISTORY_FILE = _HERE / "history.json"
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="gtr-job")


def _mask_token(token: str) -> str:
    token = token or ""
    return token[:12] + "..." + token[-6:] if len(token) > 24 else "***"


def _load_history() -> list[dict]:
    try:
        return json.loads(_HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_history() -> None:
    try:
        rows = [j["history"] for j in _JOBS.values() if j.get("history")]
        rows = sorted(rows, key=lambda r: r.get("created_at", ""), reverse=True)[:200]
        tmp = _HISTORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(_HISTORY_FILE)
    except Exception as exc:
        logger.warning(f"历史写入失败: {exc}")


class _JobLogHandler(logging.Handler):
    """只捕获本任务线程产生的日志（含 core.* 模块日志）。"""

    def __init__(self, job: dict):
        super().__init__(logging.INFO)
        self.job = job
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record):
        if getattr(_TLS, "job_id", None) == self.job["id"]:
            with _JOBS_LOCK:
                self.job["log"].append(self.format(record))
                if len(self.job["log"]) > 2000:
                    del self.job["log"][:500]


class _SmsConfigOverride:
    """按任务入参临时覆盖 GrizzlySMS 配置，结束恢复。"""

    KEYS = ("SMS_API_KEY", "SMS_SERVICE", "SMS_COUNTRY")

    def __init__(self, overrides: dict):
        self.overrides = {k: v for k, v in overrides.items() if v}
        self._old = {}

    def __enter__(self):
        for k, v in self.overrides.items():
            self._old[k] = getattr(_codex_cfg, k, None)
            setattr(_codex_cfg, k, v)
        return self

    def __exit__(self, *a):
        for k, v in self._old.items():
            setattr(_codex_cfg, k, v)
        return False


# ==================== 本地设置（代理池 / GrizzlySMS） ====================
import random  # noqa: E402

_SETTINGS_FILE = _HERE / "settings.json"


def _load_settings() -> dict:
    try:
        data = json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("proxy_pool", [])
    data.setdefault("grizzly", {})
    return data


def _save_settings(data: dict) -> None:
    tmp = _SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_SETTINGS_FILE)


_SETTINGS = _load_settings()

_GRIZZLY_KEY_MAP = {
    "api_key": "SMS_API_KEY",
    "service": "SMS_SERVICE",
    "country": "SMS_COUNTRY",
    "max_retries": "SMS_MAX_RETRIES",
    # 官方 getNumber 参数（https://grizzlysms.com/docs）
    "max_price": "SMS_MAX_PRICE",
    "provider_ids": "SMS_PROVIDER_IDS",
    "except_provider_ids": "SMS_EXCEPT_PROVIDER_IDS",
}


def _apply_settings() -> None:
    """把本地设置应用到主项目 config（模块属性热覆盖，与主项目热加载机制一致）。

    关键：USE_EMAIL_SERVICE 强制 True —— 邮箱 OTP 全走 API（邮箱池/取码地址），
    本工具不提供任何人工操作步骤。
    """
    from config import email as _email_cfg
    _email_cfg.USE_EMAIL_SERVICE = True

    g = _SETTINGS.get("grizzly") or {}
    for sk, ck in _GRIZZLY_KEY_MAP.items():
        v = g.get(sk)
        if v not in (None, ""):
            setattr(_codex_cfg, ck, v)


_apply_settings()


def _pick_proxy() -> str | None:
    """从本地代理池随机抽一个；池为空返回 None（底层再从主项目 PROXY_POOL 抽）。"""
    pool = [str(p).strip() for p in (_SETTINGS.get("proxy_pool") or []) if str(p).strip()]
    return random.choice(pool) if pool else None


def _run_job(job_id: str, params: dict) -> None:
    _TLS.job_id = job_id
    with _JOBS_LOCK:
        job = _JOBS[job_id]
        job["status"] = "running"
        job["started_at"] = time.strftime("%H:%M:%S")
    handler = _JobLogHandler(job)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        overrides = {
            "SMS_API_KEY": params.get("sms_api_key", ""),
            "SMS_SERVICE": params.get("sms_service", ""),
            "SMS_COUNTRY": params.get("sms_country", ""),
        }
        with _SmsConfigOverride(overrides):
            result = run_phone_verify_refresh(
                access_token=params["access_token"],
                email=params.get("email") or None,
                proxy=params.get("proxy") or _pick_proxy(),
                save_credential=params.get("save_credential", True),
                skip_plan_check=params.get("skip_plan_check", False),
                max_sms_retries=params.get("sms_retries") or None,
            )
        with _JOBS_LOCK:
            job["result"] = result
            job["status"] = "success" if result.get("ok") else "failed"
            job["finished_at"] = time.strftime("%H:%M:%S")
            job["history"] = {
                "id": job_id,
                "created_at": job["created_at"],
                "finished_at": job["finished_at"],
                "email": result.get("email") or params.get("email") or "",
                "ok": bool(result.get("ok")),
                "error": result.get("error", ""),
                "plan_type": result.get("plan_type", ""),
                "phone": (result.get("phone") or {}).get("phone", ""),
                "refresh_token": result.get("refresh_token", ""),
                "file_path": result.get("file_path") or "",
                "access_token_masked": _mask_token(params["access_token"]),
            }
            _save_history()
    except Exception as exc:
        logger.exception("job 异常")
        with _JOBS_LOCK:
            job["status"] = "failed"
            job["finished_at"] = time.strftime("%H:%M:%S")
            job["result"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        root.removeHandler(handler)
        _TLS.job_id = None


# ==================== Flask ====================
app = Flask(__name__)


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/jobs")
def create_job():
    data = request.get_json(force=True, silent=True) or {}
    access_token = (data.get("access_token") or "").strip()
    if not access_token:
        return jsonify({"ok": False, "error": "accessToken 不能为空"}), 400
    job_id = uuid.uuid4().hex[:8]
    job = {
        "id": job_id,
        "status": "pending",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "started_at": "",
        "finished_at": "",
        "email_hint": (data.get("email") or "").strip(),
        "log": [],
        "result": None,
        "history": None,
    }
    with _JOBS_LOCK:
        _JOBS[job_id] = job
    _EXECUTOR.submit(_run_job, job_id, data)
    return jsonify({"ok": True, "job_id": job_id})


@app.get("/api/jobs/<job_id>")
def get_job(job_id: str):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "job 不存在"}), 404
        return jsonify({
            "ok": True,
            "id": job_id,
            "status": job["status"],
            "created_at": job["created_at"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "log": job["log"][-300:],
            "result": job["result"],
        })


@app.get("/api/history")
def history():
    disk = _load_history()
    return jsonify({"ok": True, "rows": disk})


@app.delete("/api/history")
def clear_history():
    try:
        if _HISTORY_FILE.exists():
            _HISTORY_FILE.unlink()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True})


@app.get("/api/config")
def config_view():
    """只回显脱敏配置状态，便于前端提示前置条件是否就绪。"""
    key = str(getattr(_codex_cfg, "SMS_API_KEY", "") or "")
    return jsonify({
        "ok": True,
        "turb_root": str(TURB_ROOT),
        "grizzly": {
            "api_key_set": bool(key),
            "api_key_masked": ("***" + key[-4:]) if key else "",
            "service": getattr(_codex_cfg, "SMS_SERVICE", ""),
            "country": getattr(_codex_cfg, "SMS_COUNTRY", ""),
            "max_retries": getattr(_codex_cfg, "SMS_MAX_RETRIES", 3),
        },
    })


# ==================== 人工邮箱 OTP 通道 ====================
# 主项目 USE_EMAIL_SERVICE=False 时，run_phone_verify_refresh 的邮箱 OTP 会走
# core.manual_otp 等待人工提交，这里提供对应的查询/提交接口。

from core.manual_otp import list_waiting as _otp_waiting, submit_manual_otp as _otp_submit  # noqa: E402


@app.get("/api/otp/waiting")
def otp_waiting():
    return jsonify({"ok": True, "waiting": _otp_waiting()})


@app.post("/api/otp")
def otp_submit():
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("email") or "").strip()
    code = (data.get("code") or "").strip()
    if not email or not code:
        return jsonify({"ok": False, "error": "email 和 code 必填"}), 400
    return jsonify(_otp_submit(email, code))


# ==================== 设置与邮箱池 API（全 API 化，无人工操作） ====================

@app.get("/api/settings")
def get_settings():
    from core.db import generic_api_email_pool_summary
    g = _SETTINGS.get("grizzly") or {}
    key = str(g.get("api_key") or getattr(_codex_cfg, "SMS_API_KEY", "") or "")
    return jsonify({
        "ok": True,
        "proxy_pool": _SETTINGS.get("proxy_pool") or [],
        "grizzly": {
            "api_key_set": bool(key),
            "api_key_masked": ("***" + key[-4:]) if key else "",
            "service": g.get("service") or getattr(_codex_cfg, "SMS_SERVICE", ""),
            "country": g.get("country") or getattr(_codex_cfg, "SMS_COUNTRY", ""),
            "max_retries": g.get("max_retries") or getattr(_codex_cfg, "SMS_MAX_RETRIES", 3),
            "max_price": g.get("max_price") or getattr(_codex_cfg, "SMS_MAX_PRICE", ""),
            "provider_ids": g.get("provider_ids") or getattr(_codex_cfg, "SMS_PROVIDER_IDS", ""),
            "except_provider_ids": g.get("except_provider_ids") or getattr(_codex_cfg, "SMS_EXCEPT_PROVIDER_IDS", ""),
        },
        "email_pool": generic_api_email_pool_summary(),
        "use_email_service": True,
    })


@app.put("/api/settings/proxies")
def put_proxies():
    data = request.get_json(force=True, silent=True) or {}
    raw = data.get("proxies")
    if isinstance(raw, str):
        lines = [l.strip() for l in raw.splitlines()]
    elif isinstance(raw, list):
        lines = [str(l).strip() for l in raw]
    else:
        return jsonify({"ok": False, "error": "proxies 必须是多行文本或数组"}), 400
    pool = [l for l in lines if l and not l.startswith("#")]
    bad = [l for l in pool if "://" not in l]
    if bad:
        return jsonify({"ok": False, "error": f"格式错误（需含 ://）：{bad[0]}"}), 400
    _SETTINGS["proxy_pool"] = pool
    _save_settings(_SETTINGS)
    return jsonify({"ok": True, "count": len(pool)})


@app.post("/api/settings/grizzly")
def set_grizzly():
    data = request.get_json(force=True, silent=True) or {}
    g = _SETTINGS.setdefault("grizzly", {})
    for k in ("api_key", "service", "country", "max_retries",
              "max_price", "provider_ids", "except_provider_ids"):
        if k in data and data[k] not in (None, ""):
            g[k] = data[k]
    _save_settings(_SETTINGS)
    _apply_settings()
    key = str(g.get("api_key") or "")
    return jsonify({"ok": True, "api_key_masked": ("***" + key[-4:]) if key else ""})


@app.get("/api/emails")
def list_emails():
    from core.db import list_generic_api_email_pool, generic_api_email_pool_summary
    rows = list_generic_api_email_pool(limit=500)
    for r in rows:
        url = r.get("code_url") or ""
        r["code_url_masked"] = (url[:40] + "...") if len(url) > 40 else url
        r.pop("code_url", None)
        r.pop("copy_line", None)
    return jsonify({"ok": True, "rows": rows, "summary": generic_api_email_pool_summary()})


@app.post("/api/emails")
def import_emails():
    from core.db import import_generic_api_emails
    data = request.get_json(force=True, silent=True) or {}
    text = str(data.get("lines") or "")
    records = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("----") if "----" in line else line.split("====")
        parts = [x.strip() for x in parts]
        if len(parts) >= 2:
            records.append({"email": parts[0], "code_url": parts[1]})
    if not records:
        return jsonify({"ok": False, "error": "未解析到有效行（格式: email----取码地址）"}), 400
    inserted, skipped = import_generic_api_emails(records)
    return jsonify({"ok": True, "inserted": inserted, "skipped": skipped})


@app.delete("/api/emails/<path:email>")
def delete_email(email: str):
    from core.db import delete_generic_api_email
    return jsonify({"ok": bool(delete_generic_api_email(email))})


# ==================== GrizzlySMS 官方能力：余额 / 实时价格 ====================

class _TempGrizzly:
    """余额/价格查询时临时强制 grizzly provider。"""

    def __enter__(self):
        self._old = getattr(_codex_cfg, "SMS_PROVIDER", "grizzly")
        _codex_cfg.SMS_PROVIDER = "grizzly"
        return self

    def __exit__(self, *a):
        _codex_cfg.SMS_PROVIDER = self._old
        return False


@app.get("/api/grizzly/balance")
def grizzly_balance():
    from core import sms_provider
    with _TempGrizzly():
        return jsonify(sms_provider.get_balance())


@app.get("/api/grizzly/prices")
def grizzly_prices():
    from core import sms_provider
    service = request.args.get("service") or None
    country = request.args.get("country") or None
    with _TempGrizzly():
        return jsonify(sms_provider.get_prices(service=service, country=country))


# 国家/服务列表基本不变，内存缓存 1 小时避免重复拉全量
_LIST_CACHE: dict[str, tuple[float, dict]] = {}
_LIST_CACHE_TTL = 3600


def _cached_list(key: str, fetch) -> dict:
    now = time.time()
    hit = _LIST_CACHE.get(key)
    if hit and now - hit[0] < _LIST_CACHE_TTL:
        return hit[1]
    data = fetch()
    if data.get("ok"):
        _LIST_CACHE[key] = (now, data)
    return data


@app.get("/api/grizzly/countries")
def grizzly_countries():
    from core import sms_provider
    with _TempGrizzly():
        return jsonify(_cached_list("countries", sms_provider.get_countries))


@app.get("/api/grizzly/services")
def grizzly_services():
    from core import sms_provider
    with _TempGrizzly():
        return jsonify(_cached_list("services", sms_provider.get_services))


def main() -> None:
    parser = argparse.ArgumentParser(description="GPT Token Refresher WebUI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    args = parser.parse_args()
    logger.info(f"主项目路径: {TURB_ROOT}")
    logger.info(f"GPT Token Refresher 启动: http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
