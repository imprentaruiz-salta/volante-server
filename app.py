"""
Armá tu volante — Imprenta Ruiz
Servidor web para generar volantes publicitarios con IA (Together AI / FLUX)
y enviarlos por WhatsApp a Imprenta Ruiz.

Autor: Generador automático para Carlitos Ruiz
"""

import os
import io
import json
import uuid
import sqlite3
import base64
import requests
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
import math
from PIL import Image
from werkzeug.utils import secure_filename
from flask import Flask, request, jsonify, render_template, send_file, redirect, url_for

app = Flask(__name__, static_folder="static", static_url_path="/static")

@app.after_request
def cache_static_assets(response):
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response

# Comandas del menú QR. Se guarda en SQLite para que el panel y los celulares
# compartan los pedidos mientras el servidor está activo.
PEDIDOS_DB = os.environ.get("PEDIDOS_DB", os.path.join(os.path.dirname(__file__), "pedidos.sqlite3"))

def init_pedidos_db():
    with sqlite3.connect(PEDIDOS_DB) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS pedidos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            mesa TEXT NOT NULL,
            tipo TEXT NOT NULL DEFAULT 'nuevo',
            items TEXT NOT NULL,
            total INTEGER NOT NULL DEFAULT 0,
            observaciones TEXT DEFAULT '',
            estado TEXT NOT NULL DEFAULT 'nuevo',
            creado TEXT NOT NULL
        )""")
        db.commit()

def pedido_dict(row):
    d = dict(row)
    d['items'] = json.loads(d['items'] or '[]')
    return d

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------
TOGETHER_API_KEY = os.environ.get("TOGETHER_API_KEY", "")
TOGETHER_IMAGE_URL = "https://api.together.ai/v1/images/generations"

# Modelo FLUX para generación de imágenes
# FLUX.1-schnell = más rápido y económico (4 steps por defecto)
# FLUX.2-flex = mejor tipografía (ideal para volantes con texto)
FLUX_MODEL = os.environ.get("FLUX_MODEL", "black-forest-labs/FLUX.1-schnell")

# Dimensiones aproximadas A5 vertical (proporción ~1:1.414)
# A5 = 148×210 mm → ratio 1:1.414
# Usamos 768×1080 que respeta la proporción A5 y es soportado por FLUX
IMG_WIDTH = 768
IMG_HEIGHT = 1080

# WhatsApp de Imprenta Ruiz
REMOVEBG_API_KEY = os.environ.get("REMOVEBG_API_KEY", "owE5ciXjym7BYhR1MvyXQCYT")
IMPRENTA_WHATSAPP = "5493872101274"

# Mapa de tipos de volante → clave de prompt en inglés
TIPO_MAP = {
    "comida":    "food delivery / restaurant flyer",
    "ropa":      "clothing / fashion store flyer",
    "servicios": "services / handyman / professional business flyer",
    "evento":    "event / party / celebration flyer",
    "comercio":  "general retail / shop flyer",
    "otro":      "general promotional flyer",
}

TIPO_ICONO = {
    "comida":    "🍕",
    "ropa":      "👗",
    "servicios": "💈",
    "evento":    "🎉",
    "comercio":  "🏪",
    "otro":      "✏️",
}

COLOR_MAP = {
    "color":     "vibrant full-color design",
    "byn":       "black and white monochrome design",
    "combinado": "two-tone design with bold accent colors",
}


# ---------------------------------------------------------------------------
# Rutas principales
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    """Página principal con el generador de volantes paso a paso."""
    return render_template("index.html", imprenta_wpp=IMPRENTA_WHATSAPP)


@app.route("/impresiones-ruiz")
@app.route("/impresiones-ruiz/")
@app.route("/imprenta-ruiz")
@app.route("/imprenta-ruiz/")
def imprenta_ruiz():
    """Página pública de Impresiones Ruiz, con preview al compartir el enlace."""
    html = render_template("ruiz.html")
    # Keep the detailed price list synchronized with approved A4 rates.
    html = html.replace("Impresión color A4</span><b>$500 ARS</b>", "Impresión color A4</span><b>$1.500 ARS</b>")
    html = html.replace("Blanco y negro A4</span><b>$500 ARS</b>", "Blanco y negro A4</span><b>$1.000 ARS</b>")
    html = html.replace("A4 autoadhesivo · por hoja</span><b>$7.500 ARS</b>", "A4 autoadhesivo fotográfico · por hoja</span><b>$10.000 ARS</b>")
    # This page must not expose the separate real-estate catalog; keep the remaining catalog cards intact.
    html = re.sub(r'<a\b[^>]*href=["\'][^"\']*fleming[^"\']*["\'][^>]*>.*?</a>', '', html, flags=re.I | re.S)
    html = re.sub(r'fleming', 'gráfica', html, flags=re.I)
    # Las previsualizaciones antiguas venían incrustadas en base64 y hacían
    # crecer la página más de medio megabyte. Se sirven como imágenes cacheables.
    preview_assets = [
        "/static/web-preview-fleming.jpg",
        "/static/web-preview-abigail.jpg",
        "/static/impresiones-ruiz-card-v2.jpg",
    ]
    preview_index = {"value": 0}
    def externalize_preview(match):
        i = preview_index["value"]
        preview_index["value"] += 1
        return 'src="' + (preview_assets[i] if i < len(preview_assets) else "/static/impresiones-ruiz-card-v2.jpg") + '"'
    html = re.sub(r'src="data:image/[^;]+;base64,[^\"]+"', externalize_preview, html)
    html = html.replace('alt="Vista previa de ', 'loading="lazy" alt="Vista previa de ')
    # El avatar conversa en vivo; este botón abre el emisor de presupuesto PDF.
    html = html.replace('<div class="belen-foot">Podés hablarle a Luz usando el micrófono.</div>', '<div class="belen-foot">Podés hablarle a Luz usando el micrófono.<button type="button" class="belen-quote-open" id="belenQuoteOpen">📄 Generar presupuesto PDF</button></div>', 1)
    # Carrusel de tres páginas: todas las tarjetas conservan el mismo tamaño.
    # La segunda página reúne las fotos y la tercera los servicios restantes.
    track_start = html.find('<div class="price-track">')
    track_end_marker = '</div></div><div class="dots"><i></i><i></i></div>'
    track_end = html.find(track_end_marker, track_start)
    if track_start >= 0 and track_end >= 0:
        track_end += len(track_end_marker)
        three_slide_carousel = '''<div class="price-track" data-three-slides="polaroid">
<!-- El cuarto casillero muestra los precios especiales por volumen de volantes. -->
<div class="price-slide"><article class="price-card"><div class="price-icon blue">🖨️</div><div class="price-info"><h2>Impresión color</h2><strong>$1.500 ARS</strong><small>por faz</small></div></article><article class="price-card"><div class="price-icon pink">📄</div><div class="price-info"><h2>Blanco y negro</h2><strong>$1.000 ARS</strong><small>por faz</small></div></article><article class="price-card"><div class="price-icon yellow">🔩</div><div class="price-info"><h2>Anillado</h2><strong>$3.500 ARS</strong><small>todos</small></div></article><article class="price-card"><div class="price-icon purple">🏷️</div><div class="price-info"><h2>A4 autoadhesivo</h2><strong>$10.000 ARS</strong><small>por hoja</small></div></article></div>
<div class="price-slide"><button class="price-card mitsubishi-card" type="button" onclick="document.getElementById('precios-mitsubishi').classList.add('open')"><div class="price-icon purple">🖼️</div><div class="price-info"><h2>Fotos Mitsubishi</h2><strong>Ver precios</strong><small>tocá para ver precios</small></div></button><button class="price-card inkjet-card" type="button" onclick="document.getElementById('precios-inkjet').classList.add('open')"><div class="price-icon blue">🖨️</div><div class="price-info"><h2>Fotos Inkjet</h2><strong>Ver precios</strong><small>tocá para ver precios</small></div></button><button class="price-card kodak-card" type="button" onclick="document.getElementById('precios-kodak').classList.add('open')"><div class="price-icon pink">📷</div><div class="price-info"><h2>Fotos Kodak</h2><strong>Ver precios</strong><small>tocá para ver precios</small></div></button><button class="price-card polaroid-card" type="button" onclick="document.getElementById('precios-polaroid').classList.add('open')"><div class="price-icon orange">🖼️</div><div class="price-info"><h2>Fotos Polaroid</h2><strong>Ver precios</strong><small>individual · packs</small></div></button></div>
<div class="price-slide services-slide"><button class="price-card web-work-card" type="button" onclick="document.getElementById('trabajos-web').classList.add('open')"><div class="price-icon blue">🌐</div><div class="price-info"><h2>Catálogos digitales</h2><strong>Ver catálogos</strong><small>5 páginas interactivas</small></div></button><button class="price-card books-card" type="button" onclick="document.getElementById('rulitoPricesModal').classList.add('is-open')"><div class="price-icon purple">📚</div><div class="price-info"><h2>Libros PDF</h2><strong>Desde $800 ARS</strong><small>B/N · color · anillado</small></div></button><button class="price-card plastificado-card" type="button" onclick="document.getElementById('precios-plastificado').classList.add('open')"><div class="price-icon yellow">🧊</div><div class="price-info"><h2>Plastificado</h2><strong>Ver precios</strong><small>6,7×9,8 · 7,6×11 · A4 · Oficio · A3</small></div></button><button class="price-card almanaques-card" type="button" onclick="document.getElementById('precios-almanaques').classList.add('open')"><div class="price-icon orange">📅</div><div class="price-info"><h2>Almanaques</h2><strong>Ver precios</strong><small>tocá para ver precios</small></div></button><button class="price-card tira-card" type="button" onclick="document.getElementById('precios-tira').classList.add('open')"><div class="price-icon pink">🎞️</div><div class="price-info"><h2>Tira de 4 fotos</h2><strong>$7.500 ARS</strong><small>7×19 cm vertical</small></div></button></div>
<div class="price-slide"><button class="price-card flyer-price-card" type="button" onclick="document.getElementById('precios-volantes').classList.add('open')"><div class="price-icon blue">📄</div><div class="price-info"><h2>Volantes</h2><strong>$180 ARS / $170 ARS c/u</strong><small>500 / 1.000 unidades · tocá para ver precios</small></div></button><button class="price-card card-price-card" type="button" onclick="document.getElementById('precios-tarjetas').classList.add('open')"><div class="price-icon pink">💳</div><div class="price-info"><h2>Tarjetas 5×8 cm</h2><strong>$45.000 ARS / $80.000 ARS</strong><small>50 / 100 u · tocá para ver características</small></div></button></div></div><div class="dots"><i></i><i></i><i></i><i></i></div>'''
        html = html[:track_start] + three_slide_carousel + html[track_end:]
    # Los modales de precios adicionales se quitaron: los precios se muestran desde las secciones de servicios, no después del contador de visitas.
    # Se retira la mascota anterior: el sitio usará a Luz como asistente virtual.
    mascot_start = html.find('<img class="mascota-float"')
    if mascot_start >= 0:
        mascot_end = html.find('>', mascot_start)
        if mascot_end >= 0:
            html = html[:mascot_start] + html[mascot_end + 1:]
    location_anchor = '<a class="hit hit-map" href="https://www.google.com/maps/search/?api=1&query=Chacabuco+470+Salta" target="_blank" rel="noopener" aria-label="Cómo llegar a Impresiones Ruiz"></a>'
    location_buttons = '''<div class="location-split hit" aria-label="Ubicación de Impresiones Ruiz">
      <button type="button" class="location-hotspot front-hotspot" data-open-modal="frontModal" title="Ver mi casa" aria-label="Ver mi casa"></button>
      <button type="button" class="location-hotspot map-hotspot" data-open-modal="mapModal" title="Cómo llegar y ver mapa" aria-label="Cómo llegar y ver mapa"></button>
    </div>'''
    html = html.replace(location_anchor, location_buttons, 1)
    location_ui = '''
<style>
.plastificado-card,.tira-card{cursor:pointer;text-align:left;padding:0}
.price-track[data-three-slides="polaroid"]{width:400%;animation:price-slide-four 60s ease-in-out infinite}
.price-track[data-three-slides="polaroid"] .price-slide{width:25%;grid-template-columns:1fr 1fr}
.price-track[data-three-slides="polaroid"] .services-slide{grid-template-columns:repeat(3,1fr);grid-template-rows:1fr 1fr}
.services-slide .price-info h2{font-size:9px}.services-slide .price-info strong{font-size:13px;margin-top:5px}.services-slide .price-info small{font-size:7px}
@keyframes price-slide-four{0%,18%{transform:translateX(0)}25%,43%{transform:translateX(-25%)}50%,68%{transform:translateX(-50%)}75%,93%{transform:translateX(-75%)}100%{transform:translateX(0)}}
.price-track[data-three-slides="polaroid"]:hover,.price-track[data-three-slides="polaroid"]:focus-within{animation-play-state:paused}
.web-work-card{text-decoration:none;color:inherit}.flyer-price-card{cursor:default;text-align:left;padding:0}
.rulito-widget{position:fixed;right:6px;bottom:96px;z-index:25;width:190px;display:flex;flex-direction:column;align-items:flex-end;pointer-events:none}
.rulito-widget .mascota-float{position:static;width:145px;max-height:205px;pointer-events:none;animation:robot-float 3.2s ease-in-out infinite}
.rulito-bubble{position:relative;width:150px;min-height:44px;margin:0 3px 7px;padding:9px 9px 8px;border:2px solid #202020;border-radius:50%;background:#fff;box-shadow:4px 5px 0 #202020,0 6px 10px rgba(0,0,0,.16);color:#111;font:700 10px/1.2 Arial,sans-serif;text-align:center;pointer-events:auto}
.rulito-bubble:after{content:"";position:absolute;left:23px;bottom:-15px;width:19px;height:17px;background:#fff;border-left:2px solid #202020;border-bottom:2px solid #202020;transform:skew(-25deg) rotate(-28deg);border-radius:0 0 0 4px}
.rulito-bubble strong,.rulito-bubble span{display:block}.rulito-bubble strong{font-size:11px;margin-bottom:2px}.rulito-bubble b{color:#087c9a}.rulito-message{min-height:26px;display:flex!important;align-items:center;justify-content:center}.rulito-message.rulito-pop{animation:rulito-pop .35s ease}@keyframes rulito-pop{0%{opacity:.25;transform:scale(.92)}100%{opacity:1;transform:scale(1)}}
.rulito-prices-btn{display:none}
.rulito-prices-btn:active{transform:scale(.97)}
.rulito-prices-modal{display:none;position:fixed;inset:0;z-index:80;background:rgba(3,16,36,.78);align-items:center;justify-content:center;padding:14px}
.rulito-prices-modal.is-open{display:flex}.rulito-prices-card{position:relative;width:min(700px,96vw);max-height:88vh;overflow:auto;border-radius:22px;padding:20px;background:#fff;box-shadow:0 20px 55px #0008;color:#071b3b;font-family:Arial,sans-serif}.rulito-prices-card h2{margin:0 38px 4px 0;font-size:23px}.rulito-prices-card>p{margin:0 0 14px;color:#516274;font-weight:700}.rulito-price-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.rulito-price-group{padding:11px;border-radius:13px;background:#f0fbff;border-left:4px solid #078da8}.rulito-price-group h3{margin:0 0 6px;font-size:15px;color:#087c9a}.rulito-price-group p{margin:3px 0;font-size:13px;font-weight:700}.rulito-price-close{position:absolute;right:12px;top:10px;border:0;border-radius:10px;background:#071b3b;color:#fff;padding:7px 10px;font-weight:900;cursor:pointer}
@media(max-width:620px){.rulito-widget{right:3px;bottom:82px;width:170px}.rulito-widget .mascota-float{width:112px;max-height:165px}.rulito-bubble{width:130px;padding:7px;font-size:9px}.rulito-bubble strong{font-size:10px}.rulito-price-grid{grid-template-columns:1fr}.rulito-prices-card{padding:16px}.rulito-prices-card h2{font-size:20px}}
.location-split{display:flex;align-items:stretch;pointer-events:auto;background:transparent;z-index:999!important;isolation:isolate}
.location-hotspot{position:relative;z-index:1000;height:100%;border:0;background:transparent;cursor:pointer;pointer-events:auto;touch-action:manipulation;-webkit-tap-highlight-color:rgba(7,27,59,.18)}
.location-hotspot:focus-visible{outline:3px solid #078de8;outline-offset:-4px;border-radius:18px}
.front-hotspot{width:34%}
.map-hotspot{width:66%}
.ruiz-modal{display:none;position:fixed;inset:0;z-index:30;background:rgba(3,16,36,.78);align-items:center;justify-content:center;padding:18px}
.ruiz-modal.is-open{display:flex}
.ruiz-modal-card{position:relative;width:min(920px,96vw);max-height:92vh;overflow:auto;background:#fff;border-radius:20px;padding:22px;box-shadow:0 20px 55px rgba(0,0,0,.4);text-align:center}
.ruiz-modal-card h2{margin:4px 35px 15px;color:#071b3b;font:900 24px Arial}
.ruiz-close{position:absolute;right:14px;top:10px;border:0;border-radius:12px;background:#071b3b;color:#fff;padding:8px 12px;font:900 14px Arial;cursor:pointer}
.ruiz-front-image,.ruiz-map-image{display:block;width:100%;max-height:64vh;object-fit:contain;border-radius:14px;background:#eef3f7}.missing-front{padding:58px 22px;color:#071b3b;font:700 17px Arial;box-sizing:border-box}
.ruiz-map-frame{display:block;width:100%;height:min(52vh,480px);border:0;border-radius:14px;margin-bottom:12px}
.ruiz-map-link{display:inline-block;background:#1769d1;color:#fff;text-decoration:none;border-radius:12px;padding:11px 16px;font:900 15px Arial}
.whatsapp-form-modal{display:none;position:fixed;inset:0;z-index:100;background:rgba(3,16,36,.82);align-items:center;justify-content:center;padding:12px}
.whatsapp-form-modal.is-open{display:flex}.whatsapp-form-card{position:relative;width:min(560px,96vw);max-height:92vh;overflow:auto;border-radius:22px;padding:22px;background:#fff;box-shadow:0 20px 55px #0009;color:#071b3b;font-family:Arial,sans-serif}.whatsapp-form-card h2{margin:0 40px 5px 0;font-size:22px}.whatsapp-form-card>p{margin:0 0 15px;color:#516274;font-weight:700;font-size:13px}.whatsapp-form-close{position:absolute;right:12px;top:10px;border:0;border-radius:10px;background:#071b3b;color:#fff;padding:7px 10px;font-weight:900;cursor:pointer}.whatsapp-form-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;text-align:left}.whatsapp-form-field{display:flex;flex-direction:column;gap:4px}.whatsapp-form-field.full{grid-column:1/-1}.whatsapp-form-field label{font-size:12px;font-weight:900;color:#071b3b}.whatsapp-form-field input,.whatsapp-form-field select,.whatsapp-form-field textarea{width:100%;box-sizing:border-box;border:1px solid #cbd5e1;border-radius:10px;padding:10px;font:600 13px Arial;color:#071b3b;background:#fff}.whatsapp-form-field textarea{min-height:70px;resize:vertical}.whatsapp-form-note{margin:10px 0 0;color:#64748b;font-size:11px;line-height:1.3}.whatsapp-form-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:15px}.whatsapp-form-submit{border:0;border-radius:12px;background:linear-gradient(145deg,#27c768,#0a9f4d);color:#fff;padding:11px 17px;font:900 14px Arial;cursor:pointer}.whatsapp-form-cancel{border:1px solid #cbd5e1;border-radius:12px;background:#fff;color:#071b3b;padding:10px 15px;font:900 14px Arial;cursor:pointer}
.belen-widget{position:fixed;right:10px;bottom:calc(50% + 45px);z-index:85;font-family:Arial,sans-serif}.belen-launcher{position:relative;width:70px;height:70px;padding:0;border:0;border-radius:50%;background:transparent;cursor:pointer;filter:drop-shadow(0 5px 8px rgba(0,0,0,.24));transition:transform .2s}.belen-launcher:hover{transform:translateY(-3px) scale(1.04)}.belen-launcher:focus-visible{outline:3px solid #25d366;outline-offset:3px}.belen-launcher img{display:block;width:100%;height:100%;object-fit:cover;object-position:50% 18%;border-radius:50%;border:3px solid #fff;box-sizing:border-box}.belen-launcher:after{content:'💬';position:absolute;right:-4px;top:-5px;width:23px;height:23px;display:grid;place-items:center;background:#25d366;color:#fff;border:2px solid #fff;border-radius:50%;font-size:11px}.belen-nudge{position:absolute;right:76px;bottom:22px;width:170px;padding:9px 11px;border:2px solid #173f48;border-radius:15px;background:#fff;color:#173f48;box-shadow:3px 4px 0 rgba(23,63,72,.16);font-size:11px;font-weight:800;line-height:1.25;text-align:center}.belen-nudge:after{content:'';position:absolute;right:-9px;bottom:11px;width:13px;height:13px;background:#fff;border-right:2px solid #173f48;border-top:2px solid #173f48;transform:skew(16deg) rotate(27deg)}.belen-panel{display:none;position:absolute;right:0;bottom:112px;width:min(250px,calc(100vw - 22px));height:min(390px,calc(100vh - 180px));overflow:hidden;border:1px solid #c8dfe2;border-radius:18px;background:#f7fbfb;box-shadow:0 18px 60px rgba(15,45,53,.3)}.belen-panel.is-open{display:flex;flex-direction:column;animation:belen-in .22s ease-out}.belen-widget.belen-open .belen-launcher,.belen-widget:has(.belen-panel.is-open) .belen-launcher{display:none}@keyframes belen-in{from{opacity:0;transform:translateY(12px) scale(.97)}to{opacity:1;transform:none}}.belen-head{display:flex;align-items:center;gap:9px;padding:11px 13px;background:linear-gradient(135deg,#173f48,#236875);color:#fff}.belen-head img{width:42px;height:42px;object-fit:cover;object-position:50% 15%;border-radius:50%;border:2px solid rgba(255,255,255,.85)}.belen-head strong{display:block;font-size:14px}.belen-head span{display:block;margin-top:2px;color:#c9e8df;font-size:10px}.belen-close{margin-left:auto;width:28px;height:28px;border:1px solid rgba(255,255,255,.7);border-radius:50%;background:transparent;color:#fff;font-size:18px;line-height:1;cursor:pointer}.belen-messages{flex:1;min-height:0;overflow:auto;padding:13px 11px 7px;background:linear-gradient(#fff,#f7fbfb)}.belen-bubble{width:fit-content;max-width:88%;margin:0 0 9px;padding:9px 11px;border-radius:16px 16px 16px 5px;background:#e7f4f5;color:#173f48;font-size:12px;line-height:1.35}.belen-bubble.user{margin-left:auto;border-radius:16px 16px 5px 16px;background:#dcf7e5;color:#14532d}.belen-options{display:flex;gap:5px;overflow-x:auto;padding:5px 10px 8px;background:#fff;scrollbar-width:none}.belen-options::-webkit-scrollbar{display:none}.belen-options button{white-space:nowrap;border:1px solid #8bc5cc;border-radius:50px;background:#f2fbfb;color:#17606a;padding:7px 9px;font-size:10px;font-weight:800;cursor:pointer}.belen-form{display:flex;gap:6px;padding:8px 10px 10px;border-top:1px solid #d9eaec;background:#fff}.belen-form input{min-width:0;flex:1;border:1px solid #b9d4d8;border-radius:50px;padding:9px 11px;outline:none;font-size:12px}.belen-form input:focus{border-color:#2f95a2;box-shadow:0 0 0 3px rgba(47,149,162,.14)}.belen-form button{width:38px;height:38px;border:0;border-radius:50%;background:#25b463;color:#fff;font-size:17px;cursor:pointer}.belen-quote{display:block;width:100%;margin-top:5px;border:0;border-radius:10px;background:#25b463;color:#fff;padding:8px;font-size:11px;font-weight:900;cursor:pointer}.belen-live-frame{display:block;flex:1;min-height:0;width:100%;border:0;background:#102f35}.belen-foot{padding:8px 10px;background:#fff;color:#667579;font-size:10px;line-height:1.25;text-align:center;border-top:1px solid #d9eaec}
/* Sector de contacto unificado: Luz arriba y canales debajo. */
.send-carousel{right:6px;width:66px;padding:7px 5px;border:1px solid rgba(255,255,255,.9);border-radius:38px;background:rgba(255,255,255,.9);backdrop-filter:blur(8px);box-shadow:0 7px 20px rgba(7,27,59,.2)}.send-carousel .send-track{gap:10px}.send-carousel .send-option{width:56px;height:56px;min-height:56px}
.belen-widget{right:6px;bottom:calc(50% + 54px)}.belen-panel{position:fixed!important;right:78px;top:50%;bottom:auto;transform:translateY(-50%);width:min(250px,calc(100vw - 88px));height:min(390px,calc(100vh - 150px));z-index:86}.belen-panel.is-open{animation:belen-fixed-in .22s ease-out}@keyframes belen-fixed-in{from{opacity:0;transform:translateY(-47%) scale(.97)}to{opacity:1;transform:translateY(-50%) scale(1)}}
@media(max-width:620px){.send-carousel{right:5px;width:58px;padding:6px 4px}.send-carousel .send-track{gap:8px}.send-carousel .send-option{width:48px;height:48px;min-height:48px}.belen-widget{right:5px;bottom:calc(50% + 43px)}.belen-panel{right:65px;width:min(240px,calc(100vw - 78px));height:min(380px,calc(100vh - 135px))}}
@media(max-width:620px){.location-hotspot{min-height:100%}.ruiz-modal-card{padding:15px}.ruiz-modal-card h2{font-size:19px}.ruiz-modal{padding:9px}.whatsapp-form-card{padding:17px}.whatsapp-form-grid{grid-template-columns:1fr}.whatsapp-form-field.full{grid-column:auto}.whatsapp-form-actions{justify-content:stretch}.whatsapp-form-actions button{flex:1}.belen-widget{right:6px;bottom:calc(50% + 38px)}.belen-launcher{width:62px;height:62px}.belen-nudge{right:68px;bottom:18px;width:145px;font-size:10px}.belen-panel{bottom:90px;width:min(240px,calc(100vw - 20px));height:min(380px,calc(100vh - 145px))}}
.send-carousel{top:calc(50% + 18px)}.belen-widget{bottom:calc(50% + 42px)}.belen-launcher{width:56px;height:56px}.belen-nudge{right:64px;bottom:10px;width:160px}.belen-panel{width:min(320px,calc(100vw - 88px));height:min(670px,calc(100vh - 55px))}.belen-live-frame{aspect-ratio:9/16}
@media(max-width:620px){.send-carousel{top:calc(50% + 16px)}.belen-widget{bottom:calc(50% + 37px)}.belen-launcher{width:48px;height:48px}.belen-nudge{right:56px;bottom:7px;width:140px}.belen-panel{right:65px;width:min(300px,calc(100vw - 55px));height:min(620px,calc(100vh - 55px))}}
/* Tres bloques equilibrados: marca, precios y cómo llegar. */
.prices-overlay{top:36%;height:34%}.location-split{left:18.5%;top:72.55%;width:62.5%;height:7.2%}
/* Marco de Luz: contenido amplio para los controles, presentación más compacta. */
.belen-panel{transform:translateY(-50%) scale(.88);transform-origin:right center}.belen-panel.is-open{animation:belen-fixed-in-compact .22s ease-out}@keyframes belen-fixed-in-compact{from{opacity:0;transform:translateY(-47%) scale(.84)}to{opacity:1;transform:translateY(-50%) scale(.88)}}
@media(max-width:620px){.belen-panel{transform:translateY(-50%) scale(.82)}.belen-panel.is-open{animation:belen-fixed-in-compact-mobile .22s ease-out}@keyframes belen-fixed-in-compact-mobile{from{opacity:0;transform:translateY(-47%) scale(.78)}to{opacity:1;transform:translateY(-50%) scale(.82)}}}
/* Luz queda claramente por encima de WhatsApp; ambos más arriba de Cómo llegar. */
.send-carousel{top:calc(50% + 220px)!important}
.belen-widget{right:11px!important;left:auto!important;top:calc(50% + 100px)!important;bottom:auto!important;transform:none!important}
@media(max-width:620px){.send-carousel{top:calc(50% + 185px)!important}.belen-widget{right:10px!important;left:auto!important;top:calc(50% + 70px)!important;bottom:auto!important;transform:none!important}}
/* Escritorio: afiche y acciones comparten una columna equilibrada. */
@media(min-width:1000px){
  body{background:radial-gradient(ellipse at 50% 35%,#123157 0%,#0b2444 54%,#071b3b 100%)}
  .canvas{max-width:485px!important;margin-left:calc(50% - 433px)!important;margin-right:auto!important}
  .belen-widget{left:calc(50% + 72px)!important;right:auto!important;top:calc(50% - 250px)!important;bottom:auto!important;transform:none!important}
  .belen-launcher{width:72px!important;height:72px!important}
  .belen-nudge{left:84px!important;right:auto!important;top:8px!important;bottom:auto!important;width:min(260px,calc(50vw - 170px))}
  .belen-nudge:after{display:none}
  .belen-panel{position:fixed!important;left:calc(50% + 72px)!important;right:auto!important;top:20px!important;bottom:auto!important;width:min(360px,calc(50vw - 105px))!important;height:min(700px,calc(100vh - 40px))!important;transform:none!important}
  .send-carousel{position:fixed!important;left:calc(50% + 72px)!important;right:auto!important;top:calc(50% + 42px)!important;bottom:auto!important;transform:none!important;width:min(360px,calc(50vw - 105px))!important;height:auto!important;padding:14px!important;border:1px solid rgba(255,255,255,.8)!important;border-radius:18px!important;background:rgba(255,255,255,.95)!important;box-shadow:0 12px 32px rgba(0,0,0,.22)!important;backdrop-filter:blur(8px)}
  .send-carousel:before{content:"También podés mandarnos tu archivo";display:block;margin:0 0 10px;color:#071b3b;font:900 14px Arial,sans-serif}
  .send-carousel .send-track{align-items:stretch!important;gap:10px!important;width:100%!important}
  .send-carousel .send-option{width:100%!important;height:52px!important;min-height:52px!important;justify-content:flex-start!important;gap:12px!important;padding:0 15px!important;border-radius:13px!important;font:900 14px Arial,sans-serif!important}
  .send-carousel .send-option span{display:inline-block!important;font-size:14px}
  .send-carousel .send-option svg{width:24px!important;height:24px!important}
}
</style>
<div class="ruiz-modal" id="frontModal" role="dialog" aria-modal="true" aria-labelledby="frontModalTitle">
  <div class="ruiz-modal-card"><button class="ruiz-close" type="button" data-close-modal>Cerrar ✕</button><h2 id="frontModalTitle">Mi casa / Impresiones Ruiz</h2><img loading="lazy" class="ruiz-front-image" src="/static/frente_casa_rejas_final.jpg" alt="Frente con rejas de Impresiones Ruiz en Chacabuco 470"></div>
</div>
<div class="ruiz-modal" id="mapModal" role="dialog" aria-modal="true" aria-labelledby="mapModalTitle">
  <div class="ruiz-modal-card"><button class="ruiz-close" type="button" data-close-modal>Cerrar ✕</button><h2 id="mapModalTitle">Cómo llegar a Impresiones Ruiz</h2><iframe class="ruiz-map-frame" title="Mapa de Chacabuco 470, Salta" src="https://www.google.com/maps?q=Chacabuco%20470%2C%20Salta&output=embed" loading="lazy"></iframe><a class="ruiz-map-link" href="https://www.google.com/maps/search/?api=1&query=Chacabuco+470+Salta" target="_blank" rel="noopener">Abrir ubicación en Google Maps</a></div>
</div>
<div class="whatsapp-form-modal" id="whatsappFormModal" role="dialog" aria-modal="true" aria-labelledby="whatsappFormTitle">
  <div class="whatsapp-form-card">
    <button class="whatsapp-form-close" type="button" data-whatsapp-close>Cerrar ✕</button>
    <h2 id="whatsappFormTitle">📲 Consultar por WhatsApp</h2>
    <p>Completá tus datos y contanos qué trabajo necesitás realizar.</p>
    <form id="whatsappQuoteForm">
      <div class="whatsapp-form-grid">
        <div class="whatsapp-form-field"><label for="whatsappNombre">Nombre *</label><input id="whatsappNombre" name="nombre" type="text" autocomplete="given-name" required></div>
        <div class="whatsapp-form-field"><label for="whatsappApellido">Apellido *</label><input id="whatsappApellido" name="apellido" type="text" autocomplete="family-name" required></div>
        <div class="whatsapp-form-field"><label for="whatsappCelular">Celular *</label><input id="whatsappCelular" name="celular" type="tel" autocomplete="tel" placeholder="Ej.: 387 210-1274" required></div>
        <div class="whatsapp-form-field"><label for="whatsappProducto">Producto o trabajo *</label><select id="whatsappProducto" name="producto" required><option value="">Elegí una opción</option><option>Impresión color</option><option>Impresión blanco y negro</option><option>Libro en PDF</option><option>Anillado</option><option>A4 autoadhesivo</option><option>Fotos Mitsubishi</option><option>Fotos Inkjet</option><option>Fotos Kodak</option><option>Fotos Polaroid</option><option>Almanaques</option><option>Plastificado</option><option>Tira de 4 fotos</option><option>Otro trabajo</option></select></div>
        <div class="whatsapp-form-field"><label for="whatsappHorario">¿En qué horario te podemos llamar? *</label><select id="whatsappHorario" name="horario" required><option value="">Elegí un horario</option><option>De 9 a 11 h</option><option>De 11 a 13 h</option><option>De 14 a 16 h</option><option>De 16 a 18 h</option><option>Cualquier horario</option></select></div>
        <div class="whatsapp-form-field"><label for="whatsappArchivo">¿Deseás adjuntar un archivo?</label><input id="whatsappArchivo" name="archivo" type="file" accept=".pdf,.doc,.docx,.jpg,.jpeg,.png,.webp,.xls,.xlsx,.ppt,.pptx"></div>
        <div class="whatsapp-form-field full"><label for="whatsappDetalle">Detalles del trabajo</label><textarea id="whatsappDetalle" name="detalle" placeholder="Cantidad, tamaño, medidas u otra indicación"></textarea></div>
      </div>
      <p class="whatsapp-form-note" id="contactFormNote">Si elegís un archivo, WhatsApp se abrirá con tus datos y después podrás adjuntarlo tocando el clip 📎.</p>
      <div class="whatsapp-form-actions"><button class="whatsapp-form-cancel" type="button" data-whatsapp-close>Cancelar</button><button class="whatsapp-form-submit" id="contactFormSubmit" type="submit">Enviar por WhatsApp</button></div>
    </form>
  </div>
</div>
<div class="belen-widget" id="belenWidget" aria-label="Luz, asistente virtual de Impresiones Ruiz">
  <div class="belen-nudge" id="belenNudge">👋 Hola, soy <b>Luz</b>.<br>Hablá conmigo sobre tu trabajo.</div>
  <button class="belen-launcher" id="belenLauncher" type="button" aria-label="Abrir a Luz, asistente virtual" aria-expanded="false"><img src="https://files2.heygen.ai/avatar/v3/75e0a87b7fd94f0981ff398b593dd47f_45570/preview_talk_4.webp" alt="Luz, asistente virtual de Impresiones Ruiz"></button>
  <section class="belen-panel" id="belenPanel" role="dialog" aria-modal="false" aria-labelledby="belenTitle">
    <header class="belen-head"><img src="https://files2.heygen.ai/avatar/v3/75e0a87b7fd94f0981ff398b593dd47f_45570/preview_talk_4.webp" alt=""><div><strong id="belenTitle">Luz</strong><span>Asistente virtual · Impresiones Ruiz</span></div><button class="belen-close" id="belenClose" type="button" aria-label="Cerrar Luz">×</button></header>
    <iframe class="belen-live-frame" id="belenLiveFrame" title="Luz, asistente virtual de Impresiones Ruiz" data-src="https://embed.liveavatar.com/v1/78e3a548-0725-4957-856e-d14b4e15c816?orientation=vertical" src="about:blank" allow="microphone; autoplay" allowfullscreen></iframe>
    <div class="belen-foot">Podés hablarle a Luz usando el micrófono.<button type="button" class="belen-quote-open" id="belenQuoteOpen">📄 Generar presupuesto PDF</button></div>
  </section>
</div>
<div class="rulito-prices-modal" id="rulitoPricesModal" role="dialog" aria-modal="true" aria-labelledby="rulitoPricesTitle">
  <div class="rulito-prices-card"><button class="rulito-price-close" type="button" data-rulito-close>Cerrar ✕</button><h2 id="rulitoPricesTitle">🧾 Precios de Impresiones Ruiz</h2><p>Estos son los precios actuales. Si necesitás otro trabajo, preguntame.</p>
    <div class="rulito-price-grid">
      <div class="rulito-price-group"><h3>Impresiones</h3><p>Color: <b>$1.500 ARS</b> por faz</p><p>Blanco y negro: <b>$1.000 ARS</b> por faz<p>Anillado: <b>$3.500 ARS</b></p><p>A4 autoadhesivo: <b>$10.000 ARS</b></p></div>
      <div class="rulito-price-group"><h3>Libros PDF</h3><p>B/N: <b>$800 ARS</b> por faz</p><p>Color: <b>$1.100 ARS</b> por faz</p><p>Anillado: <b>$3.500 ARS</b></p><p>Más de 5 ejemplares: precio especial</p></div>
      <div class="rulito-price-group"><h3>Fotos Mitsubishi · térmica premium</h3><p>Térmica premium · alta durabilidad; con buen cuidado, tus recuerdos pueden acompañar generaciones.</p><p>10×15: <b>$7.000 ARS</b> · 13×18: <b>$8.000 ARS</b></p><p>15×15: <b>$8.000 ARS</b> · 15×20: <b>$10.500 ARS</b></p><p>20×30: <b>$25.000 ARS</b> · A4: <b>$21.500 ARS</b></p></div>
      <div class="rulito-price-group"><h3>Fotos Inkjet · opción económica</h3><p>Opción económica no térmica · para uso temporal; la imagen puede perder calidad con el tiempo, sobre todo con luz, sol o humedad.</p><p>10×15: <b>$4.000 ARS</b> · 13×18: <b>$4.500 ARS</b></p><p>15×15: <b>$4.500 ARS</b> · 15×20: <b>$5.000 ARS</b></p><p>A4: <b>$7.500 ARS</b></p></div>
      <div class="rulito-price-group"><h3>Fotos Kodak · térmica premium</h3><p>Térmica premium · alta durabilidad; con buen cuidado, tus recuerdos pueden acompañar generaciones.</p><p>10×15: <b>$7.500 ARS</b> · 15×15: <b>$9.500 ARS</b></p><p>15×20: <b>$10.500 ARS</b></p></div>
      <div class="rulito-price-group"><h3>Polaroid Mitsubishi</h3><p>Individual: <b>$4.000 ARS</b></p><p>Pack de 4: <b>$12.000 ARS</b></p><p>Pack de 10: <b>$25.000 ARS</b></p><p>Medida: 8,5×10,5 cm</p></div>
      <div class="rulito-price-group"><h3>Almanaques</h3><p>5×8: <b>$2.500 ARS</b> · 9×6: <b>$3.000 ARS</b></p><p>A4: <b>$7.500 ARS</b> · A3: <b>$15.000 ARS</b> · A3+: <b>$18.000 ARS</b></p></div>
      <div class="rulito-price-group"><h3>Plastificado</h3><p>6,7×9,8 cm: <b>$1.500 ARS</b></p><p>7,6×11 cm: <b>$1.800 ARS</b></p><p>A4: <b>$2.500 ARS</b></p><p>Oficio: <b>$2.500 ARS</b></p><p>A3: <b>$4.500 ARS</b></p><p>Tira vertical de 4 fotos: <b>$7.500 ARS</b> · 7×19 cm</p><p>Diseños web: consultar según proyecto.</p></div>
    </div>
  </div>
</div>
<script>
(function(){
  function closeAll(){document.querySelectorAll('.ruiz-modal.is-open,.rulito-prices-modal.is-open,.whatsapp-form-modal.is-open').forEach(function(m){m.classList.remove('is-open')})}
  function openModal(id){closeAll();var m=document.getElementById(id);if(m)m.classList.add('is-open')}
  var pricesModal=document.getElementById('rulitoPricesModal');
  var whatsappModal=document.getElementById('whatsappFormModal');
  var whatsappForm=document.getElementById('whatsappQuoteForm');
  var contactChannel='whatsapp';
  var contactTitle=document.getElementById('whatsappFormTitle');
  var contactNote=document.getElementById('contactFormNote');
  var contactSubmit=document.getElementById('contactFormSubmit');
  function openContactForm(channel){
    contactChannel=channel||'whatsapp';closeAll();
    if(contactTitle)contactTitle.textContent=contactChannel==='telegram'?'✈️ Consultar por Telegram':'📲 Consultar por WhatsApp';
    if(contactNote)contactNote.textContent=contactChannel==='telegram'?'Si elegís un archivo, Telegram se abrirá con el mensaje y podrás adjuntarlo manualmente en el chat.':'Si elegís un archivo, WhatsApp se abrirá con tus datos y después podrás adjuntarlo tocando el clip 📎.';
    if(contactSubmit)contactSubmit.textContent=contactChannel==='telegram'?'Enviar por Telegram':'Enviar por WhatsApp';
    if(whatsappModal)whatsappModal.classList.add('is-open');
  }
  document.querySelectorAll('.send-option.whatsapp').forEach(function(b){b.addEventListener('click',function(e){e.preventDefault();openContactForm('whatsapp')})});
  document.querySelectorAll('.send-option.telegram').forEach(function(b){b.addEventListener('click',function(e){e.preventDefault();openContactForm('telegram')})});
  document.querySelectorAll('[data-whatsapp-close]').forEach(function(b){b.addEventListener('click',closeAll)});
  if(whatsappModal)whatsappModal.addEventListener('click',function(e){if(e.target===whatsappModal)closeAll()});
  if(whatsappForm)whatsappForm.addEventListener('submit',function(e){
    e.preventDefault();
    var nombre=document.getElementById('whatsappNombre').value.trim();
    var apellido=document.getElementById('whatsappApellido').value.trim();
    var celular=document.getElementById('whatsappCelular').value.trim();
    var producto=document.getElementById('whatsappProducto').value;
    var horario=document.getElementById('whatsappHorario').value;
    var detalle=document.getElementById('whatsappDetalle').value.trim()||'Sin detalles adicionales';
    var archivo=document.getElementById('whatsappArchivo').files[0];
    var archivoTexto=archivo?'Sí — '+archivo.name+' (lo adjunto en el chat)':'No';
    var mensaje=['Hola Impresiones Ruiz, quiero hacer una consulta.','*Nombre:* '+nombre+' '+apellido,'*Celular:* '+celular,'*Producto o trabajo:* '+producto,'*Detalles:* '+detalle,'*¿Adjunto archivo?:* '+archivoTexto,'*Horario para llamarme:* '+horario].join('\\n');
    if(contactChannel==='telegram'){
      try{if(navigator.clipboard)navigator.clipboard.writeText(mensaje)}catch(err){}
      window.open('https://t.me/imptaruiz?text='+encodeURIComponent(mensaje),'_blank','noopener');
    }else{
      window.open('https://wa.me/5493872101274?text='+encodeURIComponent(mensaje),'_blank','noopener');
    }
    closeAll();
  });
  var belenWidget=document.getElementById('belenWidget');
  var belenPanel=document.getElementById('belenPanel');
  var belenLauncher=document.getElementById('belenLauncher');
  var belenClose=document.getElementById('belenClose');
  var belenNudge=document.getElementById('belenNudge');
  var belenFrame=document.getElementById('belenLiveFrame');
  function toggleBelen(force){var open=typeof force==='boolean'?force:!belenPanel.classList.contains('is-open');if(open){belenPanel.classList.add('is-open');belenWidget.classList.add('belen-open');belenLauncher.setAttribute('aria-expanded','true');if(belenNudge)belenNudge.style.display='none';if(belenFrame&&belenFrame.getAttribute('src')==='about:blank'){window.setTimeout(function(){if(belenFrame.getAttribute('src')==='about:blank')belenFrame.src=belenFrame.getAttribute('data-src')},180)}}else{belenPanel.classList.remove('is-open');belenWidget.classList.remove('belen-open');belenLauncher.setAttribute('aria-expanded','false')}}
  if(belenLauncher)belenLauncher.addEventListener('click',function(){toggleBelen()});
  if(belenClose)belenClose.addEventListener('click',function(){toggleBelen(false)});
  if(belenNudge)belenNudge.addEventListener('click',function(){toggleBelen(true)});
  document.addEventListener('keydown',function(e){if(e.key==='Escape')toggleBelen(false)});
  var rulitoMessage=document.querySelector('.rulito-message');
  var rulitoMessages=[
    '👋 Hola, bienvenidos a Impresiones Ruiz',
    'Soy Rulito, tu asistente.',
    '🖨️ Impresión color: $1.500 ARS por faz',
    '📄 Blanco y negro: $1.000 ARS por faz',
    '📚 Libros PDF: desde $800 ARS por faz',
    '🔩 Anillado: $3.500 ARS',
    '🏷️ A4 autoadhesivo: $10.000 ARS por hoja',
    '📸 Mitsubishi 10×15: $7.000 ARS',
    '📸 Mitsubishi 13×18: $8.000 ARS',
    '📸 Mitsubishi 15×15: $8.000 ARS',
    '📸 Mitsubishi 15×20: $10.500 ARS',
    '📸 Mitsubishi 20×30: $25.000 ARS',
    '📸 Mitsubishi A4: $21.500 ARS',
    '🖼️ Inkjet 10×15: $4.000 ARS',
    '🖼️ Inkjet 13×18: $4.500 ARS',
    '🖼️ Inkjet 15×15: $4.500 ARS',
    '🖼️ Inkjet 15×20: $5.000 ARS',
    '🖼️ Inkjet A4: $7.500 ARS',
    '📷 Kodak 10×15: $7.500 ARS',
    '📷 Kodak 15×15: $9.500 ARS',
    '📷 Kodak 15×20: $10.500 ARS',
    '🖼️ Polaroid individual: $4.000 ARS · 8,5×10,5 cm',
    '🖼️ Polaroid pack de 4: $12.000 ARS',
    '🖼️ Polaroid pack de 10: $25.000 ARS',
    '📅 Almanaque 5×8: $2.500 ARS',
    '📅 Almanaque 9×6: $3.000 ARS',
    '📅 Almanaque A4: $7.500 ARS',
    '📅 Almanaque A3: $15.000 ARS',
    '📅 Almanaque A3+: $18.000 ARS',
    '🧊 Plastificado 6,7×9,8 cm: $1.500 ARS',
    '🧊 Plastificado 7,6×11 cm: $1.800 ARS',
    '🧊 Plastificado A4: $2.500 ARS',
    '🧊 Plastificado Oficio: $2.500 ARS',
    '🧊 Plastificado A3: $4.500 ARS',
    '🎞️ Tira vertical de 4 fotos: $7.500 ARS · 7×19 cm',
    '💻 Diseños web: consultar'
  ];
  var rulitoIndex=0;
  function nextRulitoMessage(){if(!rulitoMessage)return;rulitoIndex=(rulitoIndex+1)%rulitoMessages.length;rulitoMessage.classList.remove('rulito-pop');void rulitoMessage.offsetWidth;rulitoMessage.textContent=rulitoMessages[rulitoIndex];rulitoMessage.classList.add('rulito-pop')}
  document.querySelectorAll('.rulito-prices-btn').forEach(function(b){b.addEventListener('click',nextRulitoMessage)});
  if(rulitoMessage)window.setInterval(nextRulitoMessage,4200);
  document.querySelectorAll('[data-rulito-close]').forEach(function(b){b.addEventListener('click',closeAll)});
  if(pricesModal)pricesModal.addEventListener('click',function(e){if(e.target===pricesModal)closeAll()});
  document.querySelectorAll('[data-open-modal]').forEach(function(b){b.addEventListener('click',function(){openModal(b.getAttribute('data-open-modal'))})})
  document.querySelectorAll('[data-close-modal]').forEach(function(b){b.addEventListener('click',closeAll)})
  document.querySelectorAll('.ruiz-modal').forEach(function(m){m.addEventListener('click',function(e){if(e.target===m)closeAll()})})
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeAll()})
  /* Carrusel continuo, suave y lento para facilitar la lectura y los clics. */
  var priceTrack=document.querySelector('.price-track[data-three-slides="polaroid"]');
  if(priceTrack){
    priceTrack.style.animation='price-slide-four 60s ease-in-out infinite';
    priceTrack.style.transition='none';
  }
  /* Respaldo para teléfonos: si la mascota o la imagen recibe el toque,
     detectamos igualmente las dos zonas del botón Cómo llegar. */
  document.addEventListener('click',function(e){
    var c=document.querySelector('.canvas');if(!c)return;
    var r=c.getBoundingClientRect(),x=(e.clientX-r.left)/r.width,y=(e.clientY-r.top)/r.height;
    if(x>=.10&&x<=.90&&y>=.70&&y<=.83){
      e.preventDefault();e.stopPropagation();openModal(x<.43?'frontModal':'mapModal');
    }
  },true);
})();
</script>
'''
    quote_ui = '''
<style>
.quote-modal{display:none;position:fixed;inset:0;z-index:5000;background:rgba(3,16,36,.84);align-items:center;justify-content:center;padding:12px;font-family:Arial,sans-serif}.quote-modal.is-open{display:flex}.quote-card{position:relative;width:min(620px,96vw);max-height:90vh;overflow:auto;border-radius:18px;background:#fff;color:#071b3b;padding:20px}.quote-card h2{margin:0 45px 8px 0;font-size:21px}.quote-card p{color:#30465f;font-size:14px;line-height:1.4}.quote-close{position:absolute;right:12px;top:10px;border:0;border-radius:8px;background:#071b3b;color:white;padding:9px}.quote-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.quote-field{display:flex;flex-direction:column;gap:5px}.quote-field.full{grid-column:1/-1}.quote-field label,.quote-row label{font-size:13px;font-weight:bold}.quote-card input,.quote-card textarea,.quote-card select{width:100%;box-sizing:border-box;border:1px solid #8799ad;border-radius:8px;padding:10px;color:#071b3b;background:white;font:14px Arial}.quote-row{display:grid;grid-template-columns:1fr 96px 42px;gap:7px;align-items:end;margin:10px 0}.quote-row div{min-width:0}.quote-remove,.quote-add,.quote-submit{padding:11px;border:0;border-radius:8px;font-weight:bold;cursor:pointer}.quote-remove{background:#fee2e2;color:#991b1b}.quote-add{background:#d8edf0;color:#084b57}.quote-submit{background:#08713a;color:white;margin-top:14px}.quote-result{margin-top:12px;padding:12px;background:#eef5fc;color:#102b4b;border-radius:9px;line-height:1.45}.quote-result:empty{display:none}.quote-result a{color:#004c91;font-weight:bold}.quote-share-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}.quote-action{display:inline-flex;align-items:center;justify-content:center;padding:10px 12px;border:0;border-radius:8px;background:#075da9;color:white!important;text-decoration:none;font:700 13px Arial;cursor:pointer}.quote-action.quote-wa{background:#148743}.quote-action.quote-share{background:#5b45a8}.quote-error{color:#a31717}.quote-hint{font-size:12px;color:#334}.quote-unsupported{color:#8f1919;font-weight:bold}@media(max-width:620px){.quote-grid{grid-template-columns:1fr}.quote-field.full{grid-column:auto}.quote-row{grid-template-columns:minmax(0,1fr) 78px 38px}.quote-card{padding:15px}}
</style>
<div class="quote-modal" id="quoteModal" role="dialog" aria-modal="true" aria-labelledby="quoteTitle"><div class="quote-card"><button class="quote-close" type="button" id="quoteClose">Cerrar ✕</button><h2 id="quoteTitle">📄 Cotización de Impresiones Ruiz</h2><p>Elegí el servicio y la cantidad. El precio se calcula con el tarifario; Carlos confirma el pedido y la entrega.</p>
<form id="quoteForm"><div class="quote-grid"><div class="quote-field"><label for="quoteName">Tu nombre *</label><input id="quoteName" maxlength="80" required></div><div class="quote-field"><label for="quotePhone">Tu WhatsApp (opcional)</label><input id="quotePhone" type="tel" maxlength="30" placeholder="Tu número"></div><div class="quote-field full"><label for="quoteNote">Detalles del trabajo (opcional)</label><textarea id="quoteNote" maxlength="200" placeholder="Medidas, terminación o cuándo lo necesitás"></textarea></div></div><h3>Servicios y cantidades</h3><p class="quote-hint">Impresiones: indicá la cantidad total de caras impresas, no la cantidad de hojas. Doble faz cuenta dos caras por hoja.</p><p class="quote-hint">No incluyas datos sensibles. Cualquiera que tenga el enlace puede abrir el PDF. Puede dejar de estar disponible si reinicia el servidor.</p><div id="quoteRows"></div><button type="button" class="quote-add" id="quoteAdd">+ Agregar servicio</button><br><button type="submit" class="quote-submit">Calcular y generar PDF</button></form><div class="quote-result" id="quoteResult" aria-live="polite"></div></div></div>
<script>
(function(){
 const modal=document.getElementById('quoteModal'),open=document.getElementById('belenQuoteOpen'),close=document.getElementById('quoteClose'),rows=document.getElementById('quoteRows'),form=document.getElementById('quoteForm'),result=document.getElementById('quoteResult');
 const opts=[['','Elegí un servicio'],['Impresión A4 blanco y negro por faz','Impresión A4 blanco y negro · por faz'],['Impresión A4 color por faz','Impresión A4 color · por faz'],['Anillado','Anillado · por unidad'],['A4 autoadhesivo fotográfico','A4 autoadhesivo fotográfico · por hoja'],['Foto Mitsubishi 10x15','Foto Mitsubishi 10×15 · unidad'],['Foto Mitsubishi 13x18','Foto Mitsubishi 13×18 · unidad'],['Foto Mitsubishi 15x15','Foto Mitsubishi 15×15 · unidad'],['Foto Mitsubishi 15x20','Foto Mitsubishi 15×20 · unidad'],['Foto Mitsubishi 20x30','Foto Mitsubishi 20×30 · unidad'],['Foto Mitsubishi A4','Foto Mitsubishi A4 · unidad'],['Foto Kodak 10x15','Foto Kodak 10×15 · unidad'],['Foto Kodak 15x15','Foto Kodak 15×15 · unidad'],['Foto Kodak 15x20','Foto Kodak 15×20 · unidad'],['Foto Inkjet 10x15','Foto Inkjet 10×15 · unidad'],['Foto Inkjet 13x18','Foto Inkjet 13×18 · unidad'],['Foto Inkjet 15x15','Foto Inkjet 15×15 · unidad'],['Foto Inkjet 15x20','Foto Inkjet 15×20 · unidad'],['Foto Inkjet A4','Foto Inkjet A4 · unidad'],['Volantes','Volantes · 500 o 1.000 unidades'],['Tarjetas personales','Tarjetas personales · 50 o 100 unidades']];
 function addRow(){if(rows.children.length>=6){alert('Podés agregar hasta 6 servicios.');return}const row=document.createElement('div');row.className='quote-row';const a=document.createElement('div'),b=document.createElement('div'),sel=document.createElement('select'),qty=document.createElement('input'),remove=document.createElement('button');a.innerHTML='<label>Servicio</label>';b.innerHTML='<label>Cantidad</label>';opts.forEach(x=>sel.add(new Option(x[1],x[0])));sel.required=true;sel.setAttribute('aria-label','Servicio');qty.type='number';qty.min='1';qty.max='10000';qty.step='1';qty.value='1';qty.required=true;qty.setAttribute('aria-label','Cantidad');remove.type='button';remove.className='quote-remove';remove.setAttribute('aria-label','Quitar servicio');remove.textContent='×';remove.onclick=()=>row.remove();a.append(sel);b.append(qty);row.append(a,b,remove);rows.append(row)}
 [open,document.getElementById('quoteOpen'),document.getElementById('quoteOpenContact')].forEach(btn=>{if(btn)btn.onclick=()=>modal.classList.add('is-open')});close.onclick=()=>modal.classList.remove('is-open');modal.onclick=e=>{if(e.target===modal)modal.classList.remove('is-open')};document.getElementById('quoteAdd').onclick=addRow;addRow();
 form.onsubmit=async e=>{e.preventDefault();let items=[...rows.querySelectorAll('.quote-row')].map(r=>({descripcion:r.querySelector('select').value,cantidad:Number(r.querySelector('input').value)}));if(!items.length){result.textContent='Agregá al menos un servicio.';return}let payload={nombre:document.getElementById('quoteName').value.trim(),telefono:document.getElementById('quotePhone').value.trim(),nota:document.getElementById('quoteNote').value.trim(),items};result.textContent='Calculando…';try{let r=await fetch('/api/presupuesto',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}),d=await r.json();if(!r.ok||!d.ok)throw new Error(d.error||'No se pudo calcular.');result.replaceChildren();const title=document.createElement('strong');title.textContent='Presupuesto para revisar: $'+Number(d.total).toLocaleString('es-AR')+' ARS. Entrega y disponibilidad a confirmar.';result.append(title);const actions=document.createElement('div');actions.className='quote-share-actions';const openPdf=document.createElement('a');openPdf.href=d.pdf_url;openPdf.target='_blank';openPdf.rel='noopener noreferrer';openPdf.textContent='Abrir / descargar PDF';openPdf.className='quote-action';actions.append(openPdf);const share=document.createElement('button');share.type='button';share.textContent='Compartir PDF';share.className='quote-action quote-share';share.onclick=async()=>{try{const response=await fetch(d.pdf_url);if(!response.ok)throw new Error('No se pudo abrir el PDF');const blob=await response.blob();const file=new File([blob],'Presupuesto-'+d.quote_id+'.pdf',{type:'application/pdf'});const shareData={title:'Presupuesto Impresiones Ruiz',text:'Presupuesto '+d.quote_id+' · $'+Number(d.total).toLocaleString('es-AR')+' ARS. Entrega y disponibilidad a confirmar.',files:[file]};if(navigator.canShare&&navigator.canShare({files:[file]})&&navigator.share){await navigator.share(shareData);share.textContent='Compartir PDF'}else{const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=file.name;a.click();URL.revokeObjectURL(a.href);share.textContent='PDF descargado'} }catch(err){if(err.name==='AbortError')return;share.textContent='No se pudo compartir';}};actions.append(share);const msg='Hola, Impresiones Ruiz. Quiero revisar el presupuesto '+d.quote_id+' por $'+Number(d.total).toLocaleString('es-AR')+' ARS. PDF: '+d.pdf_url+' ¿Me confirman disponibilidad y entrega?';const wa=document.createElement('a');wa.href='https://wa.me/5493872101274?text='+encodeURIComponent(msg);wa.target='_blank';wa.rel='noopener noreferrer';wa.className='quote-action quote-wa';wa.textContent='Consultar por WhatsApp';actions.append(wa);if(payload.telefono){const digits=payload.telefono.replace(/[^0-9]/g,'').replace(/^00/,'').replace(/^0/,'');let customerPhone=digits;if(digits.length===10)customerPhone='549'+digits;else if(digits.length===11&&digits.startsWith('9'))customerPhone='54'+digits;const customerMsg='Hola, te comparto el presupuesto '+d.quote_id+' de Impresiones Ruiz por $'+Number(d.total).toLocaleString('es-AR')+' ARS. PDF: '+d.pdf_url+'\\nEntrega y disponibilidad a confirmar.';const customerWa=document.createElement('a');customerWa.href='https://wa.me/'+encodeURIComponent(customerPhone)+'?text='+encodeURIComponent(customerMsg);customerWa.target='_blank';customerWa.rel='noopener noreferrer';customerWa.className='quote-action quote-wa';customerWa.textContent='Abrir WhatsApp del cliente';actions.append(customerWa)}result.append(actions);const note=document.createElement('p');note.textContent='“Compartir PDF” abre las opciones de tu teléfono para elegir WhatsApp y adjuntar el archivo. El enlace a WhatsApp prepara el mensaje al número indicado; revisá y confirmá el envío allí. El presupuesto no se envió ni confirma el pedido.';result.append(note)}catch(err){result.textContent=err.message+' Para otros trabajos, consultanos por WhatsApp.'}};
})();</script>
'''
    # El template vigente trae su propio modal anterior. Reemplazar ese bloque,
    # sin dejar IDs duplicados ni dos formularios y handlers compitiendo.
    legacy_start = html.find('<style>\n.belen-quote-open{')
    legacy_end_marker = '</script>'
    if legacy_start >= 0:
        legacy_end = html.find(legacy_end_marker, legacy_start)
        if legacy_end < 0 or 'id="quoteModal"' not in html[legacy_start:legacy_end]:
            app.logger.error("No se pudo identificar el formulario antiguo de presupuestos")
        else:
            html = html[:legacy_start] + quote_ui + html[legacy_end + len(legacy_end_marker):]
    else:
        html = html.replace('</body>', quote_ui + '</body>', 1)
    html = html.replace('</body>', location_ui + '</body>', 1)
    # Replace the poster/carousel with a lightweight, always-visible price list.
    html = re.sub(r'<img class="reference"[^>]*>', '<header class="fast-header"><p>IMPRESIONES RUIZ · SALTA</p><h1>Precios claros, impresión fácil</h1><p>Elegí tu trabajo y consultanos por WhatsApp.</p></header>', html, count=1)
    static_prices = r'''<section class="prices-overlay fast-prices" aria-label="Lista de precios de Impresiones Ruiz">
      <p class="price-note">Precios expresados en pesos argentinos (ARS).</p>
      <section class="price-group"><h2>🖨️ Impresiones y libros PDF</h2><div class="price-list"><p><span>Impresión color · por faz</span><b>$1.500</b></p><p><span>Blanco y negro · por faz</span><b>$1.000</b></p><p><span>Anillado</span><b>$3.500</b></p><p><span>A4 autoadhesivo fotográfico · por hoja</span><b>$10.000</b></p><p><span>Libro PDF B/N · por faz</span><b>$800</b></p><p><span>Libro PDF color · por faz</span><b>$1.100</b></p><p><span>Anillado de libro PDF</span><b>$4.000</b></p></div><small>Más de 5 ejemplares: precio especial.</small></section>
      <section class="price-group"><h2>📸 Fotos Mitsubishi · térmica premium</h2><small>Térmica premium · alta durabilidad; con buen cuidado, tus recuerdos pueden acompañar generaciones.</small><div class="price-list"><p><span>10×15 cm</span><b>$7.000</b></p><p><span>13×18 cm</span><b>$8.000</b></p><p><span>15×15 cm</span><b>$8.000</b></p><p><span>15×20 cm</span><b>$10.500</b></p><p><span>20×30 cm</span><b>$25.000</b></p><p><span>A4</span><b>$21.500</b></p></div></section>
      <section class="price-group"><h2>📷 Fotos Inkjet · opción económica</h2><small>Opción económica no térmica · para uso temporal; la imagen puede perder calidad con el tiempo, sobre todo con luz, sol o humedad.</small><div class="price-list"><p><span>10×15 cm</span><b>$4.000</b></p><p><span>13×18 cm</span><b>$4.500</b></p><p><span>15×15 cm</span><b>$4.500</b></p><p><span>15×20 cm</span><b>$5.000</b></p><p><span>A4</span><b>$7.500</b></p></div></section>
      <section class="price-group"><h2>📷 Fotos Kodak · térmica premium</h2><small>Térmica premium · alta durabilidad; con buen cuidado, tus recuerdos pueden acompañar generaciones.</small><div class="price-list"><p><span>10×15 cm</span><b>$7.500</b></p><p><span>15×15 cm</span><b>$9.500</b></p><p><span>15×20 cm</span><b>$10.500</b></p></div></section>
      <section class="price-group"><h2>🖼️ Polaroid Mitsubishi · 8,5×10,5 cm</h2><div class="price-list"><p><span>Individual</span><b>$4.000</b></p><p><span>Pack de 4</span><b>$12.000</b></p><p><span>Pack de 10</span><b>$25.000</b></p></div></section>
      <section class="price-group"><h2>🧊 Plastificado · por hoja</h2><div class="price-list"><p><span>6,7×9,8 cm</span><b>$1.500</b></p><p><span>7,6×11 cm</span><b>$1.800</b></p><p><span>A4</span><b>$2.500</b></p><p><span>Oficio</span><b>$2.500</b></p><p><span>A3</span><b>$4.500</b></p></div></section>
      <section class="price-group"><h2>📅 Almanaques · por unidad, diseño preparado</h2><div class="price-list"><p><span>5×8 cm</span><b>$2.500</b></p><p><span>9×6 cm</span><b>$3.000</b></p><p><span>A4</span><b>$7.500</b></p><p><span>A3</span><b>$15.000</b></p><p><span>A3+</span><b>$18.000</b></p></div></section>
      <section class="price-group"><h2>🎞️ Tira de 4 fotos · aprox. 7×19 cm</h2><div class="price-list"><p><span>1 tira</span><b>$7.500</b></p><p><span>2 tiras</span><b>$10.000</b></p><p><span>Diseño especial</span><b>$7.500</b></p></div></section>
      <section class="price-group"><h2>📄 Volantes</h2><div class="price-list"><p><span>500 unidades · $180 c/u</span><b>$90.000</b></p><p><span>1.000 unidades · $170 c/u</span><b>$170.000</b></p></div></section>
      <section class="price-group"><h2>💳 Tarjetas · 5×8 cm</h2><div class="price-list"><p><span>50 unidades · mate 300 g, una faz</span><b>$45.000</b></p><p><span>100 unidades · mate 300 g, una faz</span><b>$80.000</b></p></div><small>Impresión a color o blanco y negro.</small></section>
      <section class="price-group"><h2>🌐 Catálogos y proyectos web</h2><p class="ask-price">Consultar</p></section>
      <nav class="fast-actions" aria-label="Contacto y ubicación"><button type="button" class="action-wa" onclick="document.querySelector('.send-option.whatsapp').click()">WhatsApp · Consultar</button><button type="button" class="action-tg" onclick="document.querySelector('.send-option.telegram').click()">Telegram</button><button type="button" data-open-modal="mapModal">📍 Cómo llegar · Chacabuco 470</button><button type="button" data-open-modal="frontModal">Ver frente del local</button><button type="button" onclick="document.getElementById('trabajos-web').classList.add('open')">Ver catálogos digitales</button></nav>
    </section>'''
    html = re.sub(r'<section class="prices-overlay".*?(?=<div class="send-carousel")', static_prices + '\n    ', html, count=1, flags=re.S)
    html = html.replace('<iframe class="belen-live-frame" id="belenLiveFrame"', '<iframe loading="lazy" class="belen-live-frame" id="belenLiveFrame"')
    html = html.replace('<img class="belen-head"', '<img loading="lazy" class="belen-head"')
    html = html.replace('href=""','href=""')
    fast_style = """<style>
    html,body{margin:0;background:#f4f7fb;color:#10243c;font-family:Arial,sans-serif}body{display:block}.canvas{width:100%;max-width:820px!important;margin:0 auto!important;padding:0 14px 24px}.reference{display:none}.fast-header{margin:0 -14px 14px;padding:22px 18px 18px;background:#08264c;color:#fff}.fast-header p{margin:0 0 7px;font-size:12px;font-weight:800;letter-spacing:.1em}.fast-header h1{margin:0;font-size:clamp(25px,7vw,38px);line-height:1.05}.fast-header p:last-child{margin:8px 0 0;font-size:14px;letter-spacing:0;font-weight:500}.prices-overlay.fast-prices{position:static;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;width:100%;height:auto;overflow:visible;border-radius:0;background:transparent}.price-note{grid-column:1/-1;margin:0;padding:10px 12px;border-radius:10px;background:#e5edf7;color:#344a63;font-size:13px;font-weight:700}.price-group{min-width:0;padding:13px;border:1px solid #dce5ef;border-radius:13px;background:white;box-shadow:0 2px 7px #0c2c5010}.price-group h2{margin:0 0 10px;color:#12345a;font-size:16px;line-height:1.25}.price-group small{font-size:12px;color:#52657c}.price-list{display:grid;gap:1px}.price-list p{display:flex;justify-content:space-between;align-items:start;gap:8px;margin:0;padding:7px 0;border-bottom:1px solid #edf1f5;font-size:13px;line-height:1.25}.price-list p:last-child{border:0}.price-list span{color:#354960}.price-list b{white-space:nowrap;color:#075da9;font-size:14px}.ask-price{margin:0;color:#075da9;font-size:19px;font-weight:900}.fast-actions{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:9px;padding:5px 0}.fast-actions a,.fast-actions button{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:10px 14px;border:0;border-radius:10px;color:#fff;text-decoration:none;font:700 14px Arial;cursor:pointer}.action-wa{background:#149447}.action-tg{background:#1789cf}.fast-actions button{background:#183c65}.visit-counter{color:#28435f}.mascota-float{display:none!important}.send-carousel{display:block!important;position:fixed!important;z-index:1001!important;right:12px!important;left:auto!important;top:50%!important;bottom:auto!important;transform:translateY(-50%)!important;width:62px!important;height:auto!important;padding:7px!important;border:1px solid rgba(255,255,255,.9)!important;border-radius:38px!important;background:rgba(255,255,255,.94)!important;box-shadow:0 7px 20px rgba(7,27,59,.25)!important;backdrop-filter:blur(8px)!important}.send-carousel .send-track{display:flex!important;flex-direction:column!important;align-items:center!important;gap:9px!important;width:100%!important;height:auto!important;animation:none!important}.send-carousel .send-option{display:flex!important;align-items:center!important;justify-content:center!important;width:48px!important;height:48px!important;min-height:48px!important;padding:0!important;border-radius:50%!important;font:0/0 Arial!important}.send-carousel .send-option span{display:none!important}.float-contact .luz{display:none!important}.belen-widget{position:fixed!important;right:12px!important;left:auto!important;top:calc(50% - 105px)!important;bottom:auto!important;transform:none!important;display:block!important;margin:0!important;z-index:1002!important}.belen-launcher{width:48px!important;height:48px!important}.belen-nudge{position:absolute!important;right:56px!important;left:auto!important;bottom:5px!important;top:auto!important;width:150px!important;margin:0!important}.belen-panel{position:fixed!important;z-index:1003!important;right:68px!important;left:auto!important;top:auto!important;bottom:calc(50% + 58px)!important;height:min(560px,calc(50vh - 65px))!important;transform:none!important}.location-split{display:none!important}.ruiz-modal iframe{loading:lazy}
    @media(max-width:560px){.canvas{padding:0 10px 20px}.fast-header{margin:0 -10px 10px;padding:19px 14px}.prices-overlay.fast-prices{grid-template-columns:1fr;gap:8px}.price-group{padding:12px}.price-group h2{font-size:15px}.price-list p{font-size:13px}.price-list b{font-size:14px}.fast-actions{display:grid;grid-template-columns:1fr 1fr}.fast-actions>*{width:100%}.fast-actions button:last-child{grid-column:1/-1}.belen-widget{align-items:center}.belen-nudge{max-width:175px}}
    @media(prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;scroll-behavior:auto!important}}
    </style>"""
    print_identity_style = """<style>
    /* Impresiones Ruiz: identidad de gráfica, construida en CSS para no sumar imágenes ni requests. */
    html,body{background:#f2f0e9;color:#142238}
    .fast-header{position:relative;isolation:isolate;overflow:hidden;background:radial-gradient(circle at 92% 12%,#ffffff1f 0 2px,transparent 2.8px) 0 0/14px 14px,linear-gradient(118deg,#102b4a 0%,#163b61 60%,#0c2441 100%);padding:28px 22px 24px;border-radius:0 0 18px 18px;box-shadow:0 8px 22px #10243c24}
    .fast-header:after{content:"";position:absolute;left:0;right:0;bottom:0;height:7px;background:linear-gradient(90deg,#04a6d2 0 25%,#ec315b 25% 50%,#f4c533 50% 75%,#202c3c 75%)}
    .fast-header:before{content:"✳";position:absolute;right:20px;top:6px;color:#ffffff18;font-size:96px;line-height:1;font-weight:900;z-index:-1}
    .fast-header p:first-child{display:inline-block;margin:0 0 11px;padding:6px 9px;border:1px solid #ffffff50;border-radius:4px;background:#ffffff12;font-size:11px;letter-spacing:.17em}
    .fast-header h1{max-width:620px;font-weight:900;letter-spacing:-.035em;text-shadow:0 2px 0 #0002}
    .fast-header p:last-child{max-width:480px;color:#e3edf5}
    .price-note{background:#fff8dc;border:1px solid #f0df9b;border-left:4px solid #efc433;color:#39495c}
    .price-group{position:relative;border:1px solid #d9dedf;border-radius:12px;background:linear-gradient(145deg,#fff 0%,#fff 80%,#faf9f5 100%);box-shadow:0 4px 12px #132b4510;transition:transform .18s ease,box-shadow .18s ease}
    .price-group h2{padding-bottom:8px;border-bottom:2px solid #e6ebef;color:#15375a;font-weight:800}
    .price-group h2:first-letter{color:#e73b64}
    .price-list b{color:#0a679e;font-size:15px;font-weight:900}
    .fast-actions{margin-top:2px}
    @media(min-width:561px){.fast-header{padding-left:26px;padding-right:26px}.price-group:hover{transform:translateY(-2px);box-shadow:0 8px 18px #132b4519}}
    @media(max-width:560px){.fast-header{padding-top:22px;padding-bottom:22px;border-radius:0 0 14px 14px}.fast-header:before{right:12px;top:4px;font-size:76px}.fast-header h1{max-width:310px}.price-group{border-radius:11px}.price-list b{font-size:15px}}
    @media(prefers-reduced-motion:reduce){.price-group{transition:none}}
    </style>"""
    luz_mobile_style = """<style>@media(max-width:560px){.belen-panel,.belen-panel.is-open{position:fixed!important;inset:8px!important;right:8px!important;left:8px!important;top:8px!important;bottom:8px!important;width:auto!important;max-width:none!important;height:auto!important;max-height:none!important;transform:none!important;border-radius:16px!important;z-index:1100!important}.belen-live-frame{flex:1 1 auto!important;min-height:0!important;height:auto!important;width:100%!important}.belen-head{flex:0 0 auto!important;padding:10px 12px!important}.belen-foot{flex:0 0 auto!important}}</style>"""
    html = html.replace("</head>", fast_style + print_identity_style + luz_mobile_style + "</head>", 1)
    html = html.replace('<link rel="preload" as="image" href="">','')
    html = html.replace('<link rel="preload" as="image" href="">','')
    html = re.sub(r'(<img class="web-card[^>]*)(>)', r'\1 loading="lazy"\2', html)
    html = html.replace('<img src="https://files2.heygen.ai/avatar/v3/75e0a87b7fd94f0981ff398b593dd47f_45570/preview_talk_4.webp"', '<img loading="lazy" src="https://files2.heygen.ai/avatar/v3/75e0a87b7fd94f0981ff398b593dd47f_45570/preview_talk_4.webp"')
    social_preview = """
<link rel="icon" type="image/png" href="https://volante-server.onrender.com/static/imprenta-ruiz-favicon.png">
<meta name="theme-color" content="#071b3b">
<meta property="og:type" content="website">
<meta property="og:title" content="Impresiones Ruiz">
<meta property="og:description" content="Mirá los servicios y precios de Impresiones Ruiz. Abrí el catálogo online.">
<meta property="og:image" content="https://volante-server.onrender.com/static/impresiones-ruiz-preview-v5.jpg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:url" content="https://volante-server.onrender.com/impresiones-ruiz">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="https://volante-server.onrender.com/static/impresiones-ruiz-preview-v5.jpg">
"""
    # Fecha y horario local de atención, siempre en la zona horaria de Salta.
    ahora_salta = datetime.now(ZoneInfo("America/Argentina/Salta"))
    dias_es = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    meses_es = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
    fecha_salta = f"{dias_es[ahora_salta.weekday()]}, {ahora_salta.day} de {meses_es[ahora_salta.month - 1]} de {ahora_salta.year} · Salta, Argentina"
    horario_visitas = '''<section class="ruiz-hours" aria-label="Fecha y horarios de atención" style="max-width:820px;margin:18px auto 8px;padding:16px 18px;text-align:center;border:1px solid #dce5ef;border-radius:14px;background:#fff;color:#18324d;font:14px/1.55 Arial,sans-serif;box-shadow:0 2px 7px #0c2c5010"><strong style="display:block;font-size:15px">{fecha_salta}</strong><span style="display:block;margin-top:7px"><b>Horario de atención</b><br>Lunes a viernes: 16:30 a 22:30<br>Sábados y domingos: 10:30 a 22:30<br>Días feriados: 10:30 a 22:30</span></section>'''.format(fecha_salta=fecha_salta)
    html = html.replace('<footer class="visit-counter"', horario_visitas + '<footer class="visit-counter"', 1)
    html = html.replace('<span>Visitas a la página</span>', '<span>Visitas registradas · hoy / total</span>', 1)
    html = html.replace('alt="Contador de visitas: hoy y total"', 'alt="Visitas registradas hoy y visitas acumuladas"', 1)
    return html.replace("</head>", social_preview + "</head>", 1)


@app.route("/imprenta-ruiz/subir-video", methods=["GET", "POST"])
def imprenta_ruiz_subir_video():
    """Carga temporal de videos del muñeco para procesarlos desde Render."""
    upload_dir = Path(app.static_folder) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    mensaje = ""
    enlace = ""
    if request.method == "POST":
        if request.content_length and request.content_length > 150 * 1024 * 1024:
            mensaje = "El video supera el límite de 150 MB."
        else:
            # Algunos teléfonos envían el archivo con otro nombre de campo o sin
            # nombre visible; aceptamos igualmente el primer archivo de video.
            video = request.files.get("video")
            if not video and request.files:
                video = next(iter(request.files.values()))
            nombre = secure_filename(video.filename or "video.mp4") if video else ""
            extensiones = {".mp4", ".mov", ".webm", ".m4v", ".avi", ".mkv", ".webp"}
            extension = Path(nombre).suffix.lower()
            mime = (video.mimetype or "") if video else ""
            if extension not in extensiones and mime.startswith("video/"):
                extension = ".mp4"
            if not video or extension not in extensiones:
                mensaje = "Elegí un video MP4, MOV, WEBM, M4V, AVI, MKV o una imagen WEBP animada."
            else:
                destino = upload_dir / f"ruiz_video_{uuid.uuid4().hex}{extension}"
                video.save(destino)
                enlace = url_for("static", filename=f"uploads/{destino.name}", _external=True)
                mensaje = "Video cargado correctamente."
    return f'''<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Subir video — Imprenta Ruiz</title><style>body{{margin:0;background:#071b3b;font-family:Arial,sans-serif;color:#071b3b;display:grid;place-items:center;min-height:100vh;padding:18px;box-sizing:border-box}}main{{width:min(520px,100%);background:#fff;border-radius:22px;padding:24px;box-shadow:0 18px 50px #0006}}h1{{margin:0 0 8px;font-size:25px}}p{{color:#4d5b6b;line-height:1.45}}input{{width:100%;padding:14px;border:2px dashed #168bb1;border-radius:14px;box-sizing:border-box;background:#f1fbff;margin:12px 0 16px}}button{{width:100%;border:0;border-radius:14px;padding:14px;background:#087c9a;color:#fff;font-weight:900;font-size:16px;cursor:pointer}}.ok{{margin-top:16px;padding:13px;border-radius:12px;background:#e7f8ee;color:#146b3c;font-weight:800;word-break:break-word}}a{{color:#075fa8}}</style></head><body><main><h1>🎬 Subir video del muñeco</h1><p>Elegí el video desde tu celular. Podés subir MP4 o MOV de hasta 150 MB. Después de cargarlo, copiá el enlace y mandámelo por este chat.</p><form method="post" enctype="multipart/form-data"><input type="file" name="video" accept="video/*,.mp4,.mov,.webm,.m4v,.avi,.mkv" required><button type="submit">Subir video</button></form>{f"<div class='ok'>{mensaje}<br><a href='{enlace}' target='_blank'>Abrir o descargar el video</a></div>" if enlace else (f"<div class='ok'>{mensaje}</div>" if mensaje else "")}</main></body></html>'''

@app.route("/health")
def health():
    """Healthcheck para Render."""
    has_key = bool(TOGETHER_API_KEY)
    return jsonify({
        "status": "ok",
        "together_key_configured": has_key,
        "model": FLUX_MODEL,
        "image_size": f"{IMG_WIDTH}x{IMG_HEIGHT}",
    })


# ---------------------------------------------------------------------------
# Construcción del prompt
# ---------------------------------------------------------------------------
def construir_prompt(datos: dict) -> str:
    """
    Construye un prompt detallado en inglés para FLUX a partir de los datos
    del formulario del volante.
    """
    partes = []

    tipo_key = datos.get("tipo", "comercio")
    tipo_en = TIPO_MAP.get(tipo_key, TIPO_MAP["comercio"])
    tipo_es = datos.get("tipo_label", tipo_key)

    # Estilo general del volante
    color_pref = datos.get("color", "color")
    color_en = COLOR_MAP.get(color_pref, COLOR_MAP["color"])

    partes.append(
        f"Professional promotional flyer design, {tipo_en}. "
        f"{color_en}. "
        f"Vertical poster layout, A5 portrait format. "
        f"High-quality graphic design, clean modern aesthetic, "
        f"professional typography, eye-catching visual composition."
    )

    # Nombre del negocio
    nombre = datos.get("nombre", "").strip()
    if nombre:
        partes.append(
            f'The flyer prominently features the business name "{nombre}" '
            f'as the main headline at the top, in large bold elegant typography.'
        )

    # Slogan
    slogan = datos.get("slogan", "").strip()
    if slogan:
        partes.append(
            f'Include the tagline "{slogan}" below the business name '
            f'in a smaller elegant font.'
        )

    # Productos / precios
    productos = datos.get("productos", "").strip()
    if productos:
        partes.append(
            f'Display the following text content as a menu or product list '
            f'on the flyer: "{productos}". '
            f'Format as a clean readable list with prices aligned.'
        )

    # Contacto — WhatsApp
    whatsapp = datos.get("whatsapp", "").strip()
    if whatsapp:
        partes.append(
            f'Include a green WhatsApp contact icon with the number "{whatsapp}" '
            f'in the contact section at the bottom.'
        )

    # Contacto — Telegram
    telegram = datos.get("telegram", "").strip()
    if telegram:
        partes.append(
            f'Include a blue Telegram contact icon with the handle "{telegram}" '
            f'in the contact section.'
        )

    # Dirección
    direccion = datos.get("direccion", "").strip()
    if direccion:
        partes.append(
            f'Include the address "{direccion}" with a small location pin icon '
            f'in the footer area.'
        )

    # Instagram
    instagram = datos.get("instagram", "").strip()
    if instagram:
        handle = instagram if instagram.startswith("@") else f"@{instagram}"
        partes.append(
            f'Include an Instagram social media icon with the handle "{handle}" '
            f'in the social media section.'
        )

    # Facebook
    facebook = datos.get("facebook", "").strip()
    if facebook:
        partes.append(
            f'Include a Facebook social media icon with the page "{facebook}" '
            f'in the social media section.'
        )

    # TikTok
    tiktok = datos.get("tiktok", "").strip()
    if tiktok:
        handle = tiktok if tiktok.startswith("@") else f"@{tiktok}"
        partes.append(
            f'Include a TikTok social media icon with the handle "{handle}" '
            f'in the social media section.'
        )

    # Indicaciones de composición final
    partes.append(
        "The flyer should have a clear visual hierarchy: "
        "business name at top as headline, "
        "tagline below, "
        "product list or menu in the center body, "
        "contact information with icons in the lower section, "
        "social media icons in the footer. "
        "Make sure all text is clearly legible and well-spaced. "
        "The design should look professional and ready to print."
    )

    # Preferencia de color específica
    if color_pref == "byn":
        partes.append("Strictly black, white and grey tones only. No colors.")
    elif color_pref == "combinado":
        partes.append(
            "Use a tasteful combination of a bold primary color "
            "with neutral tones for a striking two-tone effect."
        )
    elif color_pref == "color":
        partes.append(
            "Use vibrant, eye-catching colors appropriate for the business type."
        )

    # Acento de marca si es comercio general o servicios
    if tipo_key in ("comercio", "servicios", "otro"):
        partes.append(
            "Consider using dark navy blue and warm orange/gold as accent colors "
            "for a professional trustworthy look."
        )

    return " ".join(partes)


# ---------------------------------------------------------------------------
# Generación de imagen con Together AI
# ---------------------------------------------------------------------------
@app.route("/generate", methods=["POST"])
def generate():
    """
    Recibe los datos del formulario en JSON, construye un prompt detallado,
    llama a Together AI (FLUX) y devuelve la imagen generada en base64.
    """
    datos = request.get_json(force=True, silent=True)
    if not datos:
        return jsonify({"error": "Datos inválidos"}), 400

    # Validar campos mínimos
    nombre = (datos.get("nombre") or "").strip()
    whatsapp = (datos.get("whatsapp") or "").strip()
    if not nombre:
        return jsonify({"error": "El nombre del negocio es obligatorio"}), 400
    if not whatsapp:
        return jsonify({"error": "El WhatsApp es obligatorio"}), 400

    prompt = construir_prompt(datos)

    # ---------------------------------------------------------------------------
    # Generación de imagen via Pollinations.AI (gratuito, sin API key)
    # GET https://image.pollinations.ai/prompt/{prompt}?width=W&height=H&model=flux&nologo=true
    # ---------------------------------------------------------------------------
    import urllib.parse
    prompt_encoded = urllib.parse.quote(prompt)
    pollinations_url = (
        f"https://image.pollinations.ai/prompt/{prompt_encoded}"
        f"?width={IMG_WIDTH}&height={IMG_HEIGHT}&model=flux&nologo=true&seed={hash(prompt) % 99999}"
    )

    try:
        resp = requests.get(pollinations_url, timeout=90, stream=True)
    except requests.exceptions.Timeout:
        return jsonify({"error": "La generación de la imagen tardó demasiado. Intentá de nuevo."}), 504
    except requests.exceptions.RequestException as e:
        return jsonify({"error": f"Error de conexión con el servicio de IA: {str(e)}"}), 502

    if resp.status_code != 200:
        return jsonify({"error": f"Error del servicio de IA (HTTP {resp.status_code}). Intentá de nuevo."}), 502

    image_b64 = base64.b64encode(resp.content).decode("utf-8")

    return jsonify({
        "image": image_b64,
        "prompt": prompt,
    })


# ---------------------------------------------------------------------------
# Información del volante para WhatsApp
# ---------------------------------------------------------------------------
@app.route("/resumen", methods=["POST"])
def resumen():
    """
    Construye el mensaje de WhatsApp con todos los datos del formulario
    para enviar a Imprenta Ruiz.
    """
    datos = request.get_json(force=True, silent=True) or {}

    tipo_key = datos.get("tipo", "comercio")
    tipo_label = datos.get("tipo_label") or TIPO_MAP.get(tipo_key, tipo_key)
    icono = TIPO_ICONO.get(tipo_key, "✏️")

    lineas = [f"🖨️ *NUEVO VOLANTE PARA IMPRIMIR* 🖨️", ""]
    lineas.append(f"{icono} *Tipo:* {tipo_label}")
    lineas.append("")

    nombre = (datos.get("nombre") or "").strip()
    if nombre:
        lineas.append(f"🏪 *Negocio:* {nombre}")

    slogan = (datos.get("slogan") or "").strip()
    if slogan:
        lineas.append(f"💬 *Slogan:* {slogan}")

    productos = (datos.get("productos") or "").strip()
    if productos:
        lineas.append(f"📝 *Productos/Precios:*")
        lineas.append(productos)

    lineas.append("")

    whatsapp = (datos.get("whatsapp") or "").strip()
    if whatsapp:
        lineas.append(f"📱 *WhatsApp:* {whatsapp}")

    telegram = (datos.get("telegram") or "").strip()
    if telegram:
        lineas.append(f"✈️ *Telegram:* {telegram}")

    direccion = (datos.get("direccion") or "").strip()
    if direccion:
        lineas.append(f"📍 *Dirección:* {direccion}")

    # Redes sociales
    redes = []
    instagram = (datos.get("instagram") or "").strip()
    if instagram:
        handle = instagram if instagram.startswith("@") else f"@{instagram}"
        redes.append(f"Instagram: {handle}")
    facebook = (datos.get("facebook") or "").strip()
    if facebook:
        redes.append(f"Facebook: {facebook}")
    tiktok = (datos.get("tiktok") or "").strip()
    if tiktok:
        handle = tiktok if tiktok.startswith("@") else f"@{tiktok}"
        redes.append(f"TikTok: {handle}")
    if redes:
        lineas.append(f"🔗 *Redes:* {' · '.join(redes)}")

    color = (datos.get("color") or "").strip()
    if color:
        color_label = {
            "color": "A color",
            "byn": "Blanco y negro",
            "combinado": "Combinado",
        }.get(color, color)
        lineas.append(f"🎨 *Estilo:* {color_label}")

    lineas.append("")
    lineas.append("✅ *Ya aprobé el diseño, quiero imprimirlo*")

    mensaje = "\n".join(lineas)
    return jsonify({"mensaje": mensaje})


# ---------------------------------------------------------------------------
# Foto carnet 4x4
# ---------------------------------------------------------------------------
@app.route("/menu")
def menu_page():
    """Página del generador de menú digital profesional."""
    return render_template("menu.html", imprenta_wpp=IMPRENTA_WHATSAPP)


@app.route("/panel")
def panel_page():
    """Panel del encargado para ver y avanzar comandas por estado."""
    return render_template("panel.html")

@app.route("/qr-mesas")
@app.route("/qr")
def qr_mesas_page():
    """Hoja imprimible con un QR diferente para cada mesa."""
    base_url = request.url_root.rstrip("/")
    return render_template("qr_mesas.html", base_url=base_url)

@app.route("/api/pedidos", methods=["GET", "POST"])
def pedidos_api():
    if request.method == "GET":
        estado = request.args.get("estado")
        with sqlite3.connect(PEDIDOS_DB) as db:
            db.row_factory = sqlite3.Row
            if estado:
                rows = db.execute("SELECT * FROM pedidos WHERE estado=? ORDER BY id DESC", (estado,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM pedidos ORDER BY id DESC LIMIT 100").fetchall()
        return jsonify([pedido_dict(r) for r in rows])

    data = request.get_json(silent=True) or {}
    mesa = str(data.get("mesa", "")).strip()
    items = data.get("items") or []
    if not mesa or not items:
        return jsonify(ok=False, error="Falta mesa o productos"), 400
    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(PEDIDOS_DB) as db:
        cur = db.execute("""INSERT INTO pedidos
            (mesa,tipo,items,total,observaciones,estado,creado)
            VALUES (?,?,?,?,?,?,?)""", (
                mesa, str(data.get("tipo", "nuevo")), json.dumps(items, ensure_ascii=False),
                int(data.get("total", 0) or 0), str(data.get("observaciones", "")),
                "nuevo", ahora))
        db.commit()
        pedido_id = cur.lastrowid
    return jsonify(ok=True, id=pedido_id, estado="nuevo", creado=ahora)

@app.route("/api/pedidos/<int:pedido_id>", methods=["PATCH"])
def actualizar_pedido(pedido_id):
    data = request.get_json(silent=True) or {}
    estado = str(data.get("estado", "")).strip()
    permitidos = {"nuevo", "preparando", "listo", "entregado", "cancelado"}
    if estado not in permitidos:
        return jsonify(ok=False, error="Estado no válido"), 400
    with sqlite3.connect(PEDIDOS_DB) as db:
        db.execute("UPDATE pedidos SET estado=? WHERE id=?", (estado, pedido_id))
        db.commit()
    return jsonify(ok=True, id=pedido_id, estado=estado)

@app.route("/cumple")
def cumple_page():
    """Página del generador de invitación digital de cumpleaños."""
    return render_template("cumple.html")


# Prompts FLUX por temática
CUMPLE_PROMPTS = {
    "Spiderman":   "Spiderman hero illustration, dynamic pose swinging between buildings, comic book style, vibrant red and blue, dramatic lighting, no text, cinematic",
    "Frozen":      "Elsa from Frozen, magical ice powers, snowflakes swirling, blue and white palette, Disney style illustration, glowing magical atmosphere, no text",
    "Dinosaurios": "cute cartoon T-Rex dinosaur birthday party, colorful balloons, jungle background, fun and playful style, vibrant greens and yellows, no text",
    "Unicornio":   "magical unicorn with rainbow mane, sparkles and stars, pastel pink and purple, whimsical fantasy illustration, glowing magical atmosphere, no text",
    "Fútbol":      "soccer ball illustration, stadium lights, green field, dynamic action, sports poster style, vibrant colors, no text",
    "Princesas":   "beautiful princess with tiara, castle background, pink and gold palette, fairy tale Disney style, sparkles and flowers, no text",
    "Cars":        "Lightning McQueen cartoon race car, race track, motion blur, vibrant red and yellow, Pixar style illustration, dynamic speed lines, no text",
    "Gatitos":     "cute kawaii kittens with birthday hats, pastel colors, confetti, adorable cartoon style, pink and cream palette, no text",
    "General":     "colorful birthday party celebration illustration, balloons confetti streamers, festive background, vibrant colors, joyful atmosphere, no text",
}

# Música por temática (URLs de audio libre de derechos)
CUMPLE_MUSICA = {
    "Spiderman":   "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-3.mp3",
    "Frozen":      "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-1.mp3",
    "Dinosaurios": "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-7.mp3",
    "Unicornio":   "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-2.mp3",
    "Fútbol":      "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-4.mp3",
    "Princesas":   "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-1.mp3",
    "Cars":        "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-5.mp3",
    "Gatitos":     "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-2.mp3",
    "General":     "https://www.soundhelix.com/examples/mp3/SoundHelix-Song-6.mp3",
}


@app.route("/cumple/guardar", methods=["POST"])
def cumple_guardar():
    """Guarda los datos de la invitación y devuelve un link único."""
    datos = request.get_json(force=True, silent=True) or {}

    # Generar ID único corto (8 chars)
    inv_id = uuid.uuid4().hex[:8]

    # Directorio de invitaciones
    inv_dir = os.path.join(os.path.dirname(__file__), "invitaciones")
    os.makedirs(inv_dir, exist_ok=True)

    # Guardar datos
    ruta = os.path.join(inv_dir, f"{inv_id}.json")
    with open(ruta, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False)

    return jsonify({"id": inv_id, "url": f"/i/{inv_id}"})


@app.route("/i/<inv_id>/imagen")
def inv_imagen(inv_id):
    """Genera la imagen IA para la invitación (llamada async desde el browser)."""
    inv_dir = os.path.join(os.path.dirname(__file__), "invitaciones")
    ruta    = os.path.join(inv_dir, f"{inv_id}.json")
    if not os.path.exists(ruta):
        return jsonify({"error": "no encontrado"}), 404

    with open(ruta, encoding="utf-8") as f:
        d = json.load(f)

    # Si ya está cacheada, devolver directo
    img_ruta = os.path.join(inv_dir, f"{inv_id}_img.jpg")
    if os.path.exists(img_ruta):
        with open(img_ruta, "rb") as f:
            return jsonify({"image": base64.b64encode(f.read()).decode()})

    tematica = d.get("tematica", "General")
    prompt   = CUMPLE_PROMPTS.get(tematica, CUMPLE_PROMPTS["General"])
    prompt  += ", celebration birthday party background, high quality digital art"

    try:
        # Pollinations AI — gratis, sin API key
        import urllib.parse
        prompt_enc = urllib.parse.quote(prompt)
        url = f"https://image.pollinations.ai/prompt/{prompt_enc}?width=768&height=512&nologo=true&seed=42"
        resp = requests.get(url, timeout=60)
        resp.raise_for_status()
        img_bytes = resp.content
        b64 = base64.b64encode(img_bytes).decode()
        # Cachear en disco
        with open(img_ruta, "wb") as f:
            f.write(img_bytes)
        return jsonify({"image": b64})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/i/<inv_id>")
def ver_invitacion(inv_id):
    """Muestra la invitación ya generada a partir de su ID único."""
    inv_dir = os.path.join(os.path.dirname(__file__), "invitaciones")
    ruta = os.path.join(inv_dir, f"{inv_id}.json")

    if not os.path.exists(ruta):
        return "Invitación no encontrada", 404

    with open(ruta, encoding="utf-8") as f:
        d = json.load(f)

    # Formatear fecha
    meses = ['enero','febrero','marzo','abril','mayo','junio',
             'julio','agosto','septiembre','octubre','noviembre','diciembre']
    fecha_iso = d.get("fecha", "")
    hora_raw  = d.get("hora", "00:00")
    fecha_formato = ""
    if fecha_iso:
        y, m, day = fecha_iso.split("-")
        fecha_formato = f"{int(day)} de {meses[int(m)-1]} de {y}"

    # Formatear hora
    h, mi = hora_raw.split(":")
    h_int = int(h)
    ampm = "pm" if h_int >= 12 else "am"
    h12 = h_int - 12 if h_int > 12 else (12 if h_int == 0 else h_int)
    hora_formato = f"{h12}:{mi} {ampm}"

    direccion = d.get("direccion", "")
    maps_url = f"https://www.google.com/maps/search/?api=1&query={requests.utils.quote(direccion + ', Salta')}"

    tematica  = d.get("tematica", "General")
    musica_url = CUMPLE_MUSICA.get(tematica, CUMPLE_MUSICA["General"])

    # Ver si imagen IA ya está cacheada
    inv_dir  = os.path.join(os.path.dirname(__file__), "invitaciones")
    img_ruta = os.path.join(inv_dir, f"{inv_id}_img.jpg")
    imagen_ia = None
    if os.path.exists(img_ruta):
        with open(img_ruta, "rb") as f:
            imagen_ia = base64.b64encode(f.read()).decode()

    return render_template(
        "invitacion.html",
        inv_id       = inv_id,
        nombre       = d.get("nombre", ""),
        anos         = d.get("anos", ""),
        mensaje      = d.get("mensaje", ""),
        fecha_iso    = fecha_iso,
        hora_raw     = hora_raw,
        fecha_formato= fecha_formato,
        hora_formato = hora_formato,
        direccion    = direccion,
        salon        = d.get("salon", ""),
        telefono     = d.get("telefono", ""),
        emoji        = d.get("emoji", "🎉"),
        color1       = d.get("color1", "#7b1fa2"),
        color2       = d.get("color2", "#4a148c"),
        maps_url     = maps_url,
        foto         = d.get("foto", None),
        tematica     = tematica,
        musica_url   = musica_url,
        imagen_ia    = imagen_ia,
    )


@app.route("/carnet")
def carnet_page():
    """Página de foto carnet 4x4."""
    return render_template("carnet.html", imprenta_wpp=IMPRENTA_WHATSAPP)


@app.route("/carnet/procesar", methods=["POST"])
def carnet_procesar():
    """
    Recibe la foto, elimina el fondo con Remove.bg,
    pone fondo celeste carnet y devuelve la imagen en base64.
    """
    if "foto" not in request.files:
        return jsonify({"error": "No se recibió ninguna foto"}), 400

    foto = request.files["foto"]
    foto_bytes = foto.read()

    if not foto_bytes:
        return jsonify({"error": "La foto está vacía"}), 400

    # Llamar a Remove.bg
    try:
        resp = requests.post(
            "https://api.remove.bg/v1.0/removebg",
            files={"image_file": ("foto.jpg", foto_bytes, "image/jpeg")},
            data={"size": "auto"},
            headers={"X-Api-Key": REMOVEBG_API_KEY},
            timeout=30,
        )
    except requests.exceptions.RequestException as e:
        return jsonify({"error": f"Error al conectar con el servicio: {str(e)}"}), 502

    if resp.status_code != 200:
        return jsonify({"error": "No pudimos procesar la foto. Intentá con una foto más clara y bien iluminada."}), 502

    # Componer sobre fondo celeste carnet
    fg = Image.open(io.BytesIO(resp.content)).convert("RGBA")
    bg = Image.new("RGBA", fg.size, (164, 210, 230, 255))
    combined = Image.alpha_composite(bg, fg).convert("RGB")

    # Redimensionar a 472x472 px (4x4 cm a 300 DPI)
    final = combined.resize((472, 472), Image.LANCZOS)

    # Convertir a base64
    buf = io.BytesIO()
    final.save(buf, format="JPEG", quality=95, dpi=(300, 300))
    buf.seek(0)
    img_b64 = base64.b64encode(buf.read()).decode("utf-8")

    return jsonify({"image": img_b64})


# ---------------------------------------------------------------------------
# Presupuestos profesionales para Luz (backend propio)
# ---------------------------------------------------------------------------
QUOTE_DIR = os.environ.get("QUOTE_DIR", "/tmp/ruiz_presupuestos")
QUOTE_DB = os.environ.get("QUOTE_DB", os.path.join(QUOTE_DIR, "queue.sqlite3"))
QUOTE_QUEUE_KEY = os.environ.get("QUOTE_QUEUE_KEY", "")
os.makedirs(QUOTE_DIR, exist_ok=True)


def _init_quote_queue():
    with sqlite3.connect(QUOTE_DB) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS quote_sends (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quote_id TEXT NOT NULL UNIQUE,
            phone TEXT NOT NULL,
            pdf_url TEXT NOT NULL,
            total REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            created TEXT NOT NULL,
            claimed TEXT DEFAULT '',
            sent TEXT DEFAULT '',
            error TEXT DEFAULT ''
        )""")
        db.commit()


def _normalize_quote_phone(value):
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        digits = "549" + digits
    if not digits.startswith("54") or len(digits) < 12:
        return ""
    return digits


_init_quote_queue()


def _quote_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS, GET"
    return resp


def _money(value):
    return f"${float(value):,.0f}".replace(",", ".") + " ARS"


def _quote_catalog_item(description, quantity, supplied_unit):
    """Devuelve cantidad y precio oficiales cuando la descripción identifica un producto publicado."""
    text = str(description or "").lower().replace("×", "x").replace("–", "-")
    qty = max(1.0, float(quantity or 1))
    supplied = max(0.0, float(supplied_unit or 0))

    # Solo servicios con identificadores inequívocos del formulario público.
    # Evita que una descripción adicional termine cotizada como trabajo más barato.
    allowed = {
        "impresión a4 blanco y negro por faz", "impresión a4 color por faz",
        "plastificado 6,7x9,8 cm", "plastificado 7,6x11 cm", "plastificado a4", "plastificado oficio", "plastificado a3",
        "anillado", "a4 autoadhesivo fotográfico", "volantes", "tarjetas personales", "libro pdf blanco y negro por faz", "libro pdf color por faz",
        *{f"foto mitsubishi {size}" for size in ("10x15", "13x18", "15x15", "15x20", "20x30", "a4")},
        *{f"foto kodak {size}" for size in ("10x15", "15x15", "15x20")},
        *{f"foto inkjet {size}" for size in ("10x15", "13x18", "15x15", "15x20", "a4")},
    }
    if text not in allowed:
        raise ValueError("Servicio no disponible para cotización automática; consultá con Impresiones Ruiz.")
    if text.startswith("libro pdf"):
        raise ValueError("Los libros PDF y descuentos por volumen requieren confirmación de Impresiones Ruiz.")
    if text.startswith("plastificado "):
        prices = {"plastificado 6,7x9,8 cm": 1500.0, "plastificado 7,6x11 cm": 1800.0, "plastificado a4": 2500.0, "plastificado oficio": 2500.0, "plastificado a3": 4500.0}
        return qty, prices[text]
    # Productos vendidos por paquete o volumen publicado.
    if "volante" in text:
        if qty == 500:
            return qty, 180.0
        if qty == 1000:
            return qty, 170.0
        raise ValueError("Solo hay precio publicado para 500 o 1.000 volantes; otras cantidades deben consultarse.")
    if "tarjet" in text:
        if qty == 50:
            return qty, 900.0
        if qty == 100:
            return qty, 800.0
        raise ValueError("Solo hay precio publicado para 50 o 100 tarjetas; otras cantidades deben consultarse.")
    if "polaroid" in text:
        if "pack" in text and ("10" in text or "diez" in text):
            return 1.0, 25000.0
        if "pack" in text and ("4" in text or "cuatro" in text):
            return 1.0, 12000.0
        if "individual" in text:
            return qty, 4000.0
        raise ValueError("Solo hay precios publicados para Polaroid individual, pack de 4 o pack de 10.")
    if "tira" in text:
        if "diseño especial" in text or "diseno especial" in text:
            if qty != 1:
                raise ValueError("El precio publicado de diseño especial cubre una tira; para otra cantidad, consultá.")
            return 1.0, 7500.0
        if qty == 2 or "2 tiras" in text or "dos tiras" in text:
            return 1.0, 10000.0
        if qty == 1:
            return 1.0, 7500.0
        raise ValueError("Para tiras, solo están publicados los precios de 1 o 2 unidades por pedido.")

    # Libros armados a partir de un PDF: la cantidad representa páginas/faces.
    if "libro" in text:
        if "color" in text:
            return qty, 1100.0
        return qty, 800.0

    # Productos por unidad, medida o faz.
    if "anillado" in text:
        return qty, 3500.0
    if "autoadhesivo" in text:
        return qty, 10000.0
    if "foto" not in text and ("impresión" in text or "impresion" in text) and ("blanco" in text or "b/n" in text or "b&n" in text or "bn" in text or "byn" in text):
        return qty, 1000.0
    if "foto" not in text and ("impresión" in text or "impresion" in text) and "color" in text:
        return qty, 1500.0

    photo_prices = {
        "mitsubishi": {"10x15": 7000, "13x18": 8000, "15x15": 8000, "15x20": 10500, "20x30": 25000, "a4": 21500},
        "inkjet": {"10x15": 4000, "13x18": 4500, "15x15": 4500, "15x20": 5000, "a4": 7500},
        "kodak": {"10x15": 7500, "15x15": 9500, "15x20": 10500},
    }
    normalized_text = text.replace(" ", "")
    for brand, sizes in photo_prices.items():
        if brand in text:
            for size, price in sizes.items():
                if size in normalized_text:
                    return qty, float(price)
            raise ValueError(f"No hay precio publicado para {brand} en esa medida; consultá antes de presupuestar.")
    if "foto" in text or "fotografía" in text:
        raise ValueError("Para presupuestar una foto, indicá Mitsubishi, Inkjet o Kodak y una medida publicada.")

    if "almanaque" in text:
        normalized_text = text.replace(" ", "")
        for size, price in {"5x8": 2500, "9x6": 3000, "a4": 7500, "a3+": 18000, "a3": 15000}.items():
            if size in normalized_text:
                return qty, float(price)
        raise ValueError("No hay precio publicado para el tamaño de almanaque indicado; consultá antes de presupuestar.")
    if "plastific" in text:
        normalized_text = text.replace(" ", "")
        for size, price in {"6,7x9,8": 1500, "7,6x11": 1800, "a4": 3000, "oficio": 3000, "a3": 5000}.items():
            if size in normalized_text or size.replace(",", ".") in normalized_text:
                return qty, float(price)
        raise ValueError("No hay precio publicado para ese tamaño de plastificado; consultá antes de presupuestar.")

    # No aceptar importes indicados por un visitante como si fueran oficiales.
    raise ValueError("No hay un precio automático confirmado para este trabajo. Consultá con Impresiones Ruiz.")


def _make_quote_pdf(payload, quote_id, path):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import cm
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from pypdf import PdfReader, PdfWriter
    from xml.sax.saxutils import escape

    items = payload.get("items") or []
    if not isinstance(items, list) or not 1 <= len(items) <= 6:
        raise ValueError("Agregá entre 1 y 6 ítems por presupuesto.")
    normalized = []
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError("El detalle del trabajo no es válido.")
        description = str(raw.get("descripcion", raw.get("description", ""))).strip()
        if not description or len(description) > 140:
            raise ValueError("Ingresá una descripción de hasta 140 caracteres.")
        try:
            supplied_qty = float(raw.get("cantidad", raw.get("quantity", 0)))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Ingresá una cantidad entera válida.")
        if not math.isfinite(supplied_qty) or not supplied_qty.is_integer() or not 1 <= supplied_qty <= 10000:
            raise ValueError("Ingresá una cantidad entera entre 1 y 10.000.")
        qty, unit = _quote_catalog_item(description, supplied_qty, 0)
        normalized.append({"descripcion": description, "cantidad": qty, "precio_unit": unit, "subtotal": qty * unit})
    total = sum(item["subtotal"] for item in normalized)
    nombre = str(payload.get("nombre", "Cliente")).strip() or "Cliente"
    telefono = str(payload.get("telefono", payload.get("phone", ""))).strip()
    nota = str(payload.get("nota", "Presupuesto solicitado a través de Luz.")).strip()
    if len(nombre) > 80 or len(telefono) > 30 or len(nota) > 200:
        raise ValueError("Revisá el largo del nombre, teléfono o detalle.")
    blue = colors.HexColor("#1565C0")
    dark = colors.HexColor("#37474F")
    pale_blue = colors.HexColor("#E3F2FD")
    pale_green = colors.HexColor("#E8F5E9")
    template = Path(__file__).with_name("presupuesto_plantilla_ruiz.pdf")
    if not template.exists():
        raise FileNotFoundError("No está la plantilla de presupuesto de Imprenta Ruiz")
    W, H = A4
    overlay_path = str(Path(path).with_suffix(".overlay.pdf"))
    c = canvas.Canvas(overlay_path, pagesize=A4)
    now = datetime.now(ZoneInfo("America/Argentina/Salta")).strftime("%d/%m/%Y %H:%M hs")

    def money(value):
        return _money(value)

    def fit_text(text, max_width, font="Helvetica", size=8.5):
        text = str(text)
        if stringWidth(text, font, size) <= max_width:
            return text
        while len(text) > 3 and stringWidth(text + "…", font, size) > max_width:
            text = text[:-1]
        return text + "…"

    # Reconstruir el encabezado de la plantilla: nunca copiar contenido histórico.
    # El logo se obtiene de la plantilla oficial y no se trasladan datos ni enlaces.
    template_reader = PdfReader(str(template))
    logo = next((img.data for img in template_reader.pages[0].images if img.image.size == (400, 400)), None)
    if not logo:
        raise ValueError("La plantilla oficial no contiene el logo esperado.")
    from reportlab.lib.utils import ImageReader
    c.drawImage(ImageReader(io.BytesIO(logo)), 65, 715, width=64, height=64, preserveAspectRatio=True, mask="auto")
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(145, 797, "IMPRESIONES RUIZ")
    c.setFillColor(dark)
    c.setFont("Helvetica", 8.5)
    c.drawString(145, 781, "Chacabuco 470, Salta Capital")
    c.drawString(145, 765, "WhatsApp: +54 9 387 210-1274")
    c.drawString(145, 749, "impr.ruiz@gmail.com")
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(540, 790, "PRESUPUESTO")
    c.setFillColor(dark)
    c.setFont("Helvetica", 8.5)
    c.drawRightString(540, 770, f"N° {quote_id}")
    c.drawRightString(540, 754, now)
    c.setFillColor(colors.HexColor("#E65100"))
    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(540, 738, "Válido 48 horas")

    c.setFillColor(pale_blue)
    c.roundRect(65, 676, 475, 20, 2, fill=1, stroke=0)
    c.setFillColor(dark)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(74, 683, "Para:")
    c.setFont("Helvetica", 9)
    c.drawString(105, 683, fit_text(nombre, 300))
    if telefono:
        c.drawRightString(532, 683, "WhatsApp: " + telefono)
    c.setFillColor(pale_green)
    c.rect(65, 650, 475, 18, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#2E7D32"))
    c.setFont("Helvetica", 8.5)
    c.drawString(74, 656, "Solicitud de presupuesto — Impresiones Ruiz")
    c.setFillColor(pale_green)
    c.rect(65, 628, 475, 18, fill=1, stroke=0)
    c.setFillColor(colors.HexColor("#2E7D32"))
    c.drawString(74, 634, "Entrega y disponibilidad: confirmar con Imprenta Ruiz")

    x0, x1, x2, x3, x4 = 65, 330, 380, 455, 540
    y = 600
    c.setFillColor(blue)
    c.rect(65, y, 475, 25, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawString(73, y + 9, "Descripción")
    c.drawRightString(x2 - 8, y + 9, "Cant.")
    c.drawRightString(x3 - 8, y + 9, "Unitario")
    c.drawRightString(x4 - 8, y + 9, "Subtotal")
    row_y = y - 24
    c.setFont("Helvetica", 8)
    for index, item in enumerate(normalized[:10]):
        c.setFillColor(colors.white if index % 2 == 0 else colors.HexColor("#F5F5F5"))
        c.rect(65, row_y, 475, 24, fill=1, stroke=0)
        c.setStrokeColor(colors.HexColor("#CFD8DC"))
        c.rect(65, row_y, 475, 24, fill=0, stroke=1)
        c.setFillColor(dark)
        c.drawString(73, row_y + 8, fit_text(item["descripcion"], 245, size=7.8))
        q = str(int(item["cantidad"])) if float(item["cantidad"]).is_integer() else str(item["cantidad"])
        c.drawRightString(x2 - 8, row_y + 8, q)
        c.drawRightString(x3 - 8, row_y + 8, money(item["precio_unit"]))
        c.setFillColor(blue)
        c.drawRightString(x4 - 8, row_y + 8, money(item["subtotal"]))
        row_y -= 24
    c.setStrokeColor(blue)
    c.line(360, row_y - 5, 540, row_y - 5)
    c.setFillColor(dark)
    c.setFont("Helvetica", 9)
    c.drawString(360, row_y - 22, "TOTAL")
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 13)
    c.drawRightString(535, row_y - 22, money(total))
    c.setFillColor(pale_blue)
    c.roundRect(65, 340, 475, 95, 7, fill=1, stroke=0)
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(80, 410, "Detalle del presupuesto")
    c.setFillColor(dark)
    c.setFont("Helvetica", 8.5)
    c.drawString(80, 392, "Los precios unitarios y subtotales fueron calculados según la lista oficial de Imprenta Ruiz.")
    c.drawString(80, 376, "Presupuesto para revisar; disponibilidad y fecha de entrega a confirmar.")
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(80, 354, "Total del presupuesto: " + money(total))
    if nota:
        c.setFillColor(dark)
        c.setFont("Helvetica-Oblique", 7.5)
        c.drawString(80, 328, fit_text("Observación: " + nota, 450, size=7.5))
    c.showPage()

    # Page 2: pie de condiciones y contacto, con la misma identidad de la plantilla.
    c.setFillColor(colors.white)
    c.rect(0, 0, W, H, fill=1, stroke=0)
    c.setFillColor(pale_green)
    c.roundRect(55, 735, 485, 55, 7, fill=1, stroke=0)
    c.setFillColor(dark)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(72, 770, "¿Querés confirmar este presupuesto?")
    c.setFont("Helvetica", 9)
    c.drawString(72, 752, "Respondé por WhatsApp y coordinamos los detalles del trabajo.")
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 14)
    c.drawCentredString(W / 2, 650, "IMPRENTA RUIZ")
    c.setFillColor(dark)
    c.setFont("Helvetica", 10)
    c.drawCentredString(W / 2, 628, "Chacabuco 470, Salta Capital")
    c.drawCentredString(W / 2, 610, "WhatsApp: +54 9 387 210-1274")
    c.drawCentredString(W / 2, 592, "impr.ruiz@gmail.com")
    c.setStrokeColor(blue)
    c.line(80, 565, 515, 565)
    c.setFillColor(colors.HexColor("#607D8B"))
    c.setFont("Helvetica", 8)
    c.drawCentredString(W / 2, 540, "Precios expresados en pesos argentinos (ARS). Válido por 48 horas.")
    c.drawCentredString(W / 2, 525, "Sujeto a disponibilidad y confirmación del pedido.")
    c.setFillColor(blue)
    c.setFont("Helvetica-Bold", 10)
    c.drawCentredString(W / 2, 470, f"Presupuesto {quote_id}")
    c.setFillColor(dark)
    c.setFont("Helvetica", 9)
    c.drawCentredString(W / 2, 448, "Gracias por elegir Imprenta Ruiz")
    c.save()

    # El PDF de la plantilla contiene datos personales y enlaces viejos en sus
    # objetos internos. Publicar solo páginas nuevas: no superponer ni copiar.
    over_reader = PdfReader(overlay_path)
    writer = PdfWriter()
    for page in over_reader.pages:
        page.pop("/Annots", None)
        writer.add_page(page)
    with open(path, "wb") as output:
        writer.write(output)
    try:
        os.remove(overlay_path)
    except OSError:
        pass
    return total, normalized


@app.route("/api/presupuesto", methods=["POST", "OPTIONS"])
def api_presupuesto():
    """Genera un PDF de presupuesto para el flujo de Luz."""
    if request.method == "OPTIONS":
        return _quote_cors(jsonify({"ok": True}))
    payload = request.get_json(silent=True) or {}
    items = payload.get("items") or []
    if not items:
        return _quote_cors(jsonify({"error": "Falta el detalle del presupuesto."})), 400
    quote_id = "P-" + datetime.utcnow().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4].upper()
    path = os.path.join(QUOTE_DIR, quote_id + ".pdf")
    try:
        total, quote_items = _make_quote_pdf(payload, quote_id, path)
    except ValueError as exc:
        return _quote_cors(jsonify({"error": str(exc)})), 400
    except Exception:
        app.logger.exception("No se pudo generar el presupuesto")
        return _quote_cors(jsonify({"error": "No se pudo generar el PDF."})), 500
    response = jsonify({"ok": True, "quote_id": quote_id, "total": total, "items": quote_items,
                        "pdf_url": request.host_url.rstrip("/") + "/api/presupuesto/" + quote_id + ".pdf"})
    return _quote_cors(response)


@app.route("/api/presupuesto/<quote_id>.pdf", methods=["GET", "OPTIONS"])
def api_presupuesto_pdf(quote_id):
    if request.method == "OPTIONS":
        return _quote_cors(jsonify({"ok": True}))
    if not re.fullmatch(r"P-[0-9]{8}-[0-9]{6}-[A-F0-9]{4}", quote_id):
        return _quote_cors(jsonify({"error": "Presupuesto no encontrado."})), 404
    path = os.path.join(QUOTE_DIR, quote_id + ".pdf")
    if not os.path.isfile(path):
        return _quote_cors(jsonify({"error": "Presupuesto no encontrado."})), 404
    response = send_file(path, mimetype="application/pdf", as_attachment=False, download_name=quote_id + ".pdf")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return _quote_cors(response)



@app.route("/api/presupuesto/<quote_id>/enviar", methods=["POST", "OPTIONS"])
def api_presupuesto_enviar(quote_id):
    """El envío automático no está operativo; no encolar ni afirmar que se envió."""
    if request.method == "OPTIONS":
        return _quote_cors(jsonify({"ok": True}))
    return _quote_cors(jsonify({"error": "El envío automático por WhatsApp no está activo. Descargá el PDF y compartilo manualmente."})), 503


@app.route("/api/presupuesto/cola", methods=["GET"])
def api_presupuesto_cola():
    """Entrega un envío pendiente al proceso autorizado de WhatsApp."""
    if not QUOTE_QUEUE_KEY or request.headers.get("X-Quote-Queue-Key", "") != QUOTE_QUEUE_KEY:
        return jsonify({"error": "No autorizado."}), 401
    with sqlite3.connect(QUOTE_DB) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM quote_sends WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
        if not row:
            return jsonify({"ok": True, "pending": None})
        now = datetime.utcnow().isoformat(timespec="seconds")
        db.execute("UPDATE quote_sends SET status='claimed', claimed=? WHERE id=?", (now, row["id"]))
        db.commit()
        return jsonify({"ok": True, "pending": {"id": row["id"], "quote_id": row["quote_id"], "phone": row["phone"], "pdf_url": row["pdf_url"], "total": row["total"]}})


@app.route("/api/presupuesto/cola/<int:item_id>/resultado", methods=["POST"])
def api_presupuesto_cola_resultado(item_id):
    if not QUOTE_QUEUE_KEY or request.headers.get("X-Quote-Queue-Key", "") != QUOTE_QUEUE_KEY:
        return jsonify({"error": "No autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    ok = bool(payload.get("ok"))
    with sqlite3.connect(QUOTE_DB) as db:
        now = datetime.utcnow().isoformat(timespec="seconds")
        if ok:
            db.execute("UPDATE quote_sends SET status='sent', sent=?, error='' WHERE id=?", (now, item_id))
        else:
            db.execute("UPDATE quote_sends SET status='pending', claimed='', error=? WHERE id=?", (str(payload.get("error", "Error de envío"))[:400], item_id))
        db.commit()
    return jsonify({"ok": True})

# ---------------------------------------------------------------------------
# Arranque
# ---------------------------------------------------------------------------
init_pedidos_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
