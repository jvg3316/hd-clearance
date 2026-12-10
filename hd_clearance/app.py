"""HD Clearance - buscador de rebajas de Home Depot por tienda (via SerpApi).

Corre como app de Home Assistant (ingress). Solo usa la libreria estandar de Python.

Vistas:
  ?view=search  -> busqueda manual por palabras
  ?view=deals   -> "Mejores ofertas": resultado del barrido automatico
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
SWEEP_FILE = os.environ.get("HDC_SWEEP", "/data/sweep.json")
PORT = int(os.environ.get("HDC_PORT", "8099"))
SERPAPI_URL = "https://serpapi.com/search.json"
ACCOUNT_URL = "https://serpapi.com/account.json"
MAX_PAGES = 10
PAGE_SIZE = 24  # maximo que permite Home Depot via SerpApi
SPECIAL_RE = re.compile(r"clearance|special buy|special values|on sale|liquidaci", re.I)

DEFAULT_KEYWORDS = (
    "tools,drill,saw,impact driver,faucet,lighting,ceiling fan,paint,storage,shelving,"
    "appliances,outdoor,grill,patio,smart home,plumbing,electrical,flooring,bath,kitchen,"
    "vacuum,generator,pressure washer,lawn mower,christmas"
)

_cache_lock = threading.Lock()
_sweep_lock = threading.Lock()
_account_cache = {"t": 0, "data": None}
_sweep_status = {"running": False, "progress": "", "started": 0}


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
    opts.setdefault("sweep_keywords", DEFAULT_KEYWORDS)
    opts.setdefault("sweep_store", "")
    opts.setdefault("sweep_hour", 5)
    opts.setdefault("sweep_pages", 1)
    opts.setdefault("sweep_use_clearance_filter", True)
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


def parse_keywords(text):
    out = []
    for k in (text or "").split(","):
        k = k.strip()
        if k and k.lower() not in (x.lower() for x in out):
            out.append(k)
    return out


def sweep_targets(opts):
    """Tiendas del barrido: sweep_store puede ser '429', '429,6355' o 'all'. Vacio = primera tienda."""
    stores = parse_stores(opts.get("stores"))
    sel = (opts.get("sweep_store") or "").strip().lower()
    if not stores:
        return []
    if not sel:
        return stores[:1]
    if sel == "all":
        return stores
    wanted = {s.strip() for s in sel.split(",")}
    return [s for s in stores if s[0] in wanted] or stores[:1]


# ---------------------------------------------------------------- archivos json
def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[hd-clearance] no se pudo guardar {path}: {e}")


def cache_get(key, max_age):
    with _cache_lock:
        entry = _read_json(CACHE_FILE, {}).get(key)
    if entry and time.time() - entry.get("t", 0) < max_age:
        return entry.get("data")
    return None


def cache_put(key, data):
    with _cache_lock:
        cache = _read_json(CACHE_FILE, {})
        now = time.time()
        cache = {k: v for k, v in cache.items() if now - v.get("t", 0) < 7 * 86400}
        cache[key] = {"t": now, "data": data}
        _write_json(CACHE_FILE, cache)


# ---------------------------------------------------------------- SerpApi
def http_json(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "hd-clearance-ha-app/0.2"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def serp_search(api_key, params, max_age):
    """Devuelve (data, desde_cache). Lanza RuntimeError con mensaje legible."""
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
    if max_age > 0:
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


def find_special_token(data):
    """Busca en los filtros de la respuesta un filtro tipo Clearance / Special Buy.

    Devuelve (nombre, token) o (None, None). Prefiere 'clearance'.
    """
    found = []

    def token_from(o):
        for k in ("hd_filter_tokens", "token", "value", "id"):
            v = o.get(k)
            if isinstance(v, (str, int)) and str(v).strip():
                return str(v)
        for k in ("serpapi_link", "link"):
            link = o.get(k)
            if isinstance(link, str) and "hd_filter_tokens=" in link:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
                if q.get("hd_filter_tokens"):
                    return q["hd_filter_tokens"][0]
        return None

    def walk(o):
        if isinstance(o, dict):
            name = str(o.get("name") or o.get("label") or o.get("title") or "")
            if name and SPECIAL_RE.search(name):
                tok = token_from(o)
                if tok:
                    found.append((name, tok))
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data.get("filters") or {})
    if not found:
        return None, None
    found.sort(key=lambda x: 0 if "clearance" in x[0].lower() else 1)
    return found[0]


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


def badge_names(p):
    out = []
    for b in p.get("badges") or []:
        if isinstance(b, str):
            out.append(b)
        elif isinstance(b, dict):
            name = b.get("name") or b.get("label") or b.get("title") or b.get("text")
            if name:
                out.append(str(name))
    return out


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


def normalize(p, store_id, store_name, keyword=""):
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
    badges = badge_names(p)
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
        "badges": badges,
        "special": any(SPECIAL_RE.search(b) for b in badges),
        "keyword": keyword,
    }


def matches(item, f):
    if item.get("price") is None:
        return False
    if f["endings"] and item.get("cents") not in f["endings"]:
        return False
    if f["min_pct"] and (item.get("pct") or 0) < f["min_pct"]:
        return False
    if f["max_price"] and item["price"] > f["max_price"]:
        return False
    if f["stock"] and not (item.get("qty") and item["qty"] > 0):
        return False
    if f["special"] and not item.get("special"):
        return False
    if f["store"] and f["store"] != "all" and item.get("store_id") != f["store"]:
        return False
    return True


def read_filters(form):
    return {
        "endings": {int(e) for e in form.get("end_list", []) if e.isdigit()},
        "min_pct": num(form.get("min_pct")),
        "max_price": num(form.get("max_price")),
        "stock": form.get("stock") == "1",
        "special": form.get("special") == "1",
        "store": form.get("store", ""),
    }


def sort_items(items):
    items.sort(key=lambda it: (-(it.get("pct") or 0), it.get("price") or 0))
    return items


# ---------------------------------------------------------------- busqueda manual
def run_search(opts, form):
    api_key = opts.get("serpapi_key", "").strip()
    if not api_key:
        raise RuntimeError("Falta la API key de SerpApi. Ponla en la pestaña Configuration de la app.")
    stores = parse_stores(opts.get("stores"))
    sel = form.get("store", stores[0][0] if stores else "")
    targets = stores if sel == "all" else [s for s in stores if s[0] == sel]
    if not targets:
        raise RuntimeError("Tienda no valida. Revisa la opcion 'stores' en Configuration.")
    keywords = parse_keywords(form.get("q", ""))[:5]
    if not keywords:
        raise RuntimeError("Escribe al menos una palabra para buscar (ej: drill, faucet, light).")
    pages = max(1, min(MAX_PAGES, int(num(form.get("pages")) or 1)))
    max_age = 0 if form.get("fresh") == "1" else float(opts.get("cache_hours") or 12) * 3600

    items, seen, used, cached, errors = [], set(), 0, 0, []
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
                cached += from_cache
                used += not from_cache
                products = data.get("products") or []
                for p in products:
                    item = normalize(p, sid, sname, kw)
                    k = (item["id"] or item["title"], sid)
                    if k not in seen:
                        seen.add(k)
                        items.append(item)
                if len(products) < PAGE_SIZE:
                    break
    return items, used, cached, errors


# ---------------------------------------------------------------- barrido automatico
def load_sweep():
    return _read_json(SWEEP_FILE, {})


def run_sweep(opts, reason="manual"):
    """Recorre todas las categorias del barrido y guarda los productos en sweep.json."""
    if not _sweep_lock.acquire(blocking=False):
        return False
    try:
        api_key = opts.get("serpapi_key", "").strip()
        targets = sweep_targets(opts)
        keywords = parse_keywords(opts.get("sweep_keywords"))
        pages = max(1, min(5, int(num(opts.get("sweep_pages")) or 1)))
        use_filter = bool(opts.get("sweep_use_clearance_filter", True))
        # el barrido reutiliza resultados de menos de 20 h para no gastar doble
        max_age = 20 * 3600
        _sweep_status.update(running=True, started=time.time(), progress="iniciando")
        print(f"[hd-clearance] barrido ({reason}): {len(keywords)} categorias x {len(targets)} tiendas x {pages} pag")

        items, seen, used, cached, errors = [], set(), 0, 0, []
        token_name, token = None, None
        token_failed = False
        total = len(keywords) * len(targets)
        n = 0
        if not api_key:
            errors.append("Falta la API key de SerpApi en Configuration.")
            keywords = []
        for kw in keywords:
            for sid, sname in targets:
                n += 1
                _sweep_status["progress"] = f"{n}/{total}: {kw} @ {sname}"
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
                    if token and use_filter:
                        params["hd_filter_tokens"] = token
                    try:
                        data, from_cache = serp_search(api_key, params, max_age)
                    except RuntimeError as e:
                        errors.append(f"{kw} @ {sname}: {e}")
                        if "Invalid API key" in str(e) or "run out" in str(e).lower():
                            keywords = []  # no tiene sentido seguir
                        break
                    cached += from_cache
                    used += not from_cache
                    products = data.get("products") or []
                    # si el filtro de clearance deja la pagina vacia, se repite sin filtro (1 vez)
                    if "hd_filter_tokens" in params and not products and page == 0 and not token_failed:
                        token_failed = True
                        print(f"[hd-clearance] filtro '{token_name}' sin resultados en '{kw}'; se desactiva")
                        token = None
                        params.pop("hd_filter_tokens")
                        try:
                            data, from_cache = serp_search(api_key, params, max_age)
                            cached += from_cache
                            used += not from_cache
                            products = data.get("products") or []
                        except RuntimeError as e:
                            errors.append(f"{kw} @ {sname}: {e}")
                            break
                    if use_filter and token is None and not token_failed:
                        token_name, token = find_special_token(data)
                        if token:
                            print(f"[hd-clearance] filtro detectado: {token_name} ({token})")
                    for p in products:
                        item = normalize(p, sid, sname, kw)
                        k = (item["id"] or item["title"], sid)
                        if k not in seen:
                            seen.add(k)
                            items.append(item)
                    if len(products) < PAGE_SIZE:
                        break
                if not keywords:
                    break
            if not keywords:
                break

        result = {
            "t": time.time(),
            "day": time.strftime("%Y-%m-%d"),
            "reason": reason,
            "stores": [list(s) for s in targets],
            "keywords": parse_keywords(opts.get("sweep_keywords")),
            "items": sort_items(items),
            "used": used,
            "cached": cached,
            "errors": errors,
            "filter": token_name if (token and not token_failed) else None,
        }
        _write_json(SWEEP_FILE, result)
        print(f"[hd-clearance] barrido listo: {len(items)} productos, {used} busquedas, {len(errors)} errores")
        return True
    finally:
        _sweep_status.update(running=False, progress="")
        _sweep_lock.release()


def start_sweep_thread(opts, reason):
    if _sweep_status["running"]:
        return False
    threading.Thread(target=run_sweep, args=(opts, reason), daemon=True).start()
    return True


def scheduler_loop():
    while True:
        try:
            opts = load_options()
            hour = int(num(opts.get("sweep_hour")) if opts.get("sweep_hour") is not None else -1)
            if hour >= 0 and opts.get("serpapi_key"):
                now = time.localtime()
                today = time.strftime("%Y-%m-%d", now)
                last = load_sweep()
                if now.tm_hour == hour and last.get("day") != today and not _sweep_status["running"]:
                    run_sweep(opts, reason="programado")
        except Exception as e:  # noqa: BLE001
            print(f"[hd-clearance] error en el programador: {e!r}")
        time.sleep(60)


# ---------------------------------------------------------------- HTML
CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#111;color:#eee}
header{background:#f96302;color:#fff;padding:10px 16px;font-weight:700;font-size:18px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header a{color:#fff;font-size:14px;font-weight:600;text-decoration:none;padding:4px 10px;border-radius:6px;background:rgba(0,0,0,.18)}
header a.on{background:#fff;color:#f96302}
form{padding:12px 16px;display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));background:#1b1b1b}
label{font-size:12px;color:#aaa;display:flex;flex-direction:column;gap:4px}
input,select{font-size:16px;padding:8px;border-radius:8px;border:1px solid #333;background:#222;color:#eee}
.chk{flex-direction:row;align-items:center;gap:6px;font-size:14px;color:#ddd}
button,.btn{font-size:16px;padding:10px;border:0;border-radius:8px;background:#f96302;color:#fff;font-weight:700;text-align:center;text-decoration:none}
.btn2{background:#333}
.info{padding:8px 16px;font-size:13px;color:#aaa}.err{padding:4px 16px;color:#ff8a80;font-size:13px}
.run{padding:10px 16px;background:#263238;color:#80deea;font-size:14px}
.grid{display:grid;gap:10px;padding:12px 16px;grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{background:#1e1e1e;border-radius:12px;padding:10px;display:flex;gap:10px}
.card img{width:84px;height:84px;object-fit:contain;background:#fff;border-radius:8px;flex:none}
.t{font-size:13px;line-height:1.3;max-height:3.9em;overflow:hidden}
.p{font-size:20px;font-weight:700;color:#ffb74d}.was{text-decoration:line-through;color:#888;font-size:13px;margin-left:6px}
.badge{display:inline-block;background:#2e7d32;color:#fff;border-radius:6px;padding:1px 6px;font-size:12px;margin-left:6px}
.end{background:#c62828}.sp{background:#6a1b9a}.s{font-size:12px;color:#aaa}.links a{color:#4fc3f7;font-size:12px;margin-right:10px}
"""


