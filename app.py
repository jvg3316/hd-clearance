"""HD Clearance - buscador de rebajas de Home Depot por tienda (via SerpApi).

Corre como app de Home Assistant (ingress). Solo usa la libreria estandar de Python.
"""
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

OPTIONS_FILE = os.environ.get("HDC_OPTIONS", "/data/options.json")
CACHE_FILE = os.environ.get("HDC_CACHE", "/data/cache.json")
PORT = int(os.environ.get("HDC_PORT", "8099"))
SERPAPI_URL = "https://serpapi.com/search.json"
ACCOUNT_URL = "https://serpapi.com/account.json"
MAX_PAGES = 10
PAGE_SIZE = 24  # maximo que permite Home Depot via SerpApi

_lock = threading.Lock()
_account_cache = {"t": 0, "data": None}


# ---------------------------------------------------------------- opciones
def load_options():
    try:
        with open(OPTIONS_FILE, encoding="utf-8") as f:
            opts = json.load(f)
    except (OSError, ValueError):
        opts = {}
    opts.setdefault("serpapi_key", "")
    opts.setdefault("zip", "33032")
    opts.setdefault("stores", "429:Homestead")
    opts.setdefault("cache_hours", 12)
    return opts


def parse_stores(text):
    stores = []
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        sid, _, name = part.partition(":")
        sid = sid.strip()
        if sid.isdigit():
            stores.append((sid, name.strip() or sid))
    return stores


# ---------------------------------------------------------------- cache
def _load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_cache(cache):
    tmp = CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


def cache_get(key, max_age):
    with _lock:
        entry = _load_cache().get(key)
    if entry and time.time() - entry.get("t", 0) < max_age:
        return entry.get("data")
    return None


def cache_put(key, data):
    with _lock:
        cache = _load_cache()
        now = time.time()
        # limpia entradas de mas de 7 dias
        cache = {k: v for k, v in cache.items() if now - v.get("t", 0) < 7 * 86400}
        cache[key] = {"t": now, "data": data}
        _save_cache(cache)


