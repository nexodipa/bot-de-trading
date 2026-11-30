from __future__ import annotations

import csv
import html
import io
import json
import logging
import os
import random
import re
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from sqlalchemy import text

from bot.app_dashboard import AppDashboardHandler, DASHBOARD_HTML
from bot.config import BotConfig
from bot.db import create_db_engine, get_db_session
from bot.enterprise_manager import EnterpriseManager
from bot.growth_traffic_engine import HighROIScreener, HuggingFaceSentimentEngine
from bot.pdf_generator import PDFReportGenerator
from bot.performance import (
    compute_performance,
    generated_at,
    load_closed_trades,
    load_paper_trades,
)
from bot.telemetry import TelegramNotifier
from bot.vip_signal_bot import VIPSignalTracker

_PORTAL_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "portal.html")
with open(_PORTAL_HTML_PATH, "r", encoding="utf-8") as _fh:
    INSTITUTIONAL_PORTAL_HTML = _fh.read()


class InstitutionalPortalHandler(AppDashboardHandler):
    """Manejador HTTP institucional con soporte completo para auditoría e inversores."""

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        raw_path = parsed.path
        path = raw_path.rstrip("/") if len(raw_path) > 1 else raw_path

        # 1. Favicon SVG handler (prevents browser 404)
        if path in ("/favicon.ico", "/favicon.svg", "/favicon.png"):
            favicon_svg = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                b'<rect width="32" height="32" rx="4" fill="#111215"/>'
                b'<polygon points="16,6 26,24 6,24" fill="#f4f4f5"/>'
                b'<circle cx="16" cy="18" r="3" fill="#10b981"/>'
                b'</svg>'
            )
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(favicon_svg)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            try:
                self.wfile.write(favicon_svg)
            except (ConnectionError, BrokenPipeError):
                pass
            return

        # 2. Static files
        if path.startswith("/static/"):
            rel_path = path.lstrip("/").replace("/", os.sep)
            if os.path.isfile(rel_path):
                ext = os.path.splitext(rel_path)[1].lower()
                mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/png" if ext == ".png" else "application/octet-stream")
                try:
                    with open(rel_path, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.end_headers()
                    self.wfile.write(content)
                    return
                except (ConnectionError, BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    return
            self.send_error(404, "File not found")
            return

        # 3. Main institutional portal views
        if path in ("/", "/investor", "/portal", "/index", "/index.html", "/home"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(INSTITUTIONAL_PORTAL_HTML.encode("utf-8"))
            return

        # 4. Operator admin workstation
        if path in ("/admin", "/control", "/dashboard", "/app"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(DASHBOARD_HTML.encode("utf-8"))
            return

        # 4b. Proyecto Fehu (ᚠ) Installable PWA Control Center & Assets
        if path in ("/fehu", "/centro", "/pwa"):
            from bot.fehu_control_app import FEHU_APP_HTML
            body = FEHU_APP_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/manifest.webmanifest":
            from bot.fehu_control_app import FEHU_MANIFEST_JSON
            body = FEHU_MANIFEST_JSON.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/sw.js":
            from bot.fehu_control_app import FEHU_SW_JS
            body = FEHU_SW_JS.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/fehu-icon.svg":
            from bot.fehu_control_app import FEHU_ICON_SVG
            body = FEHU_ICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/fehu/overview":
            from bot.fehu_control_app import build_fehu_overview
            cfg: BotConfig = getattr(self.server, "cfg", BotConfig.from_env())
            self._send_json(build_fehu_overview(cfg))
            return

        if path == "/api/fehu/radar":
            from bot.fehu_control_app import build_fehu_radar
            cfg = getattr(self.server, "cfg", BotConfig.from_env())
            qs = parse_qs(parsed.query)
            force = bool(qs.get("force"))
            self._send_json(build_fehu_radar(cfg, force=force))
            return

        if path == "/api/fehu/alpha":
            from bot.fehu_control_app import build_fehu_alpha_suite
            cfg = getattr(self.server, "cfg", BotConfig.from_env())
            qs = parse_qs(parsed.query)
            force = bool(qs.get("force"))
            self._send_json(build_fehu_alpha_suite(cfg, force=force))
            return

        if path == "/api/fehu/credentials":
            from bot.credentials_manager import inspect_credentials_status, is_strict_loopback
            from bot.fehu_control_app import is_authorized_local_or_lan
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_authorized_local_or_lan(client_ip):
                self._send_json({"ok": False, "message": "No autorizado."}, status=403)
                return
            env_p = getattr(self.server, "env_path", None)
            data = inspect_credentials_status(env_path=env_p)
            data["can_edit_secrets"] = is_strict_loopback(client_ip)
            self._send_json(data)
            return

        # 5. Investor APIs
        if path == "/api/investor/stats":
            self._handle_api_stats()
            return

        if path == "/api/investor/portfolio":
            self._handle_api_portfolio()
            return

        if path == "/api/investor/report-pdf":
            self._handle_report_pdf()
            return

        if path == "/api/investor/report-csv":
            self._handle_report_csv()
            return

        if path == "/api/investor/report-json":
            self._handle_report_json()
            return

        # 6. Auto-Evolution & Hugging Face Intelligence APIs
        if path == "/api/evolution/status":
            from bot.auto_evolution import get_evolution_engine
            self._send_json(get_evolution_engine().get_status())
            return

        if path == "/api/evolution/train-step":
            from bot.auto_evolution import get_evolution_engine
            self._send_json(get_evolution_engine().step_evolution())
            return

        if path == "/api/fehu/action":
            self._send_json({
                "status": "ready",
                "endpoint": path,
                "protocol": "Fehu Control Center API",
                "method_required": "POST",
            })
            return

        # 7. Graceful GET fallback for POST endpoints (prevents 404 on browser navigation)
        if path in ("/api/investor/deposit", "/api/investor/withdraw", "/api/investor/connect-api"):
            self._send_json({
                "status": "ready",
                "endpoint": path,
                "protocol": "ArcaFid Fiduciary API",
                "method_required": "POST",
                "description": "Endpoint activo para conciliación de transacciones y custodia no custodial.",
            })
            return

        # 8. Delegar a AppDashboardHandler para rutas /api/status, /api/scanner, etc.
        dashboard_routes = (
            "/api/status", "/api/scanner", "/api/top_movers",
            "/api/signals", "/api/logs"
        )
        if path in dashboard_routes:
            super().do_GET()
            return

        # 9. Fallback universal (SPA Router): Cualquier otra URL sirve el portal con 200 OK
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(INSTITUTIONAL_PORTAL_HTML.encode("utf-8"))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") if len(parsed.path) > 1 else parsed.path

        if path == "/api/investor/deposit":
            self._handle_deposit()
            return

        if path == "/api/investor/withdraw":
            self._handle_withdraw()
            return

        if path == "/api/investor/connect-api":
            self._handle_connect_api()
            return

        if path == "/api/evolution/train-step":
            from bot.auto_evolution import get_evolution_engine
            self._send_json(get_evolution_engine().step_evolution())
            return

        if path == "/api/fehu/credentials":
            from bot.credentials_manager import (
                inspect_credentials_status,
                is_strict_loopback,
                update_env_credentials,
                verify_live_connections,
            )
            from bot.fehu_control_app import _ALPHA_CACHE
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_strict_loopback(client_ip):
                self._send_json(
                    {"ok": False, "message": "Por seguridad, las llaves solo pueden guardarse desde esta PC (127.0.0.1)."},
                    status=403,
                )
                return
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(min(content_len, 65536)) if content_len > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                payload = {}

            env_p = getattr(self.server, "env_path", None)
            if payload.get("verify_only"):
                ver = verify_live_connections(env_path=env_p)
                self._send_json({**ver, "message": "Verificación de conectividad completada."})
                return

            res = update_env_credentials(payload.get("updates") or {}, env_path=env_p)
            if env_p is None:
                self.server.cfg = BotConfig.from_env()  # type: ignore[attr-defined]
            _ALPHA_CACHE["ts"] = 0.0
            ver = verify_live_connections(env_path=env_p)
            self._send_json({**res, "verification": ver.get("checks"), "status": inspect_credentials_status(env_path=env_p)})
            return

        if path == "/api/fehu/action":
            from bot.fehu_control_app import execute_fehu_action, is_authorized_local_or_lan
            client_ip = self.client_address[0] if self.client_address else ""
            if not is_authorized_local_or_lan(client_ip):
                self._send_json({"ok": False, "message": "Acceso restringido a red local (LAN/localhost)."}, status=403)
                return
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(min(content_len, 65536)) if content_len > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                payload = {}
            cfg = getattr(self.server, "cfg", BotConfig.from_env())
            try:
                res = execute_fehu_action(cfg, payload)
                self._send_json(res)
            except Exception as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=500)
            return

        # Delegar a AppDashboardHandler
        super().do_POST()

    def _send_json(self, data: Any, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(data, default=str).encode("utf-8"))
        except (ConnectionError, BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _real_trades(self, cfg: BotConfig) -> tuple[list[dict[str, Any]], str]:
        live = load_closed_trades(cfg.event_db_path)
        if live:
            return live, "live_closed_trades"
        paper = load_paper_trades(cfg.event_db_path)
        return paper, ("paper_trading" if paper else "no_trades")

    def _handle_api_stats(self) -> None:
        cfg: BotConfig = getattr(self.server, "cfg", BotConfig.from_env())
        initial = float(getattr(cfg, "initial_balance", 0.0))
        trades, source = self._real_trades(cfg)
        perf = compute_performance(trades, initial)
        perf["source"] = source

        curve: list[float] = []
        equity = initial
        for t in sorted(trades, key=lambda t: str(t.get("exit_time") or "")):
            try:
                equity += float(t.get("pnl", 0.0))
            except (TypeError, ValueError):
                continue
            curve.append(round(equity, 2))

        res = {
            "brand": "ArcaFid Quantitative",
            "status": "pruebas",
            "manages_third_party_capital": False,
            **perf,
            "initial_equity": initial,
            "equity_curve": curve,
            "recent_trades": trades[-25:][::-1],
            "wallet_usdt": cfg.crypto_payment_wallet_usdt,
            "generated_at": generated_at(),
        }
        self._send_json(res)

    def _handle_api_portfolio(self) -> None:
        # No se gestiona capital de terceros: no existen cuentas de inversor.
        self._send_json({
            "status": "SIN_CUENTAS",
            "message": "Este proyecto no gestiona capital de terceros; no hay cuentas de inversor.",
        }, status=404)

    def _handle_deposit(self) -> None:
        self._send_json({
            "status": "unavailable",
            "message": "Este proyecto no gestiona capital de terceros ni custodia fondos; "
                       "esta función está deshabilitada.",
        }, status=410)

    def _handle_withdraw(self) -> None:
        self._send_json({
            "status": "unavailable",
            "message": "Este proyecto no gestiona capital de terceros ni custodia fondos; "
                       "esta función está deshabilitada.",
        }, status=410)

    def _handle_connect_api(self) -> None:
        self._send_json({
            "status": "unavailable",
            "message": "Este proyecto no gestiona capital de terceros ni custodia fondos; "
                       "esta función está deshabilitada.",
        }, status=410)

    def _handle_report_pdf(self) -> None:
        cfg: BotConfig = getattr(self.server, "cfg", BotConfig.from_env())
        trades_sample, _src = self._real_trades(cfg)

        pdf_data = b""
        try:
            pdf_path = PDFReportGenerator.generate_investor_report(
                user_name="Informe de rendimiento",
                email="",
                trades=trades_sample,
                initial_balance=float(getattr(cfg, "initial_balance", 0.0)),
                performance_fee_pct=0.20,
            )
            if os.path.exists(pdf_path):
                with open(pdf_path, "rb") as f:
                    pdf_data = f.read()
        except Exception as e:
            logging.warning(f"Error generando reporte PDF dinámico: {e}")

        if not pdf_data:
            pdf_data = (
                b"%PDF-1.4\n"
                b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
                b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Resources<<>>>>endobj\n"
                b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000052 00000 n \n0000000101 00000 n \n"
                b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n178\n%%EOF\n"
            )

        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", "inline; filename=ARCAFID_QUANTITATIVE_AUDIT.pdf")
        self.send_header("Content-Length", str(len(pdf_data)))
        self.end_headers()
        try:
            self.wfile.write(pdf_data)
        except (ConnectionError, BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _handle_report_csv(self) -> None:
        cfg: BotConfig = getattr(self.server, "cfg", BotConfig.from_env())
        trades, source = self._real_trades(cfg)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["source", "symbol", "entry_time", "exit_time", "entry_price",
                    "exit_price", "quantity", "pnl", "pnl_pct", "reason"])
        for t in trades:
            w.writerow([source, t.get("symbol"), t.get("entry_time"), t.get("exit_time"),
                        t.get("entry_price"), t.get("exit_price"), t.get("quantity"),
                        t.get("pnl"), t.get("pnl_pct"), t.get("reason")])
        csv_bytes = buf.getvalue().encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="arcafid_trades.csv"')
            self.send_header("Content-Length", str(len(csv_bytes)))
            self.end_headers()
            self.wfile.write(csv_bytes)
        except (ConnectionError, BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _handle_report_json(self) -> None:
        cfg: BotConfig = getattr(self.server, "cfg", BotConfig.from_env())
        trades, source = self._real_trades(cfg)
        perf = compute_performance(trades, float(getattr(cfg, "initial_balance", 0.0)))
        perf["source"] = source
        self._send_json({
            "generated_at": generated_at(),
            "disclaimer": "Rendimiento pasado no garantiza resultados futuros. No es asesoramiento financiero.",
            "metrics": perf,
            "trades": trades,
        })


def run_institutional_portal(
    cfg: BotConfig,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    """Inicia el Portal Institucional y Servidor de Inversión Cuantitativa."""
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), InstitutionalPortalHandler)
    server.cfg = cfg  # type: ignore

    url = f"http://{host}:{port}"
    print("\n" + "=" * 60)
    print("[PORTAL INSTITUCIONAL] ArcaFid Quantitative Capital")
    print(f"[PORTAL INSTITUCIONAL] Acceso Inversores: {url}")
    print(f"[PORTAL INSTITUCIONAL] Terminal Operador: {url}/admin")
    print("=" * 60 + "\n")

    if open_browser:
        try:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