def esc(v):
    return html.escape(str(v if v is not None else ""), quote=True)


def money(v):
    return "$" + f"{v:,.2f}" if v is not None else ""


def page(title_view, body, refresh=None):
    nav = (
        f"<a href='?view=deals' class='{'on' if title_view == 'deals' else ''}'>Mejores ofertas</a>"
        f"<a href='?view=search' class='{'on' if title_view == 'search' else ''}'>Buscar</a>"
    )
    meta = f"<meta http-equiv='refresh' content='{refresh};url=?view=deals'>" if refresh else ""
    return (
        "<!doctype html><html lang='es'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"{meta}<title>HD Clearance</title><style>{CSS}</style></head><body>"
        f"<header>HD Clearance {nav}</header>{body}</body></html>"
    )


def filter_fields(form, stores, include_store_all=True):
    sel = form.get("store", "all" if include_store_all else (stores[0][0] if stores else ""))
    store_opts = "".join(
        f'<option value="{esc(s)}"{" selected" if s == sel else ""}>{esc(s)} - {esc(n)}</option>' for s, n in stores
    )
    if include_store_all:
        store_opts += f'<option value="all"{" selected" if sel == "all" else ""}>Todas mis tiendas</option>'
    endings_sel = set(form.get("end_list", []))
    end_boxes = "".join(
        f'<label class="chk"><input type="checkbox" name="end" value="{e}"{" checked" if e in endings_sel else ""}>.{e}</label>'
        for e in ("06", "03", "01", "00", "97")
    )
    chk = lambda name: " checked" if form.get(name) == "1" else ""  # noqa: E731
    return (
        f"<label>Tienda<select name='store'>{store_opts}</select></label>"
        f"<label>% descuento minimo<input name='min_pct' type='number' min='0' max='100' value='{esc(form.get('min_pct', ''))}'></label>"
        f"<label>Precio maximo $<input name='max_price' type='number' min='0' step='0.01' value='{esc(form.get('max_price', ''))}'></label>"
        f"<label>Precio termina en<span style='display:flex;gap:10px;flex-wrap:wrap'>{end_boxes}</span></label>"
        f"<label class='chk'><input type='checkbox' name='stock' value='1'{chk('stock')}>Solo con stock en tienda</label>"
        f"<label class='chk'><input type='checkbox' name='special' value='1'{chk('special')}>Solo con etiqueta Clearance / Special Buy</label>"
    )


