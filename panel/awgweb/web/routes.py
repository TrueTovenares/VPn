"""HTTP-маршруты панели. Тонкий слой над сервисами."""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import time
import zipfile

from flask import (
    Flask,
    Response,
    abort,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from awgweb.core.config import get_config
from awgweb.core.logging import get_logger
from awgweb.services import logs, peers, stats, system
from awgweb.services import upstream as upstream_service
from awgweb.web.app import csrf_token

logger = get_logger("routes")


def _json_response(data: object) -> Response:
    return Response(
        json.dumps(data, ensure_ascii=False), mimetype="application/json"
    )


def register_routes(app: Flask) -> None:
    """Зарегистрировать все HTTP-маршруты на приложении."""

    @app.route("/")
    def index() -> str:
        system.ensure_peer_info_thread()
        cfg = get_config()
        ru = system.ru_state_view()
        ru["badge_cls"] = (
            "warn" if ru["running"] else ("err" if ru["ok"] is False else "ok")
        )
        ru["badge_text"] = (
            "обновляется…"
            if ru["running"]
            else ("ошибка" if ru["ok"] is False else "актуально")
        )
        return render_template(
            "index.html",
            peers=peers.list_peers_for_index(),
            ext=system.detect_external(),
            loc=system.detect_internal(),
            port=system.get_listen_port(),
            csrf=csrf_token(),
            ifaces=[
                system.iface_status(name) for name in cfg.iface_services
            ],
            ru=ru,
            logs=logs.logs_view(),
            tperiods=[period[:2] for period in stats.PERIODS],
            msg=request.args.get("msg"),
            ok=request.args.get("ok") == "1",
        )

    @app.route("/api/status")
    def api_status() -> Response:
        cfg = get_config()
        return _json_response(
            {name: system.iface_status(name) for name in cfg.iface_services}
        )

    @app.route("/api/ru")
    def api_ru() -> Response:
        return _json_response(system.ru_state_view())

    @app.route("/api/logs")
    def api_logs() -> Response:
        cfg = get_config()
        return _json_response(logs.logs_view(max_age=cfg.logs_api_cache_age))

    @app.route("/api/traffic")
    def api_traffic() -> Response:
        return _json_response(
            stats.traffic_series(request.args.get("period", "1h"))
        )

    @app.post("/update-ru")
    def update_ru() -> Response:
        if not system.start_ru_update():
            return redirect(
                url_for(
                    "index",
                    msg="Обновление RU-маршрутов уже выполняется",
                    ok=0,
                )
            )
        return redirect(
            url_for(
                "index",
                msg="Обновление RU-маршрутов запущено — это займёт до минуты",
                ok=1,
            )
        )

    @app.route("/api/peers")
    def api_peers() -> Response:
        system.ensure_peer_info_thread()
        live_stats = system.peer_stats("awg0")
        now = time.time()
        return _json_response(
            {
                public_key: system.peer_view(live_stats, public_key, now)
                for public_key in live_stats
            }
        )

    @app.post("/restart/<iface>")
    def restart_iface(iface: str) -> Response:
        cfg = get_config()
        if iface not in cfg.iface_services:
            abort(404)
        ok, message = system.restart_interface(iface)
        return redirect(url_for("index", msg=message, ok=1 if ok else 0))

    @app.post("/create")
    def create() -> Response | tuple[str, int]:
        ok, message, status = peers.create_peer()
        if status == 400:
            return message, 400
        if not ok:
            return redirect(url_for("index", msg=message, ok=0))
        return redirect(url_for("index"))

    @app.post("/delete/<name>")
    def delete(name: str) -> Response:
        if not peers.valid_name(name):
            abort(400)
        ok, message = peers.delete_peer(name)
        if not ok:
            return redirect(url_for("index", msg=message, ok=0))
        return redirect(url_for("index"))

    @app.post("/rename/<old>")
    def rename(old: str) -> Response:
        if not peers.valid_name(old):
            abort(400)
        new = (request.form.get("name") or "").strip()
        if not peers.valid_name(new):
            return redirect(
                url_for(
                    "index",
                    msg="Недопустимое имя: буквы, цифры, _ и -, до 32 символов",
                    ok=0,
                )
            )
        ok, message = peers.rename_peer(old, new)
        return redirect(url_for("index", msg=message, ok=1 if ok else 0))

    @app.route("/peer/<name>")
    def peer_page(name: str) -> str:
        if not peers.valid_name(name):
            abort(400)
        system.ensure_peer_info_thread()
        detail = peers.peer_detail(name, request.args.get("period", "24h"))
        if not detail:
            abort(404)
        cfg = get_config()
        return render_template(
            "peer.html",
            clients_dir=cfg.clients_dir,
            csrf=csrf_token(),
            **detail,
        )

    @app.route("/qr/<name>/<kind>")
    def qr(name: str, kind: str) -> Response:
        if kind not in ("external", "local"):
            abort(404)
        if not peers.valid_name(name):
            abort(400)
        path = peers.client_conf_path(name, kind)
        if not os.path.exists(path):
            abort(404)
        png = peers.qr_png(path)
        if png is None:
            abort(500)
        return Response(png, mimetype="image/png")

    @app.route("/config/<name>/<kind>")
    def config(name: str, kind: str) -> Response:
        if kind not in ("external", "local"):
            abort(404)
        if not peers.valid_name(name):
            abort(400)
        path = peers.client_conf_path(name, kind)
        if not os.path.exists(path):
            abort(404)
        filename = os.path.basename(path)
        return send_file(
            path,
            as_attachment=True,
            download_name=filename,
            mimetype="text/plain",
        )

    @app.route("/qr/<name>")
    def qr_page(name: str) -> str:
        if not peers.valid_name(name):
            abort(400)
        if not os.path.exists(peers.client_conf_path(name, "external")):
            abort(404)
        return render_template("qr.html", name=name)

    @app.route("/config/<name>")
    def config_zip(name: str) -> Response:
        if not peers.valid_name(name):
            abort(400)
        files = peers.client_zip_files(name)
        if not files:
            abort(404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                archive.write(path, os.path.basename(path))
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name=f"{name}-awg.zip",
            mimetype="application/zip",
        )

    @app.route("/upstream", methods=["GET", "POST"])
    def upstream() -> Response:
        message, ok, backup_path = None, True, None
        if request.method == "POST":
            text = (
                (request.form.get("config") or "")
                .replace("\r\n", "\n")
                .strip()
            )
            ok, message, backup_path = upstream_service.save_upstream(text)
        current = upstream_service.read_upstream()
        html = render_template(
            "upstream.html",
            current=current,
            msg=message,
            ok=ok,
            backup_path=backup_path,
            csrf=csrf_token(),
        )
        return Response(html, mimetype="text/html")

    @app.post("/reboot")
    def reboot() -> Response:
        def _do_reboot() -> None:
            time.sleep(1.5)
            try:
                subprocess.call(
                    ["systemctl", "reboot", "--no-block"], timeout=10
                )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("reboot command failed: %s", exc)

        threading.Thread(target=_do_reboot, daemon=True).start()
        return Response(
            render_template("reboot.html"), mimetype="text/html"
        )
