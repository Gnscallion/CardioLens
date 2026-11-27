"""CardioLens Web 版：Flask 应用工厂。

分层：浏览器（Vue SPA）→ WSGI → 本层（会话 / 限流 / 并发门 / 蓝图）
→ src/ 推理引擎与 SQLite。

**推理引擎与界面解耦**是这次从桌面版迁移到 Web 版的基础：`src/` 中的
模型、Grad-CAM、信号处理、训练脚本一行未改，只替换了表现层。
"""
from __future__ import annotations

from flask import Flask, request, session as flask_session, jsonify
import secrets
import hmac
from werkzeug.middleware.proxy_fix import ProxyFix

from . import bootstrap
from .config import load_config
from .session import bind_owner


def create_app(config_object=None) -> Flask:
    app = Flask(__name__, static_folder="static", template_folder="templates")

    config_cls = config_object or load_config()
    if isinstance(config_cls, str):
        config_cls = load_config(config_cls)
    app.config.from_object(config_cls)

    # 测试应用也应能独立访问状态和监控接口；初始化是幂等的，
    # 不影响现有测试在创建 app 前主动设置临时数据库路径的方式。
    if app.config.get('TESTING'):
        from src import db
        db.init_db()

    # 接口直接返回可读中文，而不是 \uXXXX 转义
    app.json.ensure_ascii = False

    # 部署在 nginx 后面时，真实的协议与来源 IP 在 X-Forwarded-* 头里。
    # 不装这个中间件的话，SESSION_COOKIE_SECURE 会因为 Flask 以为请求是
    # http 而出问题，限流按来源 IP 退化时也会把所有人算成同一个 IP。
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    @app.before_request
    def _attach_owner():
        if request.path in {"/api/upload-ecg", "/api/upload-ecg/analyze"}:
            request.max_content_length = app.config["UPLOAD_MAX_CONTENT_LENGTH"]
        elif request.path == "/api/research/ptbxl/metadata/validate":
            # PTB-XL 官方 ptbxl_database.csv 约 6.6 MB，不能受普通接口 5 MB 上限限制。
            request.max_content_length = 50 * 1024 * 1024
        elif request.path == "/api/research/chapman/import":
            request.max_content_length = 500 * 1024 * 1024
        elif request.path.startswith("/api/research/"):
            # 外部逐搏数据含 252/504 个波形列，真实记录通常超过普通上传上限。
            request.max_content_length = 100 * 1024 * 1024
        else:
            request.max_content_length = app.config["MAX_CONTENT_LENGTH"]
        # 静态资源请求不需要会话，避免给每个 js/css 都回一个 Set-Cookie
        if request.endpoint == "static":
            return
        bind_owner()
        if app.config.get('ENFORCE_CSRF') and request.path.startswith('/api/') and request.method in {'POST', 'PUT', 'PATCH', 'DELETE'}:
            expected = flask_session.get('_csrf_token')
            supplied = request.headers.get('X-CSRF-Token', '')
            if not expected or not hmac.compare_digest(expected, supplied):
                return jsonify({'ok': False, 'error': 'CSRF 校验失败，请刷新页面后重试'}), 403

    _register_blueprints(app)
    _register_error_handlers(app)

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        if app.config.get('APP_ENV') == 'production':
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
            response.headers.setdefault('Content-Security-Policy', "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; connect-src 'self'; form-action 'self'")
        return response

    # 启动装配（日志、线程数、数据库、模型热身）。
    # 测试环境下跳过模型热身：它会拖慢每个用例，且用例自己会按需加载。
    if not app.config.get("TESTING"):
        bootstrap.startup(app, config_cls)

    return app


def _register_blueprints(app: Flask) -> None:
    from .views.analysis_api import analysis_bp
    from .views.history_api import history_bp
    from .views.media import media_bp
    from .views.meta_api import meta_bp
    from .views.research_api import research_bp
    from .views.upload_api import upload_bp
    from .views.auth_api import auth_bp
    from .views.notifications_api import notifications_bp
    from .views.pages import page_bp

    app.register_blueprint(meta_bp)
    app.register_blueprint(research_bp)
    app.register_blueprint(upload_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(analysis_bp)
    app.register_blueprint(history_bp)
    app.register_blueprint(media_bp)
    # 页面蓝图带 catch-all，必须最后注册，否则会吞掉 /api/* 的 404
    app.register_blueprint(page_bp)


def _register_error_handlers(app: Flask) -> None:
    from .errors import register_error_handlers
    register_error_handlers(app)