# ---------------------------------------------------------------- SerpApi
def http_json(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "hd-clearance-ha-app/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def serp_search(api_key, params, max_age):
    """Devuelve (data, desde_cache). Lanza RuntimeError con mensaje legible."""
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
    cached = cache_get(key, max_age)
    if cached is not None:
        return cached, True
    query = dict(params)
    query["api_key"] = api_key
    url = SERPAPI_URL + "?" + urllib.parse.urlencode(query)
    try:
        data = http_json(url)
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error", str(e))
        except Exception:  # noqa: BLE001
            msg = str(e)
        raise RuntimeError(f"SerpApi respondio error: {msg}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RuntimeError(f"No se pudo conectar con SerpApi: {e}") from None
    if data.get("error") and not data.get("products"):
        # "no results" no es un fallo: se guarda vacio en cache
        if "hasn't returned any results" in data["error"]:
            cache_put(key, data)
            return data, False
        raise RuntimeError(f"SerpApi: {data['error']}")
    cache_put(key, data)
    return data, False


def searches_left(api_key):
    now = time.time()
    if _account_cache["data"] is not None and now - _account_cache["t"] < 300:
        return _account_cache["data"]
    try:
        data = http_json(ACCOUNT_URL + "?" + urllib.parse.urlencode({"api_key": api_key}), timeout=15)
        left = data.get("total_searches_left")
    except Exception:  # noqa: BLE001
        left = None
    _account_cache.update(t=now, data=left)
    return left


# ---------------------------------------------------------------- productos
def num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d[\d,]*\.?\d*", str(v))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def first_thumb(p):
    th = p.get("thumbnails") or p.get("thumbnail")
    if isinstance(th, list) and th and isinstance(th[0], list):
        sizes = th[0]
        th = sizes[2] if len(sizes) > 2 else (sizes[-1] if sizes else None)  # ~300px
    while isinstance(th, list) and th:
        th = th[0]
    return th if isinstance(th, str) else None


def stock_info(p):
    pickup = p.get("pickup") or {}
    if not isinstance(pickup, dict):
        pickup = {}
    qty = pickup.get("quantity")
    if qty is None:
        qty = p.get("quantity") or p.get("stock")
    qty = num(qty)
    store = pickup.get("store_name") or ""
    return (int(qty) if qty is not None else None), store


def normalize(p, store_id, store_name):
    price = num(p.get("price"))
    was = num(p.get("price_was") or p.get("old_price") or p.get("original_price"))
    saving = num(p.get("price_saving"))
    pct = num(p.get("percentage_off"))
    if pct is None and price and was and was > price:
        pct = round((was - price) / was * 100, 1)
    if saving is None and price is not None and was:
        saving = round(was - price, 2)
    qty, pickup_store = stock_info(p)
    cents = int(round(price * 100)) % 100 if price is not None else None
    return {
        "id": str(p.get("product_id") or ""),
        "title": p.get("title") or "",
        "brand": p.get("brand") or "",
        "model": p.get("model_number") or "",
        "link": p.get("link") or "",
        "thumb": first_thumb(p),
        "price": price,
        "was": was,
        "saving": saving,
        "pct": pct or 0,
        "cents": cents,
        "qty": qty,
        "store_id": store_id,
        "store_name": pickup_store or store_name,
    }


def matches(item, endings, min_pct, max_price, in_stock):
    if item["price"] is None:
        return False
    if endings and item["cents"] not in endings:
        return False
    if min_pct and item["pct"] < min_pct:
        return False
    if max_price and item["price"] > max_price:
        return False
    if in_stock and not (item["qty"] and item["qty"] > 0):
        return False
    return True


def run_search(opts, form):
    api_key = opts.get("serpapi_key", "").strip()
    if not api_key:
        raise RuntimeError("Falta la API key de SerpApi. Ponla en la pestaña Configuration de la app.")
    stores = parse_stores(opts.get("stores"))
    sel = form.get("store", stores[0][0] if stores else "")
    targets = stores if sel == "all" else [s for s in stores if s[0] == sel]
    if not targets:
        raise RuntimeError("Tienda no valida. Revisa la opcion 'stores' en Configuration.")
    keywords = [k.strip() for k in form.get("q", "").split(",") if k.strip()][:5]
    if not keywords:
        raise RuntimeError("Escribe al menos una palabra para buscar (ej: drill, faucet, light).")
    pages = max(1, min(MAX_PAGES, int(num(form.get("pages")) or 1)))
    max_age = float(opts.get("cache_hours") or 12) * 3600
    if form.get("fresh") == "1":
        max_age = 0

    items, seen, used, cached = [], set(), 0, 0
    errors = []
    for kw in keywords:
        for sid, sname in targets:
            for page in range(pages):
                params = {
                    "engine": "home_depot",
                    "country": "us",
                    "q": kw,
                    "store_id": sid,
                    "delivery_zip": opts.get("zip", ""),
                    "ps": PAGE_SIZE,
                    "nao": page * PAGE_SIZE,
                }
                try:
                    data, from_cache = serp_search(api_key, params, max_age)
                except RuntimeError as e:
                    errors.append(f"{kw} @ {sname}: {e}")
                    break
                if from_cache:
                    cached += 1
                else:
                    used += 1
                products = data.get("products") or []
                for p in products:
                    item = normalize(p, sid, sname)
                    key = (item["id"] or item["title"], sid)
                    if key in seen:
                        continue
                    seen.add(key)
                    items.append(item)
                if len(products) < PAGE_SIZE:
                    break
    return items, used, cached, errors


# ---------------------------------------------------------------- HTML
CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#111;color:#eee}
header{background:#f96302;color:#fff;padding:12px 16px;font-weight:700;font-size:18px}
form{padding:12px 16px;display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));background:#1b1b1b}
label{font-size:12px;color:#aaa;display:flex;flex-direction:column;gap:4px}
input,select{font-size:16px;padding:8px;border-radius:8px;border:1px solid #333;background:#222;color:#eee}
.chk{flex-direction:row;align-items:center;gap:6px;font-size:14px;color:#ddd}
button{font-size:16px;padding:10px;border:0;border-radius:8px;background:#f96302;color:#fff;font-weight:700}
.info{padding:8px 16px;font-size:13px;color:#aaa}.err{padding:8px 16px;color:#ff8a80}
.grid{display:grid;gap:10px;padding:12px 16px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{background:#1e1e1e;border-radius:12px;padding:10px;display:flex;gap:10px}
.card img{width:84px;height:84px;object-fit:contain;background:#fff;border-radius:8px;flex:none}
.t{font-size:13px;line-height:1.3;max-height:3.9em;overflow:hidden}
.p{font-size:20px;font-weight:700;color:#ffb74d}.was{text-decoration:line-through;color:#888;font-size:13px;margin-left:6px}
.badge{display:inline-block;background:#2e7d32;color:#fff;border-radius:6px;padding:1px 6px;font-size:12px;margin-left:6px}
.end{background:#c62828}.s{font-size:12px;color:#aaa}.links a{color:#4fc3f7;font-size:12px;margin-right:10px}
"""


def esc(v):
    return html.escape(str(v if v is not None else ""), quote=True)


def money(v):
    return f"${v:,.2f}" if v is not None else ""


def render(opts, form, results=None, error=None):
    stores = parse_stores(opts.get("stores"))
    sel = form.get("store", stores[0][0] if stores else "")
    store_opts = "".join(
        f'<option value="{esc(s)}"{" selected" if s == sel else ""}>{esc(s)} - {esc(n)}</option>' for s, n in stores
    )
    store_opts += f'<option value="all"{" selected" if sel == "all" else ""}>Todas mis tiendas</option>'
    endings_sel = set(form.get("end_list", []))
    end_boxes = "".join(
        f'<label class="chk"><input type="checkbox" name="end" value="{e}"{" checked" if e in endings_sel else ""}>.{e}</label>'
        for e in ("06", "03", "01", "00", "97")
    )
    pages = esc(form.get("pages", "1"))
    out = [
        "<!doctype html><html lang='es'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>HD Clearance</title><style>{CSS}</style></head><body>",
        "<header>HD Clearance</header>",
        "<form method='get'>",
        f"<label>Buscar (separa con comas)<input name='q' value='{esc(form.get('q', ''))}' placeholder='drill, faucet, ceiling fan'></label>",
        f"<label>Tienda<select name='store'>{store_opts}</select></label>",
        f"<label>% descuento minimo<input name='min_pct' type='number' min='0' max='100' value='{esc(form.get('min_pct', ''))}'></label>",
        f"<label>Precio maximo $<input name='max_price' type='number' min='0' step='0.01' value='{esc(form.get('max_price', ''))}'></label>",
        f"<label>Paginas por busqueda (1-{MAX_PAGES})<input name='pages' type='number' min='1' max='{MAX_PAGES}' value='{pages}'></label>",
        f"<label>Precio termina en<span style='display:flex;gap:10px;flex-wrap:wrap'>{end_boxes}</span></label>",
        f"<label class='chk'><input type='checkbox' name='stock' value='1'{' checked' if form.get('stock') == '1' else ''}>Solo con stock en tienda</label>",
        f"<label class='chk'><input type='checkbox' name='fresh' value='1'{' checked' if form.get('fresh') == '1' else ''}>Ignorar cache (gasta busquedas)</label>",
        "<button type='submit'>Buscar</button>",
        "</form>",
    ]
    if opts.get("serpapi_key"):
        left = searches_left(opts["serpapi_key"])
        if left is not None:
            out.append(f"<div class='info'>Busquedas SerpApi restantes este mes: <b>{esc(left)}</b></div>")
    if error:
        out.append(f"<div class='err'>{esc(error)}</div>")
    if results is not None:
        items, used, cached, errors, shown = results
        out.append(
            f"<div class='info'>{len(shown)} de {len(items)} productos cumplen los filtros · "
            f"{used} busquedas usadas · {cached} desde cache</div>"
        )
        for e in errors:
            out.append(f"<div class='err'>{esc(e)}</div>")
        out.append("<div class='grid'>")
        for it in shown:
            amz_q = urllib.parse.quote_plus(f"{it['brand']} {it['model']}".strip() or it["title"])
            img = f"<img src='{esc(it['thumb'])}' loading='lazy' alt=''>" if it["thumb"] else "<img alt=''>"
            badge = f"<span class='badge'>-{it['pct']:.0f}%</span>" if it["pct"] else ""
            end_badge = (
                f"<span class='badge end'>.{it['cents']:02d}</span>" if it["cents"] in (6, 3, 1) else ""
            )
            stock = f"{it['qty']} en stock" if it["qty"] is not None else "stock ?"
            out.append(
                "<div class='card'>"
                f"{img}<div style='min-width:0'>"
                f"<div class='t'>{esc(it['title'])}</div>"
                f"<div><span class='p'>{money(it['price'])}</span>"
                f"<span class='was'>{money(it['was']) if it['was'] and it['was'] > (it['price'] or 0) else ''}</span>"
                f"{badge}{end_badge}</div>"
                f"<div class='s'>{esc(stock)} · {esc(it['store_name'])} (#{esc(it['store_id'])})</div>"
                f"<div class='s'>{esc(it['brand'])} {esc(it['model'])}</div>"
                "<div class='links'>"
                f"<a href='{esc(it['link'])}' target='_blank' rel='noopener'>Home Depot</a>"
                f"<a href='https://www.amazon.com/s?k={amz_q}' target='_blank' rel='noopener'>Amazon</a>"
                f"<a href='https://keepa.com/#!search/1-{amz_q}' target='_blank' rel='noopener'>Keepa</a>"
                "</div></div></div>"
            )
        out.append("</div>")
    out.append("</body></html>")
    return "".join(out)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # logs cortos en el Log de la app
        print("[hd-clearance] " + fmt % args)

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.rstrip("/").endswith("/health"):
            return self._send(200, "ok", "text/plain")
        qs = urllib.parse.parse_qs(parsed.query)
        form = {k: v[0] for k, v in qs.items()}
        form["end_list"] = qs.get("end", [])
        opts = load_options()
        if not form.get("q"):
            return self._send(200, render(opts, form))
        try:
            items, used, cached, errors = run_search(opts, form)
            endings = {int(e) for e in form["end_list"] if e.isdigit()}
            shown = [
                it
                for it in items
                if matches(it, endings, num(form.get("min_pct")), num(form.get("max_price")), form.get("stock") == "1")
            ]
            shown.sort(key=lambda it: (-(it["pct"] or 0), it["price"] or 0))
            body = render(opts, form, results=(items, used, cached, errors, shown))
        except RuntimeError as e:
            body = render(opts, form, error=str(e))
        except Exception as e:  # noqa: BLE001
            print(f"[hd-clearance] error inesperado: {e!r}")
            body = render(opts, form, error=f"Error inesperado: {e}")
        self._send(200, body)


def main():
    opts = load_options()
    print(f"[hd-clearance] iniciando en puerto {PORT}; tiendas: {parse_stores(opts.get('stores'))}")
    if not opts.get("serpapi_key"):
        print("[hd-clearance] AVISO: falta serpapi_key en Configuration")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
