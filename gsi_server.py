from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from flask import Flask, jsonify, request


JSONDict = Dict[str, Any]


@dataclass
class GsiServerConfig:
    host: str = "127.0.0.1"
    port: int = 3002
    auth_token: Optional[str] = None


def create_app(on_payload: Callable[[JSONDict], None], cfg: GsiServerConfig) -> Flask:
    app = Flask(__name__)

    @app.get("/health")
    def health():
        return jsonify({"ok": True})

    @app.post("/gsi")
    def gsi():
        payload = request.get_json(silent=True) or {}

        # Проверка токена (из блока "auth" в cfg)
        if cfg.auth_token:
            token = (payload.get("auth") or {}).get("token")
            if token != cfg.auth_token:
                return jsonify({"ok": False, "error": "unauthorized"}), 401

        try:
            on_payload(payload)
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500

        return jsonify({"ok": True})

    return app