def card(it):
    amz_q = urllib.parse.quote_plus(f"{it.get('brand', '')} {it.get('model', '')}".strip() or it.get("title", ""))
    img = f"<img src='{esc(it['thumb'])}' loading='lazy' alt=''>" if it.get("thumb") else "<img alt=''>"
    pct = it.get("pct") or 0
    badge = f"<span class='badge'>-{pct:.0f}%</span>" if pct else ""
    cents = it.get("cents")
    end_badge = f"<span class='badge end'>.{cents:02d}</span>" if cents in (6, 3, 1) else ""
    sp = "".join(f"<span class='badge sp'>{esc(b)}</span>" for b in it.get("badges", []) if SPECIAL_RE.search(b))
    stock = f"{it['qty']} en stock" if it.get("qty") is not None else "stock ?"
    was = it.get("was")
    was_html = money(was) if was and was > (it.get("price") or 0) else ""
    kw = f" · {esc(it['keyword'])}" if it.get("keyword") else ""
    return (
        "<div class='card'>"
        f"{img}<div style='min-width:0'>"
        f"<div class='t'>{esc(it.get('title'))}</div>"
        f"<div><span class='p'>{money(it.get('price'))}</span><span class='was'>{was_html}</span>{badge}{end_badge}{sp}</div>"
        f"<div class='s'>{esc(stock)} · {esc(it.get('store_name'))} (#{esc(it.get('store_id'))}){kw}</div>"
        f"<div class='s'>{esc(it.get('brand'))} {esc(it.get('model'))}</div>"
        "<div class='links'>"
        f"<a href='{esc(it.get('link'))}' target='_blank' rel='noopener'>Home Depot</a>"
        f"<a href='https://www.amazon.com/s?k={amz_q}' target='_blank' rel='noopener'>Amazon</a>"
        f"<a href='https://keepa.com/#!search/1-{amz_q}' target='_blank' rel='noopener'>Keepa</a>"
        "</div></div></div>"
    )


