import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

from flask import Flask, abort, flash, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .runner import validate_request
from .catalog import CATALOG_SITES, SITES
from .executors import validate_spec
from .schedule import display_time, validate_schedule
from .storage import Store
from .account_login import LoginError, LoginManager, credentials, website_credentials
from .session_pairing import SessionPairingManager
from .xingchi import task_spec as xingchi_spec
from .checkin_api import uses_api
from .connection_identity import bound_account, repair_candidate
from .browser_page_rules import known_metric_defaults
from . import update_client


def env_bool(name, default=False):
    value = os.environ.get(name, str(default)).lower()
    if value not in ("true", "false", "1", "0"):
        raise ValueError(f"{name} 必须为 true 或 false。")
    return value in ("true", "1")


def display_build_revision(value):
    if not isinstance(value, str):
        return "unknown"
    value = value.strip()
    if not value:
        return "local"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", value):
        return "unknown"
    return value[:12]


def normalize_quick_site_url(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError("请粘贴有效的网站地址。")
    value = value.strip()
    if any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise ValueError("网站地址不能包含空格或控制字符。")
    scheme = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", value)
    if scheme:
        if scheme.group(1).lower() != "https":
            raise ValueError("请使用有效的 HTTPS 网站地址，不支持带账号密码或非标准端口的地址。")
    else:
        value = "https://" + value
    try:
        parsed = urlsplit(value)
        port = parsed.port
        hostname = parsed.hostname
        if (parsed.scheme.lower() != "https" or not hostname or parsed.username is not None
                or parsed.password is not None or port not in (None, 443)):
            raise ValueError()
        hostname = hostname.rstrip(".").encode("idna").decode("ascii").lower()
        if not hostname:
            raise ValueError()
        netloc = f"[{hostname}]" if ":" in hostname else hostname
        path = parsed.path or "/"
        return urlunsplit(("https", netloc, path, parsed.query, parsed.fragment)), hostname
    except (UnicodeError, ValueError):
        raise ValueError("请使用有效的 HTTPS 网站地址，不支持带账号密码或非标准端口的地址。") from None


def create_app(overrides=None):
    app = Flask(__name__)
    app.config.update(
        DATA_DIR=os.environ.get("AUTOSIGN_DATA_DIR", "data"),
        ADMIN_PASSWORD=os.environ.get("AUTOSIGN_ADMIN_PASSWORD", ""),
        ENCRYPTION_KEY=os.environ.get("AUTOSIGN_SECRET_KEY", ""),
        BUILD_REVISION=os.environ.get("AUTOSIGN_BUILD_REVISION", "local"),
        UPDATE_DIR=os.environ.get("AUTOSIGN_UPDATE_DIR", update_client.CONTROL_DIR),
        DEFAULT_TIMEZONE=os.environ.get("AUTOSIGN_TIMEZONE", "Asia/Shanghai"),
        ALLOW_PRIVATE_TARGETS=env_bool("AUTOSIGN_ALLOW_PRIVATE_TARGETS"),
        SESSION_COOKIE_SECURE=env_bool("AUTOSIGN_COOKIE_SECURE"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=768 * 1024,
        TRUSTED_HOSTS=None,
    )
    if overrides:
        app.config.update(overrides)
    password = app.config["ADMIN_PASSWORD"]
    key = app.config["ENCRYPTION_KEY"]
    if not isinstance(password, str) or len(password) < 12 or len(password) > 256:
        raise ValueError("请设置 12 至 256 字符的 AUTOSIGN_ADMIN_PASSWORD，或先执行 setup.sh。")
    if not key:
        raise ValueError("请设置 AUTOSIGN_SECRET_KEY，或先执行 setup.sh。")
    validate_schedule("08:00", app.config["DEFAULT_TIMEZONE"])
    store = Store(app.config["DATA_DIR"], key)
    app.config["SECRET_KEY"] = hashlib.sha256(("autosign-session:" + key).encode()).digest()
    store.initialize_admin(generate_password_hash(password), secrets.token_urlsafe(32))
    app.extensions["store"] = store
    account_login = LoginManager()
    app.extensions["account_login"] = account_login
    session_pairings = SessionPairingManager()
    app.extensions["session_pairings"] = session_pairings
    attempts = {}
    attempt_lock = threading.Lock()
    probe_slot = threading.BoundedSemaphore(1)

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.context_processor
    def inject_build_revision():
        return {"build_revision": display_build_revision(app.config.get("BUILD_REVISION")),
                "unread_notices": store.activity.unread() if session.get('authenticated') else 0}

    @app.before_request
    def protect():
        if session.get("authenticated") and session.get("auth_version") != store.admin_auth()["version"]:
            account_login.cancel_owner(session.get("login_owner"))
            session_pairings.discard_owner(session.get("login_owner"))
            session.clear()
        if request.endpoint not in ("login", "static", "healthz", "browser_session_pairing_complete") and not session.get("authenticated"):
            return redirect(url_for("login"))
        if (request.method == "POST" and request.endpoint not in ("login", "logout")
                and update_client.maintenance(app.config["UPDATE_DIR"])):
            abort(503, description="正在更新服务，请等待更新完成后再操作。")
        # The one-use pairing capability authorizes this extension upload in place of the admin cookie.
        if request.method == "POST" and request.endpoint != "browser_session_pairing_complete":
            token = request.form.get("csrf_token", "")
            expected = session.get("csrf", "")
            if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
                abort(400, description="页面已过期，请刷新页面后重试。")

    @app.after_request
    def response_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    def healthz():
        with store.connect() as db:
            db.execute("SELECT 1")
        worker = app.extensions.get("worker")
        healthy = worker is None or worker.healthy()
        return {"status": "ok" if healthy else "unavailable"}, 200 if healthy else 503

    @app.get("/system/update")
    def system_update():
        return render_template("system_update.html")

    def notification_channels():
        states = {
            'unconfigured': ('未配置', '展开此渠道并保存配置后即可测试。', 'muted'),
            'untested': ('待测试', '配置已保存，点击发送测试通知。', 'muted'),
            'pending': ('等待测试', '测试已加入推送队列，正在等待发送…', 'muted'),
            'sending': ('测试发送中', '正在联系推送服务，请稍候…', 'muted'),
            'sent': ('服务商已接受', '服务商已接受测试通知，请到微信、Telegram 等接收端确认收到。', 'active'),
            'failed': ('发送未确认', '未确认推送成功，请检查密钥、接收端设置及服务器网络后重试。', 'warning'),
            'off': ('测试已取消', '请重新发送测试通知。', 'muted'),
        }
        channels = store.activity.channels()
        for channel in channels:
            label, message, tone = states[channel['test_status']]
            channel.update(test_label=label, test_message=message, test_tone=tone,
                           test_time=display_time(channel['test_created'], app.config['DEFAULT_TIMEZONE']) if channel['test_created'] else '')
        return channels

    @app.get('/notifications')
    def notifications():
        items = store.activity.inbox()
        for item in items:
            item['time'] = display_time(item['created'], app.config['DEFAULT_TIMEZONE'])
        channels = notification_channels()
        return render_template('notifications.html', items=items, channels=channels,
                               channel_count=sum(c['enabled'] for c in channels))

    @app.get('/notifications/channels/status')
    def notifications_status():
        fields = ('provider', 'enabled', 'test_id', 'test_status', 'test_label', 'test_message', 'test_tone', 'test_time')
        return {'channels': [{key: channel[key] for key in fields} for channel in notification_channels()]}

    @app.post('/notifications/channels/<provider>')
    def notifications_channel(provider):
        try:
            store.activity.set_channel(provider, request.form, remove=request.form.get('remove') == '1')
            flash('通知渠道已关闭。' if request.form.get('remove') == '1' else '通知配置已保存。可以发送测试通知。', 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
        return redirect(url_for('notifications'))

    @app.post('/notifications/channels/<provider>/test')
    def notifications_test(provider):
        try:
            store.activity.queue_test(provider)
            flash('测试已加入推送队列，页面会自动更新结果，请到接收端确认消息。', 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
        return redirect(url_for('notifications'))

    @app.post('/notifications/read')
    def notifications_read():
        store.activity.mark_seen(request.form.get('through', 0, type=int))
        return redirect(url_for('notifications'))

    @app.post('/notifications/webhook')
    def notifications_webhook():
        value = request.form.get('webhook', '').strip()
        try:
            if request.form.get('remove') == '1' or value:
                store.activity.set_webhook(None if request.form.get('remove') == '1' else value)
            flash('通知设置已保存。', 'success')
        except ValueError as exc:
            flash(str(exc), 'error')
        return redirect(url_for('notifications'))

    @app.get('/runs/<int:run_id>/screenshot')
    def run_screenshot(run_id):
        raw = store.activity.image(run_id)
        if raw is None:
            abort(404)
        return app.response_class(raw, mimetype='image/jpeg')

    @app.post('/tasks/<int:task_id>/rule-templates')
    def save_rule_template(task_id):
        try:
            key = store.rules.save(request.form.get('name', ''), store.spec(required_task(task_id)))
            return {'id': key, 'url': url_for('rule_template', key=key)}, 201
        except ValueError as exc:
            return {'error': str(exc)}, 400

    @app.route('/rule-templates/<int:key>', methods=['GET', 'POST'])
    def rule_template(key):
        rules = store.rules.get(key)
        if rules is None:
            abort(404)
        if request.method == 'POST':
            store.rules.remove(key)
            return {'removed': True}
        return {'rules': rules}

    @app.get("/system/update/status")
    def system_update_status():
        return update_client.call("status", directory=app.config["UPDATE_DIR"])

    @app.post("/system/update/check")
    def system_update_check():
        return update_client.call("check", directory=app.config["UPDATE_DIR"])

    @app.post("/system/update/apply")
    def system_update_apply():
        result = update_client.call("apply", request.form.get("revision", ""), app.config["UPDATE_DIR"])
        return result, 400 if result.get("error") or not result.get("supported") else 202

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("authenticated"):
            return redirect(url_for("index"))
        error = None
        if request.method == "POST":
            ip = request.remote_addr or "unknown"
            now = time.monotonic()
            with attempt_lock:
                for old_ip in list(attempts):
                    attempts[old_ip] = [t for t in attempts[old_ip] if t > now - 300]
                    if not attempts[old_ip]:
                        del attempts[old_ip]
                blocked = len(attempts.get(ip, [])) >= 5
                # Count before password verification so parallel attempts cannot bypass the limit.
                if not blocked:
                    if len(attempts) >= 10000 and ip not in attempts:
                        blocked = True
                    else:
                        attempts.setdefault(ip, []).append(now)
            supplied = request.form.get("password", "")
            if blocked:
                error = "尝试次数过多，请在 5 分钟后重试。"
            else:
                auth = store.admin_auth()
                if len(supplied) <= 256 and check_password_hash(auth["password_hash"], supplied):
                    with attempt_lock:
                        attempts.pop(ip, None)
                    session.clear()
                    session["authenticated"] = True
                    session["auth_version"] = auth["version"]
                    session.permanent = True
                    return redirect(url_for("index"))
                error = "登录密码不正确。"
        return render_template("login.html", error=error), 429 if error and "5 分钟" in error else 200

    @app.route("/settings/password", methods=["GET", "POST"])
    def change_password():
        error = None
        status = 200
        if request.method == "POST":
            current = request.form.get("current_password", "")
            new = request.form.get("new_password", "")
            confirmation = request.form.get("confirm_password", "")
            auth = store.admin_auth()
            now = time.monotonic()
            # Bound current-password guesses, including across authenticated sessions.
            with attempt_lock:
                recent = [t for t in attempts.get("password-change", []) if t > now - 300]
                blocked = len(recent) >= 5
                if not blocked:
                    recent.append(now)
                attempts["password-change"] = recent
            if blocked:
                error, status = "尝试次数过多，请在 5 分钟后重试。", 429
            elif len(current) > 256 or not check_password_hash(auth["password_hash"], current):
                error = "当前密码不正确。"
            elif not 12 <= len(new) <= 256:
                error = "新密码需为 12 至 256 字符。"
            elif new != confirmation:
                error = "两次输入的新密码不一致。"
            elif hmac.compare_digest(current.encode(), new.encode()):
                error = "新密码不能与当前密码相同。"
            elif not store.change_admin_password(auth["version"], generate_password_hash(new), secrets.token_urlsafe(32)):
                session.clear()
                return redirect(url_for("login"))
            else:
                with attempt_lock:
                    attempts.pop("password-change", None)
                account_login.cancel_all()
                session_pairings.discard_all()
                session.clear()
                flash("密码已修改，所有设备已退出。请使用新密码重新登录。", "success")
                return redirect(url_for("login"))
            if status == 200:
                status = 400
        return render_template("password.html", error=error), status

    @app.post("/logout")
    def logout():
        account_login.cancel_owner(session.get("login_owner"))
        session_pairings.discard_owner(session.get("login_owner"))
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def index():
        tasks = store.list_tasks()
        latest = store.latest_runs()
        balances = store.account_balances()
        for task in tasks:
            spec = store.spec(task)
            engine = spec.get("engine", "http")
            site = SITES.get(spec.get("site_id"), {})
            parsed = urlsplit(spec.get("url") or spec.get("start_url") or site.get("start_url", ""))
            # Query parameters may contain tokens; keep them off the dashboard.
            task["url"] = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
            task["method"] = '接口 · Sub2API' if uses_api(spec) else spec.get("method", "网页" if engine == "browser" else "站点")
            task["engine"] = engine
            task["site_name"] = site.get("name", "HTTP")
            task["edit_endpoint"] = "task_edit" if engine == "http" else "site_edit"
            task["next_run_display"] = display_time(task["next_run_at"], task["timezone"])
            task["last_run"] = latest.get(task["id"])
            task['balance_url'] = url_for('task_balance', task_id=task['id']) if uses_api(spec) else None
            observation = balances.get(task['id'])
            last = task['last_run']
            task['balance_reading'] = (observation if observation and (not last or last.get('balance_after') is None or
                observation['observed_at'] >= (last.get('finished_at') or '')) else None)
            task["verified"] = store.verification(task["id"])["ready"] if engine != "http" else False
            status = task["last_run"]["status"] if task["last_run"] else None
            in_progress = status in {"queued", "running"}
            task["attention"] = not in_progress and (status in {
                "needs_login", "needs_verification", "unsupported", "failed", "interrupted"
            } or (engine != "http" and not task["verified"]))
            if status in {"needs_login", "needs_verification"}:
                task["attention_hint"] = (
                    "登录状态已失效，更新账号会话后重新验证。" if status == "needs_login"
                    else "先在网站完成验证并更新会话，再重新验证签到。"
                )
                task["attention_label"] = "重新连接账号"
                task["attention_url"] = url_for("site_edit", task_id=task["id"])
            elif status == "unsupported":
                task["attention_hint"] = "当前执行方式或运行环境不支持此任务，请查看记录中的具体说明。"
                task["attention_label"] = "查看执行记录"
                task["attention_url"] = "#logs-title"
            elif status in {"failed", "interrupted"}:
                task["attention_hint"] = "先查看最近记录中的原因，确认网站状态后再重试。"
                task["attention_label"] = "查看执行记录"
                task["attention_url"] = "#logs-title"
            elif engine != "http" and not task["verified"]:
                task["attention_hint"] = "账号或签到规则还未验证；先验证一次，再开启每日计划。"
                task["attention_label"] = "继续验证"
                task["attention_url"] = url_for("site_verify", task_id=task["id"])
            if task["last_run"]:
                run = task["last_run"]
                run["started_display"] = display_time(run["started_at"] or run["queued_at"], task["timezone"])
                run["ok"] = run["status"] in ("success", "already_done")
        tasks.sort(key=lambda task: not task["attention"])
        logs = store.recent_runs(50)
        for run in logs:
            run["started_display"] = display_time(run["started_at"] or run["queued_at"], app.config["DEFAULT_TIMEZONE"])
        stats = {"total": len(tasks), "enabled": sum(bool(t["enabled"]) for t in tasks),
                 "success": sum(r["status"] in ("success", "already_done") for r in latest.values()),
                 "failed": sum(r["status"] in ("failed", "interrupted", "needs_login", "needs_verification", "unsupported") for r in latest.values()),
                 "attention": sum(bool(task["attention"]) for task in tasks)}
        return render_template("index.html", tasks=tasks, logs=logs, stats=stats, log_timezone=app.config["DEFAULT_TIMEZONE"])

    @app.get("/dashboard-status")
    def dashboard_status():
        latest = store.latest_runs()
        return {"runs": {
            str(task_id): {"id": run["id"], "status": run["status"]}
            for task_id, run in latest.items()
        }}

    def required_task(task_id):
        task = store.get_task(task_id)
        if task is None:
            abort(404, description="任务不存在。")
        return task

    @app.post('/tasks/<int:task_id>/balance')
    def task_balance(task_id):
        task = required_task(task_id)
        spec = store.spec(task)
        if not uses_api(spec):
            abort(400, description='此任务未使用支持只读余额的接口模板。')
        if not probe_slot.acquire(blocking=False):
            flash('已有账号检查正在执行，请稍后再试。', 'error')
            return redirect(url_for('index'))
        try:
            from .browser_runner import run_browser
            result = run_browser(spec, allow_private=app.config['ALLOW_PRIVATE_TARGETS'], read_balance=True)
            saved = store.save_account_balance(task, result)
            flash(result['message'] if saved or not result.get('ok') else '网站未返回余额，或账号设置已变化。未重复签到。',
                  'success' if saved else 'error')
        finally:
            probe_slot.release()
        return redirect(url_for('index'))

    def task_form(task_id=None):
        task = required_task(task_id) if task_id is not None else {}
        original = store.spec(task) if task else {}
        if original.get("engine", "http") != "http":
            return redirect(url_for("site_edit", task_id=task_id), code=303)
        form = {"name": task.get("name", ""), "url": original.get("url", ""),
                "method": original.get("method", "POST"), "headers": "", "body": "",
                "success_type": original.get("success_type", "json"),
                "success_path": original.get("success_path", ""),
                "success_value": original.get("success_value", ""),
                "daily_time": task.get("daily_time", "08:00"),
                "timezone": task.get("timezone", app.config["DEFAULT_TIMEZONE"]),
                "enabled": bool(task.get("enabled", True))}
        error = None
        if request.method == "POST":
            for name in form:
                form[name] = request.form.get(name, "")
            form["enabled"] = request.form.get("enabled") in ("on", "true", "1")
            try:
                form["name"] = form["name"].strip()
                if not 1 <= len(form["name"]) <= 80 or any(ord(c) < 32 for c in form["name"]):
                    raise ValueError("任务名称需为 1 至 80 字符。")
                validate_schedule(form["daily_time"], form["timezone"])
                clear = request.form.get("clear_credentials") in ("on", "true", "1")
                if clear:
                    headers, body = {}, ""
                else:
                    headers = json.loads(form["headers"]) if form["headers"].strip() else original.get("headers", {})
                    body = form["body"] if form["body"] else original.get("body", "")
                spec = validate_request({"url": form["url"].strip(), "method": form["method"], "headers": headers, "body": body,
                                         "success_type": form["success_type"], "success_path": form["success_path"].strip(),
                                         "success_value": form["success_value"]}, allow_private=app.config["ALLOW_PRIVATE_TARGETS"])
                store.save_task(form, spec, task_id)
                flash("任务已保存。可先点击「立即执行」验证配置。", "success")
                return redirect(url_for("index"))
            except json.JSONDecodeError:
                error = "请求头必须为 JSON 对象，例如 {\"Cookie\": \"你的 Cookie\"}。"
            except (ValueError, TypeError) as exc:
                error = str(exc) if isinstance(exc, ValueError) else "任务配置格式不正确。"
            # Never echo submitted secrets back into an error page.
            form["headers"] = ""
            form["body"] = ""
        return render_template("form.html", task=task, editing=bool(task), form=form, error=error,
                               has_credentials=bool(original.get("headers") or original.get("body"))), 400 if error else 200

    @app.route("/tasks/new", methods=["GET", "POST"])
    def task_new():
        return task_form()

    @app.route("/tasks/<int:task_id>/edit", methods=["GET", "POST"])
    def task_edit(task_id):
        return task_form(task_id)

    @app.get("/sites")
    def site_catalog():
        return render_template("site_catalog.html", sites=CATALOG_SITES, flow_step=1)

    @app.post("/sites/quick-add")
    def site_quick_add():
        raw_url = request.form.get("website_url", "")
        display_name = request.form.get("website_name", "").strip()
        try:
            start_url, hostname = normalize_quick_site_url(raw_url)
            if len(display_name) > 60 or any(ord(char) < 32 for char in display_name):
                raise ValueError("网站名称最多 60 个字符。")
        except ValueError as exc:
            return render_template("site_catalog.html", sites=CATALOG_SITES, flow_step=1,
                                   error=str(exc), quick_url="", quick_name=display_name), 400

        candidates = []
        for item in CATALOG_SITES:
            site_url = item.get("start_url", "")
            site_host = urlsplit(site_url).hostname if site_url else None
            hosts = set(item.get("allowed_hosts", []))
            if site_host:
                hosts.add(site_host)
            hosts.update(host[4:] for host in tuple(hosts) if host.startswith("www."))
            if any(hostname == host or hostname.endswith("." + host) for host in hosts):
                candidates.append(item)
        matched = max(candidates, key=lambda item: len(item.get("start_url", "")), default=None)
        site = matched if matched and matched.get("engine") != "info" else SITES["custom"]
        label = display_name or (matched.get("name") if matched else hostname)
        prefill = {"name": label + " · 主账号"}
        notice = None
        if site["engine"] == "browser":
            prefill.update({
                "start_url": start_url,
                "allowed_hosts": hostname,
                "login_url": f"https://{hostname}/",
                "connection_method": "session",
            })
        if matched and matched.get("engine") == "info":
            notice = f"目录中已找到 {matched['name']}，但目前没有确认可自动执行的独立签到。请先确认它确实有签到操作，再继续自定义设置。"
        return site_form(site["id"], prefill=prefill, process_post=False, quick_notice=notice)

    def login_owner():
        if "login_owner" not in session:
            session["login_owner"] = secrets.token_urlsafe(32)
        return session["login_owner"]

    @app.get("/downloads/signin-session-exporter.zip")
    def browser_extension_download():
        bundle_path = os.path.abspath(os.path.join(app.root_path, os.pardir, "signin-session-exporter.zip"))
        if not os.path.isfile(bundle_path):
            abort(404)
        return send_file(bundle_path, mimetype="application/zip", as_attachment=True,
                         download_name="signin-session-exporter.zip", max_age=0)

    @app.get("/connection-help")
    def connection_help():
        return render_template("connection_help.html")

    @app.post("/browser-session-pairings")
    def browser_session_pairing_start():
        try:
            allowed_hosts = [host.strip() for host in request.form.get("allowed_hosts", "").splitlines()
                             if host.strip()]
            task_id = request.form.get('task_id', '')
            task = required_task(int(task_id)) if task_id else None
            pairing = session_pairings.create(login_owner(), request.form.get("start_url", ""), allowed_hosts)
            pairing.update(mode='form', start_url=request.form.get('start_url', ''))
            if task_id:
                pairing.update(task_id=task['id'], task_name=task['name'], expected_account=bound_account(store.spec(task)))
            return pairing
        except ValueError as exc:
            return {"error": str(exc)}, 400

    @app.post("/sites/auto-add")
    def site_auto_add_start():
        try:
            pairing = session_pairings.create_discovery(login_owner())
            pairing['mode'] = 'discovery'
            return pairing
        except ValueError as exc:
            return {"error": str(exc)}, 400

    @app.get("/browser-session-pairings/<pairing_id>")
    def browser_session_pairing_status(pairing_id):
        result = session_pairings.status(pairing_id, login_owner())
        if result.get("task_id") and not result.get('review_required'):
            result["verify_url"] = url_for("site_verify", task_id=result["task_id"])
        return result

    @app.post('/tasks/<int:task_id>/repair-connection')
    def repair_connection_start(task_id):
        task, site = website_task(task_id)
        spec = store.spec(task)
        if spec.get('engine') != 'browser':
            abort(404)
        active = store.verification(task_id)['run']
        if active and active['status'] in ('queued', 'running'):
            return {'error': '此任务正在执行，请等待结束后修复。'}, 409
        try:
            pairing = session_pairings.create_repair(login_owner(), task, spec)
        except ValueError as exc:
            return {'error': str(exc)}, 400
        pairing.update(mode='repair', start_url=site['start_url'], task_id=task_id, task_name=task['name'],
                       expected_account=bound_account(spec))
        return pairing

    @app.post("/api/browser-session-pairings/complete")
    def browser_session_pairing_complete():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return {"error": "连接数据无效，请重新创建连接码。"}, 400
        try:
            result = session_pairings.complete(payload.get("code"), payload.get("page_url"),
                                               payload.get("storage_state"), payload.get("hints"),
                                               payload.get("page_title"))
            pairing_id = payload["code"].split(".", 1)[0]
            repair = session_pairings.claim_repair(pairing_id, payload['code'])
            if repair:
                try:
                    snapshot = store.get_task(repair['task_id'])
                    if not snapshot or snapshot['config_revision'] != repair['revision']:
                        raise ValueError('任务已更改或删除，请重新发起修复。')
                    original = store.spec(snapshot)
                    if not bound_account(original):
                        outcome = {'task_id': snapshot['id'], 'review_required': True,
                                   'review_url': url_for('repair_connection_review', task_id=snapshot['id'], pairing=pairing_id)}
                    else:
                        from .browser_runner import run_browser
                        candidate = validate_spec(repair_candidate(original, repair['state']),
                                                  allow_private=app.config['ALLOW_PRIVATE_TARGETS'])
                        if not probe_slot.acquire(blocking=False):
                            raise ValueError('已有账号核对正在进行，请稍后重新修复。')
                        try:
                            checked = run_browser(candidate, allow_private=app.config['ALLOW_PRIVATE_TARGETS'], probe=True)
                        finally:
                            probe_slot.release()
                        if not checked.get('ok'):
                            raise ValueError('官网确认新登录属于其他账号，原任务没有更改。请切回原账号，或另建任务。'
                                             if checked.get('reason') == 'identity' else
                                             '官网未能确认原账号的登录，请登录正确账号后重新修复；原任务没有更改。')
                        if session_pairings.repair_result(pairing_id, payload['code']) is None:
                            raise ValueError('连接请求已失效，请重新发起修复。')
                        queued = store.repair_session(snapshot, candidate['storage_state'])
                        outcome = {'task_id': snapshot['id'], 'task_updated': True, 'verification_queued': queued}
                except ValueError as exc:
                    outcome = {'error': str(exc)}
                except Exception:
                    outcome = {'error': '账号修复未完成，请返回原任务核对后重试。'}
                session_pairings.finish_repair(pairing_id, payload['code'], outcome)
            repaired = session_pairings.repair_result(pairing_id, payload['code'])
            if repair and repaired is None:
                return {'error': '连接请求已失效，请返回原任务查看结果后重新发起。'}, 400
            if repaired is not None:
                if repaired.get('task_updated'):
                    repaired['verify_url'] = url_for('site_verify', task_id=repaired['task_id'])
                result.update(repaired)
                return result, 400 if repaired.get('error') else 202 if repaired.get('status') == 'processing' else 201
            discovery = session_pairings.claim_discovery(pairing_id, payload["code"])
            if discovery:
                try:
                    hints = discovery["hints"]
                    button_text = (hints.get("button_texts") or [""])[0]
                    steps = ([{"action": "click",
                               "selector": "button:has-text(" + json.dumps(button_text, ensure_ascii=False) + ")",
                               "timeout_ms": 10000}] if button_text else [])
                    cookie_domains = {
                        cookie["domain"].lstrip(".")
                        for cookie in discovery["state"]["cookies"]
                    }
                    allowed_hosts = [discovery["host"]]
                    for host in hints.get("resource_hosts", []):
                        if (any(host == domain or host.endswith("." + domain)
                                for domain in cookie_domains) and host not in allowed_hosts):
                            allowed_hosts.append(host)
                        if len(allowed_hosts) == 30:
                            break
                    title = discovery["page_title"]
                    name = ((title[:60] + " · 签到") if title else discovery["host"] + " · 签到")[:80]
                    spec = validate_spec({
                        "engine": "browser", "site_id": "custom",
                        "start_url": discovery["start_url"],
                        "allowed_hosts": allowed_hosts,
                        "storage_state": discovery["state"], "steps": steps,
                        "success_text": (hints.get("success_texts") or [""])[0],
                        "already_done_text": (hints.get("already_done_texts") or [""])[0],
                        "auto_success": True,
                    }, allow_private=app.config["ALLOW_PRIVATE_TARGETS"])
                    task_id = store.save_task({
                        "name": name, "daily_time": "08:00",
                        "timezone": app.config["DEFAULT_TIMEZONE"], "enabled": False,
                    }, spec)
                    session_pairings.finish_discovery(pairing_id, payload["code"], task_id=task_id)
                except (ValueError, TypeError) as exc:
                    session_pairings.finish_discovery(pairing_id, payload["code"], error=str(exc))
                except Exception:
                    session_pairings.finish_discovery(
                        pairing_id, payload["code"], error="自动创建任务失败，请检查签到助手服务后重试。")
            discovery_result = session_pairings.discovery_result(pairing_id, payload["code"])
            if discovery_result and discovery_result.get("task_id"):
                result.update({"task_created": True, "task_id": discovery_result["task_id"]})
            elif discovery_result and discovery_result.get("error"):
                result.update({"task_created": False, "error": discovery_result["error"]})
            return result, 201
        except ValueError as exc:
            return {"error": str(exc)}, 400

    def xingchi_form(task_id=None):
        task = required_task(task_id) if task_id is not None else {}
        original = store.spec(task) if task else {}
        if task and (original.get("engine") != "browser"
                     or original.get("start_url") != SITES["xingchi"]["start_url"]):
            abort(404)
        form = {"name": task.get("name", "星驰 API · 主账号")}
        error = None
        if request.method == "POST":
            form["name"] = request.form.get("name", "").strip()
            try:
                if not 1 <= len(form["name"]) <= 80 or any(ord(c) < 32 for c in form["name"]):
                    raise LoginError("任务名称需为 1 至 80 字符。")
                if request.form.get("keep_session") == "1" and task:
                    store.save_task({**task, "name": form["name"]}, original, task_id)
                    return redirect(url_for("site_verify", task_id=task_id))
                email, password = credentials(request.form.get("email", "").strip(), request.form.get("website_password", ""))
                key = account_login.start(login_owner(), form["name"], email, password,
                                          task_id, task.get("config_revision"))
                return redirect(url_for("account_login_page", login_id=key))
            except LoginError as exc:
                error = str(exc)
            except (ValueError, OSError):
                # Fixed error messages only; browser/OS details may include credentials.
                error = "无法连接账号。请检查邮箱和密码；若已有登录窗口，请先完成或取消。浏览器启动失败时请检查服务器环境。"
        pending_login = account_login.pending(login_owner())
        return render_template("account_login_new.html", site=SITES["xingchi"], form=form,
                               task=task, editing=bool(task), error=error, flow_step=2,
                               pending_login=pending_login), 400 if error else 200

    @app.route("/tasks/<int:task_id>/account-login", methods=["GET", "POST"])
    def task_account_login(task_id):
        return xingchi_form(task_id)

    @app.get("/account-logins/<login_id>")
    def account_login_page(login_id):
        try:
            item = account_login.get(login_id, login_owner())
        except LoginError:
            abort(404)
        return render_template("account_login.html", login_id=login_id, name=item.name,
                               site=SITES[getattr(item, "spec", None)["site_id"]] if getattr(item, "spec", None) else SITES["xingchi"],
                               generic=bool(getattr(item, "spec", None)), flow_step=2)

    @app.get("/account-logins/<login_id>/frame")
    def account_login_frame(login_id):
        try:
            return account_login.get(login_id, login_owner()).send({"action": "frame"})
        except LoginError as exc:
            return {"error": str(exc)}, 400

    @app.post("/account-logins/<login_id>/action")
    def account_login_action(login_id):
        try:
            action = request.form.get("action")
            if action not in {"click", "type", "key", "scroll"}:
                raise LoginError("不支持的登录操作。")
            command = {"action": action, "revision": int(request.form.get("revision", "-1"))}
            if action == "click":
                command.update(x=float(request.form.get("x", "-1")), y=float(request.form.get("y", "-1")))
            for key in ("text", "key", "direction"):
                if key in request.form:
                    command[key] = request.form[key]
            return account_login.get(login_id, login_owner()).send(command)
        except (LoginError, ValueError) as exc:
            return {"error": str(exc) if isinstance(exc, LoginError) else "登录参数无效。"}, 400

    @app.post("/account-logins/<login_id>/save")
    def account_login_save(login_id):
        try:
            with account_login.lock:
                item = account_login.get(login_id, login_owner())
                with item.lock:
                    task = required_task(item.task_id) if item.task_id is not None else {}
                    if task and task["config_revision"] != item.revision:
                        raise LoginError("任务已修改，请取消此窗口并重新连接账号。")
                    base_spec = getattr(item, "spec", None)
                    if base_spec and request.form.get("confirmed") != "1":
                        raise LoginError("请先在登录画面确认网站已登录。")
                    result = item.send({"action": "finish"})
                    spec = validate_spec({**base_spec, "storage_state": result["state"]} if base_spec else xingchi_spec(result["state"]))
                    fields = {"name": item.name, "enabled": False,
                              "daily_time": task.get("daily_time", "08:00"),
                              "timezone": task.get("timezone", app.config["DEFAULT_TIMEZONE"])}
                    saved_id = store.save_task(fields, spec, item.task_id,
                                               expected_revision=item.revision)
                    account_login.cancel(login_id, login_owner())
            flash("登录会话已加密保存。下一步验证签到，成功后设置每日执行。", "success")
            return redirect(url_for("site_verify", task_id=saved_id))
        except (ValueError, KeyError):
            flash("账号尚未登录、窗口已过期或任务已更改，请检查登录画面或重新连接。", "error")
            return redirect(url_for("account_login_page", login_id=login_id))

    @app.post("/account-logins/release")
    def account_login_release():
        # Explicit admin action; release exactly the window displayed by the
        # form so a stale tab cannot cancel a newly opened login window.
        account_login.release(request.form.get("login_id", ""))
        flash("占用的登录窗口已关闭。已保存的任务和账号会话不受影响，请重新连接。", "success")
        task_id = request.form.get("task_id", type=int)
        if task_id is not None and store.get_task(task_id):
            return redirect(url_for("site_edit", task_id=task_id))
        return redirect(url_for("site_new", site_id="custom"))

    @app.post("/account-logins/<login_id>/cancel")
    def account_login_cancel(login_id):
        site_id = "custom"
        task_id = None
        try:
            item = account_login.get(login_id, login_owner())
            site_id = item.spec["site_id"] if getattr(item, "spec", None) else "xingchi"
            task_id = item.task_id
            account_login.cancel(login_id, login_owner())
        except LoginError:
            pass
        if task_id is not None and store.get_task(task_id):
            return redirect(url_for("site_edit", task_id=task_id))
        return redirect(url_for("site_new", site_id=site_id))

    def site_form(site_id, task_id=None, prefill=None, process_post=True, quick_notice=None):
        if site_id == "xingchi":
            return xingchi_form(task_id)
        site = SITES.get(site_id)
        if site is None or site.get("engine") == "info":
            abort(404)
        task = required_task(task_id) if task_id is not None else {}
        original = store.spec(task) if task else {}
        engine = site["engine"]
        platform = bool(site.get("platform"))
        credential_fields = site.get("fields", [])
        form = {"name": task.get("name", site["name"] + " · 主账号"),
                "cookie": "", "start_url": original.get("start_url", site.get("start_url", "")),
                "allowed_hosts": "\n".join(original.get("allowed_hosts", site.get("allowed_hosts", []))),
                "button_text": "",
                "steps": json.dumps(original.get("steps", []), ensure_ascii=False, indent=2),
                "success_text": original.get("success_text", ""),
                "already_done_text": original.get("already_done_text", ""),
                "auto_success": bool(original.get("auto_success", not task)),
                'checkin_template': original.get('checkin_template', 'auto'),
                'authenticated_selector': original.get('authenticated_selector', ''),
                'balance_selector': original.get('balance_selector', ''), 'reward_selector': original.get('reward_selector', ''),
                'failure_screenshot': original.get('failure_screenshot', False),
                "login_selector": original.get("login_selector", ""),
                "verification_selector": original.get("verification_selector", ""),
                "storage_state": "",
                "browser_pairing_id": "",
                "browser_cookie": "",
                "browser_token": "",
                "login_url": original.get("browser_login", {}).get("url", ""),
                "token_storage_key": original.get("token_login", {}).get("storage_key", ""),
                "connection_method": ("password" if original.get("browser_login") else "token" if original.get("token_login") else
                                      "session" if original.get("storage_state", {}).get("origins") else "session" if not task else "cookie"),
                "daily_time": task.get("daily_time", "08:00"),
                "timezone": task.get("timezone", app.config["DEFAULT_TIMEZONE"]),
                # New website rules need a deliberate manual validation before scheduling.
                "enabled": bool(task.get("enabled", False))}
        if prefill and not task:
            for name, value in prefill.items():
                if name in form and isinstance(value, str):
                    form[name] = value
        if engine == 'browser':
            for name, value in known_metric_defaults(form['start_url']).items():
                if name in form and not form.get(name):
                    form[name] = value
        if platform:
            for item in credential_fields:
                form[item["key"]] = "" if item["secret"] else original.get(item["key"], "")
        if original.get("steps"):
            first = original["steps"][0]
            selector = first.get("selector", "") if isinstance(first, dict) else ""
            if first.get("action") == "click" and selector.startswith("button:has-text("):
                try:
                    form["button_text"] = json.loads(selector[len("button:has-text("):-1])
                except (json.JSONDecodeError, TypeError):
                    pass
        error = None
        if request.method == "POST" and process_post:
            for name in form:
                form[name] = request.form.get(name, "")
            form['checkin_template'] = request.form.get('checkin_template', original.get('checkin_template', 'auto'))
            form['failure_screenshot'] = request.form.get('failure_screenshot') == 'on'
            # Scheduling is a separate step after a successful verification.
            form["enabled"] = bool(task.get("enabled", False))
            form["daily_time"] = request.form.get("daily_time", task.get("daily_time", "08:00"))
            form["timezone"] = request.form.get("timezone", task.get("timezone", app.config["DEFAULT_TIMEZONE"]))
            pairing_id = ''
            try:
                form["name"] = form["name"].strip()
                if not 1 <= len(form["name"]) <= 80 or any(ord(c) < 32 for c in form["name"]):
                    raise ValueError("任务名称需为 1 至 80 字符。")
                validate_schedule(form["daily_time"], form["timezone"])
                clear = request.form.get("clear_session") in ("1", "true", "on")
                if clear:
                    form["enabled"] = False
                if platform:
                    if not task:
                        form["enabled"] = False
                    spec = {"engine": "site", "site_id": site_id}
                    for item in credential_fields:
                        key = item["key"]
                        if clear and item["secret"]:
                            spec[key] = ""
                        elif item["secret"]:
                            spec[key] = form[key] or original.get(key, "")
                        else:
                            spec[key] = form[key]
                    if not clear and any(not spec.get(item["key"]) for item in credential_fields):
                        raise ValueError("请填写此平台所需的全部登录凭据和连接信息。")
                elif engine == "site":
                    cookie = "" if clear else form["cookie"] or original.get("cookie", "")
                    spec = {"engine": "site", "site_id": site_id, "cookie": cookie}
                else:
                    start_url = form["start_url"].strip()
                    allowed_hosts = [h.strip() for h in form["allowed_hosts"].splitlines() if h.strip()]
                    if not allowed_hosts:
                        hostname = urlsplit(start_url).hostname
                        if hostname:
                            allowed_hosts = [hostname]
                    button_text = form["button_text"].strip()
                    steps = ([{"action": "click",
                               "selector": "button:has-text(" + json.dumps(button_text, ensure_ascii=False) + ")",
                               "timeout_ms": 10000}] if button_text else json.loads(form["steps"] or "[]"))
                    if not steps and not uses_api({'engine': 'browser', 'start_url': start_url, 'checkin_template': form['checkin_template']}):
                        raise ValueError("请填写签到按钮文字，或在高级设置中填写页面步骤。")
                    upload = request.files.get("storage_state_file")
                    supplied_cookie = form["browser_cookie"].strip()
                    supplied_token = form["browser_token"].strip()
                    pairing_id = form["browser_pairing_id"].strip()
                    supplied_file = bool(upload and upload.filename)
                    supplied_text = bool(form["storage_state"].strip())
                    supplied_pairing = bool(pairing_id)
                    if sum((bool(supplied_cookie), bool(supplied_token), supplied_file,
                            supplied_text, supplied_pairing)) > 1:
                        raise ValueError("Cookie、Token、会话文件和会话文本请只填写一项。")
                    if clear and any((supplied_cookie, supplied_token, supplied_file, supplied_text, supplied_pairing)):
                        raise ValueError("清空登录会话时，请勿同时连接或导入新的登录状态。")
                    method = form["connection_method"]
                    if method and method not in ("password", "cookie", "token", "session"):
                        raise ValueError("请选择有效的账号连接方式。")
                    if supplied_pairing:
                        method = "session"
                        form["connection_method"] = method
                    supplied_method = ("cookie" if supplied_cookie else "token" if supplied_token else
                                       "session" if supplied_file or supplied_text or supplied_pairing else "")
                    username = request.form.get("website_username", "").strip()
                    password = request.form.get("website_password", "")
                    if method == "password" and (username or password):
                        if supplied_method or clear:
                            raise ValueError("账号密码登录时，请勿同时提供其他凭据或清空会话。")
                        website_credentials(username, password)
                        supplied_method = "password"
                    elif method != "password" and (username or password):
                        raise ValueError("登录凭据与所选连接方式不一致。")
                    if method and supplied_method and method != supplied_method:
                        raise ValueError("登录凭据与所选连接方式不一致，请只填写所选方式。")
                    original_method = ("password" if original.get("browser_login") else "token" if original.get("token_login") else
                                       "session" if original.get("storage_state", {}).get("origins") else "cookie")
                    if task and not clear and not supplied_method and method and method != original_method:
                        raise ValueError("切换连接方式时，请填写新的登录凭据。")
                    if (task and original.get("token_login") and not clear and not supplied_method
                            and form["token_storage_key"].strip()
                            and form["token_storage_key"].strip() != original["token_login"]["storage_key"]):
                        raise ValueError("更改 Token 存储字段时，请重新粘贴登录 Token。")
                    form["connection_method"] = method or supplied_method or original_method
                    if method == "password" and not clear and not supplied_method and not task:
                        raise ValueError("请填写网站账号和密码。")
                    if (method == "password" and not clear and not supplied_method and task
                            and form["login_url"].strip() != original.get("browser_login", {}).get("url")):
                        raise ValueError("更改登录页后，请重新输入账号和密码连接。")
                    token_login = None
                    if clear:
                        state = {"cookies": [], "origins": []}
                    elif supplied_method == "password":
                        state = {"cookies": [], "origins": []}
                    elif supplied_token:
                        from .browser_auth import token_storage_state
                        state, token_login = token_storage_state(supplied_token, start_url, form["token_storage_key"])
                    elif supplied_cookie:
                        from .browser_runner import cookie_storage_state
                        state = cookie_storage_state(supplied_cookie, start_url)
                    elif pairing_id:
                        state = session_pairings.get_session(pairing_id, login_owner(), start_url, task_id=task_id, revision=task.get('config_revision'))
                        if state is None:
                            raise ValueError("浏览器连接已过期或网站地址已更改，请重新连接当前网站。")
                    elif upload and upload.filename:
                        raw = upload.read(512 * 1024 + 1)
                        if len(raw) > 512 * 1024:
                            raise ValueError("会话文件最多为 512 KiB。")
                        state = json.loads(raw.decode("utf-8-sig"))
                    elif form["storage_state"].strip():
                        state = json.loads(form["storage_state"])
                    else:
                        state = original.get("storage_state", {"cookies": [], "origins": []})
                        token_login = original.get("token_login")
                    spec = {"engine": "browser", "site_id": site_id,
                            'checkin_template': form['checkin_template'], 'authenticated_selector': form['authenticated_selector'].strip(),
                            'balance_selector': form['balance_selector'], 'reward_selector': form['reward_selector'],
                            'failure_screenshot': form['failure_screenshot'],
                            "start_url": start_url,
                            "allowed_hosts": allowed_hosts,
                            "steps": steps, "storage_state": state,
                            "success_text": form["success_text"].strip(),
                            "already_done_text": form["already_done_text"].strip(),
                            "auto_success": form["auto_success"] in ("on", "true", "1"),
                            "login_selector": form["login_selector"].strip(),
                            "verification_selector": form["verification_selector"].strip()}
                    if token_login is not None:
                        spec["token_login"] = token_login
                    if form["connection_method"] == "password":
                        spec["browser_login"] = {"url": form["login_url"].strip()}
                spec = validate_spec(spec, allow_private=app.config["ALLOW_PRIVATE_TARGETS"])
                previous_account = bound_account(original) if task else None
                incoming_account = bound_account(spec)
                if (previous_account and not clear and supplied_method
                        and (not incoming_account or previous_account['id'] != incoming_account['id'])
                        and request.form.get('confirm_account_change') != '1'):
                    raise ValueError('新连接的账号与原任务不同，或无法核对身份。请使用原任务登录修复；如确需替换，请勾选更换账号确认后再保存。')
                if pairing_id and session_pairings.status(pairing_id, login_owner()).get('review_required'):
                    raise ValueError('请通过原任务的账号确认页核对并保存修复。')
                if engine == "browser" and supplied_method == "password":
                    key = account_login.start(login_owner(), form["name"], username, password,
                                              task_id, task.get("config_revision"), spec=spec)
                    return redirect(url_for("account_login_page", login_id=key))
                if platform and not clear and any(not spec.get(item["key"]) for item in credential_fields):
                    raise ValueError("请填写此平台所需的全部登录凭据和连接信息。")
                if not task:
                    if platform and clear:
                        raise ValueError("新建平台任务时，请先填写登录凭据。")
                    if engine == "site" and not platform and not spec.get("cookie"):
                        raise ValueError("新建网站任务时，请填写有效的登录 Cookie。")
                    state = spec.get("storage_state", {})
                    if engine == "browser" and not (state.get("cookies") or state.get("origins")):
                        if supplied_cookie or (upload and upload.filename) or form["storage_state"].strip():
                            raise ValueError("新建网站任务时，提供的登录状态需包含允许访问域名的 Cookie 或本地存储。请检查签到页面与允许访问的域名，再重新连接账号。")
                        raise ValueError("新建网站任务时，请先用浏览器扩展连接已登录的网站账号；也可选择备用方式导入 Cookie、Token 或会话文件。")
                if engine == "browser" and pairing_id:
                    paired_state = session_pairings.consume(pairing_id, login_owner(), form["start_url"].strip(), task_id=task_id, revision=task.get('config_revision'))
                    if paired_state is None:
                        raise ValueError("浏览器连接已使用或过期，请重新连接当前网站。")
                    spec["storage_state"] = paired_state
                    spec = validate_spec(spec, allow_private=app.config["ALLOW_PRIVATE_TARGETS"])
                saved_id = store.save_task(form, spec, task_id, expected_revision=task.get('config_revision'))
                flash("账号已保存，下一步验证签到。验证会执行一次真实签到或奖励领取。", "success")
                return redirect(url_for("site_verify", task_id=saved_id))
            except (json.JSONDecodeError, UnicodeError):
                error = "步骤或会话不是有效 JSON。请重新选择会话文件；登录凭据不会在页面中回显。"
            except (OSError, RuntimeError):
                error = "无法打开网站登录窗口，请检查浏览器环境后重试。"
            except (ValueError, TypeError) as exc:
                error = str(exc) if isinstance(exc, ValueError) else "网站配置格式不正确。"
            form["cookie"] = ""
            form["storage_state"] = ""
            form["browser_cookie"] = ""
            form["browser_token"] = ""
            for item in credential_fields:
                if item["secret"]:
                    form[item["key"]] = ""
        saved_state = original.get("storage_state", {})
        has_session = bool(original.get("cookie") or saved_state.get("cookies") or saved_state.get("origins"))
        if platform and original:
            from .platforms import has_platform_session
            has_session = has_platform_session(original)
        pending_login = account_login.pending(login_owner())
        return render_template("platform_form.html" if platform else "site_form.html", site=site, form=form, task=task, editing=bool(task),
                               engine=engine, error=error, has_session=has_session, flow_step=2,
                               rule_choices=store.rules.choices() if engine == 'browser' else [],
                               pending_login=pending_login, quick_notice=quick_notice, expected_account=bound_account(original)), 400 if error else 200

    @app.route("/sites/<site_id>/new", methods=["GET", "POST"])
    def site_new(site_id):
        return site_form(site_id)

    @app.route("/tasks/<int:task_id>/site-edit", methods=["GET", "POST"])
    def site_edit(task_id):
        task = required_task(task_id)
        spec = store.spec(task)
        if spec.get("engine", "http") == "http":
            return redirect(url_for("task_edit", task_id=task_id), code=303)
        return site_form(spec.get("site_id"), task_id)

    def website_task(task_id):
        task = required_task(task_id)
        spec = store.spec(task)
        if spec.get("engine", "http") == "http":
            abort(404)
        site = dict(SITES.get(spec.get("site_id"), {"name": "网站", "start_url": ""}))
        if spec.get("engine") == "browser":
            parsed = urlsplit(spec["start_url"])
            site["start_url"] = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        return task, site

    @app.route('/tasks/<int:task_id>/repair-review', methods=['GET', 'POST'])
    def repair_connection_review(task_id):
        task, site = website_task(task_id)
        spec = store.spec(task)
        if spec.get('engine') != 'browser':
            abort(404)
        pairing_id = request.args.get('pairing', '')
        state = session_pairings.get_session(pairing_id, login_owner(), spec['start_url'],
                                              task_id=task_id, revision=task['config_revision'])
        if state is None or not session_pairings.status(pairing_id, login_owner()).get('review_required'):
            flash('修复请求已失效或任务已更改，请重新发起。', 'warning')
            return redirect(url_for('site_verify', task_id=task_id))
        error = None
        if request.method == 'POST':
            try:
                if request.form.get('confirm_identity_review') != '1':
                    raise ValueError('请先到官网核对当前登录的是原任务账号，再勾选确认。')
                candidate = dict(spec, storage_state=state)
                candidate = validate_spec(candidate, allow_private=app.config['ALLOW_PRIVATE_TARGETS'])
                store.repair_session(task, candidate['storage_state'])
                session_pairings.consume(pairing_id, login_owner(), spec['start_url'],
                                         task_id=task_id, revision=task['config_revision'])
                flash('已按你的确认更新原任务登录，正在进行真实签到验证；原计划保持暂停。', 'success')
                return redirect(url_for('site_verify', task_id=task_id))
            except ValueError as exc:
                error = str(exc)
        return render_template('site_connection_review.html', task=task, site=site, error=error), 400 if error else 200

    @app.route("/tasks/<int:task_id>/verify", methods=["GET", "POST"])
    def site_verify(task_id):
        task, site = website_task(task_id)
        spec = store.spec(task)
        if request.method == "POST":
            accepted = store.enqueue_manual(task_id)
            flash("已开始验证，请稍候。" if accepted else "正在验证，请等待本次结果。", "success" if accepted else "info")
            return redirect(url_for("site_verify", task_id=task_id))
        verification = store.verification(task_id)
        extension_session = (spec.get("engine") == "browser" and not site.get("password_login")
                             and not spec.get("browser_login") and not spec.get("token_login")
                             and bool(spec.get("storage_state", {}).get("origins")))
        return render_template("site_verify.html", task=task, site=site, verification=verification, flow_step=3,
                               extension_session=extension_session,
                               expected_account=bound_account(spec),
                               browser_task=spec.get('engine') == 'browser', api_mode=uses_api(spec),
                               needs_rule=spec.get("engine") == "browser" and not uses_api(spec) and not spec.get("steps"),
                               auto_success=not uses_api(spec) and bool(spec.get("auto_success")))

    @app.post('/tasks/<int:task_id>/check-login')
    def check_login(task_id):
        from .browser_runner import run_browser
        spec = store.spec(required_task(task_id))
        if spec.get('engine') != 'browser':
            abort(404)
        if not probe_slot.acquire(blocking=False):
            flash('已有登录检查正在进行，请稍后再试。', 'info')
        else:
            try:
                result = run_browser(spec, allow_private=app.config['ALLOW_PRIVATE_TARGETS'], probe=True)
                flash(result['message'], 'success' if result['ok'] else 'warning')
            finally:
                probe_slot.release()
        return redirect(url_for('site_verify', task_id=task_id))

    @app.get("/tasks/<int:task_id>/verification-status")
    def site_verification_status(task_id):
        task, _site = website_task(task_id)
        verification = store.verification(task_id)
        run = verification["run"]
        # Poll only metadata. Account credentials and upstream responses stay off the wire.
        return {"revision": task["config_revision"], "run_id": run["id"] if run else None,
                "status": run["status"] if run else "idle", "ready": verification["ready"]}

    @app.route("/tasks/<int:task_id>/schedule", methods=["GET", "POST"])
    def site_schedule(task_id):
        task, site = website_task(task_id)
        if not store.verification(task_id)["ready"]:
            flash("请先完成当前账号和规则的签到验证，再设置每日自动执行。", "warning")
            return redirect(url_for("site_verify", task_id=task_id))
        form = {"daily_time": task["daily_time"], "timezone": task["timezone"]}
        error = None
        if request.method == "POST":
            form = {key: request.form.get(key, "").strip() for key in form}
            try:
                store.enable_schedule(task_id, form["daily_time"], form["timezone"])
                flash("设置完成！每天会按计划自动签到，登录失效或需要人工验证时会提示你处理。", "success")
                return redirect(url_for("index"))
            except ValueError as exc:
                error = str(exc)
        return render_template("site_schedule.html", task=task, site=site, form=form, error=error, flow_step=4), 400 if error else 200

    @app.post("/tasks/<int:task_id>/toggle")
    def task_toggle(task_id):
        task = required_task(task_id)
        try:
            store.toggle_task(task_id)
        except ValueError as exc:
            flash(str(exc), "warning")
            return redirect(url_for("site_verify", task_id=task_id))
        flash("任务已暂停。正在发送的请求会继续完成。" if task["enabled"] else "任务已启用。", "success")
        return redirect(url_for("index"))

    @app.post("/tasks/<int:task_id>/run")
    def task_run(task_id):
        required_task(task_id)
        accepted = store.enqueue_manual(task_id)
        flash("已加入执行队列，稍后刷新查看结果。" if accepted else "任务已在执行或等待中。", "success" if accepted else "info")
        return redirect(url_for("index"))

    @app.post("/tasks/<int:task_id>/delete")
    def task_delete(task_id):
        required_task(task_id)
        store.delete_task(task_id)
        flash("任务已删除。", "success")
        return redirect(url_for("index"))

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def expected_error(exc):
        messages = {400: "请求无效，请刷新页面后重试。", 404: "页面或任务不存在。", 413: "配置过大，提交内容最多为 768 KiB。"}
        return render_template("error.html", message=messages.get(exc.code, "请求失败。"), code=exc.code), exc.code

    return app
