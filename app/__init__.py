"""定格动画补拍台 —— Flask 应用工厂。"""
import os

from flask import Flask, render_template

from .db import init_db
from .db import close_db

# 单张 PNG 上限 2 MiB；请求体留 1 MiB 给 multipart 封装开销
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_IMAGE_BYTES + 1024 * 1024
MAX_FRAMES_PER_SHOT = 24


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me"),
        DB_PATH=os.environ.get(
            "RESHOOT_DB", os.path.join(os.getcwd(), "data", "reshot.db")
        ),
        MAX_CONTENT_LENGTH=MAX_REQUEST_BYTES,
        MAX_IMAGE_BYTES=MAX_IMAGE_BYTES,
        MAX_FRAMES_PER_SHOT=MAX_FRAMES_PER_SHOT,
    )
    if test_config:
        app.config.update(test_config)

    os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)
    init_db(app.config["DB_PATH"])
    app.teardown_appcontext(close_db)

    from .shots import bp as shots_bp
    from .orders import bp as orders_bp
    from .cuts import bp as cuts_bp

    app.register_blueprint(shots_bp)
    app.register_blueprint(orders_bp)
    app.register_blueprint(cuts_bp)

    @app.errorhandler(413)
    def request_too_large(_err):
        return (
            render_template(
                "error.html",
                message="上传内容超过限制：单张 PNG 不得超过 2 MiB。",
            ),
            413,
        )

    return app