def searches_line(opts):
    if not opts.get("serpapi_key"):
        return "<div class='err'>Falta la API key de SerpApi: ponla en la pestaña Configuration de la app.</div>"
    left = searches_left(opts["serpapi_key"])
    return f"<div class='info'>Busquedas SerpApi restantes este mes: <b>{esc(left)}</b></div>" if left is not None else ""


def render_search(opts, form, results=None, error=None):
    stores = parse_stores(opts.get("stores"))
    if "store" not in form and stores:
        form = dict(form, store=stores[0][0])
    body = [
        "<form method='get'><input type='hidden' name='view' value='search'>",
        f"<label>Buscar (separa con comas)<input name='q' value='{esc(form.get('q', ''))}' placeholder='drill, faucet, ceiling fan'></label>",
        filter_fields(form, stores),
        f"<label>Paginas por busqueda (1-{MAX_PAGES})<input name='pages' type='number' min='1' max='{MAX_PAGES}' value='{esc(form.get('pages', '1'))}'></label>",
        f"<label class='chk'><input type='checkbox' name='fresh' value='1'{' checked' if form.get('fresh') == '1' else ''}>Ignorar cache (gasta busquedas)</label>",
        "<button type='submit'>Buscar</button></form>",
        searches_line(opts),
    ]
    if error:
        body.append(f"<div class='err'>{esc(error)}</div>")
    if results is not None:
        items, used, cached, errors, shown = results
        body.append(
            f"<div class='info'>{len(shown)} de {len(items)} productos cumplen los filtros · "
            f"{used} busquedas usadas · {cached} desde cache</div>"
        )
        body += [f"<div class='err'>{esc(e)}</div>" for e in errors]
        body.append("<div class='grid'>" + "".join(card(it) for it in shown) + "</div>")
    return page("search", "".join(body))


def render_deals(opts, form, notice=None):
    stores = parse_stores(opts.get("stores"))
    sweep = load_sweep()
    targets = sweep_targets(opts)
    keywords = parse_keywords(opts.get("sweep_keywords"))
    pages = max(1, min(5, int(num(opts.get("sweep_pages")) or 1)))
    cost = len(keywords) * len(targets) * pages
    hour = num(opts.get("sweep_hour"))
    sched = f"todos los dias a las {int(hour)}:00" if hour is not None and hour >= 0 else "desactivado"
    running = _sweep_status["running"]

    body = []
    if running:
        body.append(f"<div class='run'>⏳ Barrido en curso… {esc(_sweep_status['progress'])} (esta pagina se actualiza sola)</div>")
    if notice:
        body.append(f"<div class='run'>{esc(notice)}</div>")
    body += [
        "<form method='get'><input type='hidden' name='view' value='deals'>",
        filter_fields(form, stores),
        "<button type='submit'>Filtrar</button>",
        f"<a class='btn btn2' href='?view=deals&sweep=1'>Barrer ahora (~{cost} busquedas)</a>",
        "</form>",
        searches_line(opts),
        f"<div class='info'>Barrido automatico: {esc(sched)} · {len(keywords)} categorias × "
        f"{len(targets)} tienda(s) × {pages} pag ≈ {cost} busquedas (las repetidas en menos de 20 h salen del cache)</div>",
    ]
    if not sweep:
        body.append(
            "<div class='info'>Todavia no hay barrido. Toca <b>Barrer ahora</b> para hacer el primero, "
            "o espera al barrido automatico.</div>"
        )
        return page("deals", "".join(body), refresh=15 if running else None)

    f = read_filters(form)
    items = sweep.get("items", [])
    shown = [it for it in items if matches(it, f)]
    when = time.strftime("%d/%m %I:%M %p", time.localtime(sweep.get("t", 0)))
    flt = f" · filtro usado: {esc(sweep['filter'])}" if sweep.get("filter") else ""
    body.append(
        f"<div class='info'>Ultimo barrido: <b>{esc(when)}</b> ({esc(sweep.get('reason', ''))}) · "
        f"{len(items)} productos revisados · {sweep.get('used', 0)} busquedas usadas · "
        f"{sweep.get('cached', 0)} desde cache{flt} · <b>{len(shown)}</b> cumplen tus filtros</div>"
    )
    errs = sweep.get("errors") or []
    body += [f"<div class='err'>{esc(e)}</div>" for e in errs[:5]]
    if len(errs) > 5:
        body.append(f"<div class='err'>… y {len(errs) - 5} errores mas (ver Log de la app)</div>")
    body.append("<div class='grid'>" + "".join(card(it) for it in shown[:400]) + "</div>")
    if len(shown) > 400:
        body.append("<div class='info'>Se muestran los primeros 400. Ajusta los filtros para ver menos.</div>")
    return page("deals", "".join(body), refresh=15 if running else None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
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
        view = form.get("view") or ("search" if form.get("q") else "deals")
        try:
            if view == "deals":
                notice = None
                if form.get("sweep") == "1":
                    if not opts.get("serpapi_key"):
                        notice = "Falta la API key de SerpApi en Configuration."
                    elif start_sweep_thread(opts, "manual"):
                        time.sleep(1)
                        notice = "Barrido iniciado. Tarda unos minutos; puedes cerrar esta pagina."
                    else:
                        notice = "Ya hay un barrido en curso."
                return self._send(200, render_deals(opts, form, notice))
            if not form.get("q"):
                return self._send(200, render_search(opts, form))
            items, used, cached, errors = run_search(opts, form)
            f = read_filters(form)
            f["store"] = ""  # la tienda ya se aplico en la busqueda
            shown = sort_items([it for it in items if matches(it, f)])
            body = render_search(opts, form, results=(items, used, cached, errors, shown))
        except RuntimeError as e:
            body = render_search(opts, form, error=str(e))
        except Exception as e:  # noqa: BLE001
            print(f"[hd-clearance] error inesperado: {e!r}")
            body = page(view, f"<div class='err'>Error inesperado: {esc(e)}</div>")
        self._send(200, body)


def main():
    opts = load_options()
    print(
        f"[hd-clearance] v0.2 en puerto {PORT}; tiendas: {parse_stores(opts.get('stores'))}; "
        f"barrido: {sweep_targets(opts)} a las {opts.get('sweep_hour')}h; TZ={os.environ.get('TZ', '?')}"
    )
    if not opts.get("serpapi_key"):
        print("[hd-clearance] AVISO: falta serpapi_key en Configuration")
    threading.Thread(target=scheduler_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
