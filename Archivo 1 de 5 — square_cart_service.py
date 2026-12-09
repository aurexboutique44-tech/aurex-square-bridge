#!/usr/bin/env python3
"""AUREX BOUTIQUE - Generador de enlaces de pago Square para el carrito completo.

Recibe un carrito (JSON), valida cada precio contra price_catalog.json y crea
UN solo enlace de pago de Square Checkout (CreatePaymentLink) con todos los
articulos mas un envio unico fijo de C$15.00 CAD.

Uso:
  python3 square_cart_service.py --cart ejemplo.json --dry-run   # imprime el payload, no llama a Square
  python3 square_cart_service.py --cart ejemplo.json             # crea el enlace real (requiere conector)
  python3 square_cart_service.py --list-locations                # lectura inofensiva, devuelve location_id
  python3 square_cart_service.py --serve 8787                    # endpoint HTTP para la app
  python3 square_cart_service.py --serve                         # Render: 0.0.0.0:$PORT (ver abajo)

Credencial, dos modos:
- Dentro de Muse (local): la credencial NUNCA vive en este archivo ni en
  variables de entorno; en modo live se obtiene el surrogate del conector
  registrado custom.square-api con dynamic_credentials.py y Muse
  intercambia el token real solo en la llamada aprobada a
  connect.squareup.com.
- Fuera de Muse (Render): si existe la variable de entorno
  SQUARE_ACCESS_TOKEN, el servicio la usa directo como Bearer contra Square
  y escucha en 0.0.0.0:$PORT. El token vive SOLO en los secretos del
  hospedaje; nunca se escribe en archivos ni se imprime en logs.
"""

import argparse
import json
import os
import sys
import unicodedata
import urllib.request
import uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

HERE = Path(__file__).resolve().parent
CATALOG_PATH = HERE / "price_catalog.json"
CONFIG_PATH = HERE / "config.json"

SQUARE_VERSION = "2026-09-16"
PROD_HOST = "connect.squareup.com"
SANDBOX_HOST = "connect.squareupsandbox.com"
PAYMENT_LINKS_PATH = "/v2/online-checkout/payment-links"

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")


def external_mode() -> bool:
    """True cuando corre fuera de Muse (Render): hay token en el entorno."""
    return bool(os.environ.get("SQUARE_ACCESS_TOKEN"))

# Claves aceptadas por articulo (la app puede mandar EN o ES)
KEY_ALIASES = {
    "name": ("name", "nombre"),
    "size": ("size", "talla", "variacion", "variation"),
    "color": ("color", "couleur"),
    "quantity": ("quantity", "cantidad", "qty"),
    "unit_price_cad": ("unit_price_cad", "precio_unitario_cad", "price_cad", "precio"),
    "catalog_object_id": ("catalog_object_id", "variation_id", "square_variation_id"),
}


def money_to_cents(value) -> int:
    """Convierte un monto CAD (Decimal-compatible) a centavos enteros."""
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def cents_to_str(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.casefold().split())


def get_field(item: dict, canonical: str):
    for key in KEY_ALIASES[canonical]:
        if key in item and item[key] not in (None, ""):
            return item[key]
    return None


def load_catalog() -> dict:
    with open(CATALOG_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def find_product(catalog: dict, name: str):
    target = normalize(name)
    for product in catalog["products"]:
        if normalize(product["name"]) == target:
            return product
    for product in catalog["products"]:
        pname = normalize(product["name"])
        if target in pname or pname in target:
            return product
    return None


def parse_cart(raw: dict) -> list:
    items_raw = raw.get("items") or raw.get("articulos") or raw.get("cart") or []
    items = []
    for raw_item in items_raw:
        items.append(
            {
                "name": get_field(raw_item, "name"),
                "size": get_field(raw_item, "size"),
                "color": get_field(raw_item, "color"),
                "quantity": get_field(raw_item, "quantity"),
                "unit_price_cad": get_field(raw_item, "unit_price_cad"),
                "catalog_object_id": get_field(raw_item, "catalog_object_id"),
            }
        )
    return items


def validate_cart(items: list, catalog: dict) -> list:
    """Devuelve la lista de errores. Lista vacia = carrito valido."""
    errors = []
    if not items:
        return ["El carrito esta vacio."]
    for idx, item in enumerate(items, start=1):
        label = f"Articulo {idx} ({item.get('name') or 'sin nombre'})"
        if not item["name"]:
            errors.append(f"{label}: falta el nombre.")
            continue
        qty = item["quantity"]
        if not isinstance(qty, int) or isinstance(qty, bool) or qty < 1 or qty > 99:
            errors.append(f"{label}: cantidad invalida ({qty!r}); debe ser un entero de 1 a 99.")
        if item["unit_price_cad"] is None:
            errors.append(f"{label}: falta el precio unitario CAD.")
            continue
        price = Decimal(str(item["unit_price_cad"]))
        if price <= 0:
            errors.append(f"{label}: el precio debe ser mayor que cero.")
            continue
        product = find_product(catalog, item["name"])
        if product is None:
            errors.append(f"{label}: producto no reconocido en el catalogo de precios conocidos.")
            continue
        if "sizes_cad" in product:
            size = str(item["size"]).strip().upper() if item["size"] else None
            ladder = {k.upper(): v for k, v in product["sizes_cad"].items()}
            if size is None:
                errors.append(f"{label}: este producto exige talla; precios por talla verificados.")
            elif size not in ladder:
                errors.append(f"{label}: talla {size} no existe en la escalera verificada.")
            elif price != Decimal(str(ladder[size])):
                errors.append(
                    f"{label}: precio {price} CAD no coincide con el verificado "
                    f"para la talla {size} ({ladder[size]} CAD)."
                )
        elif "price_cad" in product:
            if price != Decimal(str(product["price_cad"])):
                errors.append(
                    f"{label}: precio {price} CAD no coincide con el precio fijo "
                    f"conocido ({product['price_cad']} CAD)."
                )
        else:
            lo, hi = Decimal(str(product["min_cad"])), Decimal(str(product["max_cad"]))
            if price < lo or price > hi:
                errors.append(
                    f"{label}: precio {price} CAD fuera del rango conocido "
                    f"({lo} a {hi} CAD)."
                )
    return errors


def build_payload(items: list, catalog: dict, location_id: str) -> dict:
    line_items = []
    for item in items:
        qty = str(item["quantity"])
        if item["catalog_object_id"]:
            line_items.append({"catalog_object_id": item["catalog_object_id"], "quantity": qty})
            continue
        line = {
            "name": item["name"],
            "quantity": qty,
            "base_price_money": {
                "amount": money_to_cents(item["unit_price_cad"]),
                "currency": catalog["currency"],
            },
        }
        variation_bits = []
        if item["size"]:
            variation_bits.append(f"Talla {item['size']}")
        if item["color"]:
            variation_bits.append(str(item["color"]))
        if variation_bits:
            line["variation_name"] = " - ".join(variation_bits)
        line_items.append(line)

    total_qty = sum(i["quantity"] for i in items)
    payload = {
        "idempotency_key": uuid.uuid4().hex,
        "description": f"AUREX BOUTIQUE - commande app ({total_qty} article(s))",
        "order": {
            "location_id": location_id,
            "line_items": line_items,
        },
        "checkout_options": {
            "ask_for_shipping_address": True,
            "shipping_fee": {
                "name": "Livraison Commande Canada",
                "charge": {
                    "amount": money_to_cents(catalog["shipping_fee_cad"]),
                    "currency": catalog["currency"],
                },
            },
            "accepted_payment_methods": {
                "card": True,
                "apple_pay": True,
                "google_pay": True,
                "afterpay_clearpay": True,
            },
        },
    }
    return payload


def cart_totals(items: list, catalog: dict) -> dict:
    subtotal = sum(money_to_cents(i["unit_price_cad"]) * i["quantity"] for i in items)
    shipping = money_to_cents(catalog["shipping_fee_cad"])
    return {
        "subtotal_cad": cents_to_str(subtotal),
        "shipping_cad": cents_to_str(shipping),
        "total_cad": cents_to_str(subtotal + shipping),
        "currency": catalog["currency"],
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def square_request(method: str, host: str, path: str, body: dict | None):
    """Llama a Square.

    Modo externo (Render): Bearer directo con SQUARE_ACCESS_TOKEN del entorno.
    Modo Muse (local): surrogate del conector custom.square-api; Muse
    intercambia el token real solo en la llamada aprobada.
    """
    url = f"https://{host}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    request.add_header("Square-Version", SQUARE_VERSION)
    token = os.environ.get("SQUARE_ACCESS_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    from dynamic_credentials import add_surrogate_to_request, read_json_response

    add_surrogate_to_request(request, "custom.square-api", allowed_hosts=[PROD_HOST])
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
        return read_json_response(response)


def create_payment_link(items: list, catalog: dict, location_id: str, sandbox: bool = False) -> dict:
    payload = build_payload(items, catalog, location_id)
    host = SANDBOX_HOST if sandbox else PROD_HOST
    result = square_request("POST", host, PAYMENT_LINKS_PATH, payload)
    link = result.get("payment_link", {})
    orders = result.get("related_resources", {}).get("orders", [])
    return {
        "url": link.get("url"),
        "long_url": link.get("long_url"),
        "payment_link_id": link.get("id"),
        "order_id": orders[0].get("id") if orders else None,
        "totals": cart_totals(items, catalog),
    }


def process_cart(raw_cart: dict, location_id: str, dry_run: bool, sandbox: bool = False) -> dict:
    catalog = load_catalog()
    items = parse_cart(raw_cart)
    errors = validate_cart(items, catalog)
    if errors:
        return {"ok": False, "errors": errors}
    if dry_run:
        payload = build_payload(items, catalog, location_id)
        return {
            "ok": True,
            "dry_run": True,
            "request": {
                "method": "POST",
                "url": f"https://{SANDBOX_HOST if sandbox else PROD_HOST}{PAYMENT_LINKS_PATH}",
                "headers": {
                    "Authorization": (
                        "Bearer <token del entorno SQUARE_ACCESS_TOKEN>"
                        if external_mode()
                        else "Bearer <token del conector custom.square-api>"
                    ),
                    "Content-Type": "application/json",
                    "Square-Version": SQUARE_VERSION,
                },
                "body": payload,
            },
            "totals": cart_totals(items, catalog),
        }
    if location_id.startswith("PENDING"):
        return {
            "ok": False,
            "errors": [
                "Falta el location_id real de Square en config.json. "
                "Corre --list-locations tras registrar el conector."
            ],
        }
    result = create_payment_link(items, catalog, location_id, sandbox=sandbox)
    return {"ok": True, "dry_run": False, **result}


def serve(port: int, location_id: str, host: str = "127.0.0.1"):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    config = load_config()
    endpoint_secret = os.environ.get("AUREX_ENDPOINT_SECRET") or config.get("endpoint_secret")

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, obj: dict):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):  # noqa: N802 - nombre exigido por BaseHTTPRequestHandler
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Aurex-Secret")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                self._reply(200, {"ok": True, "service": "aurex-square-integration"})
            else:
                self._reply(404, {"ok": False, "errors": ["Ruta no encontrada."]})

        def do_POST(self):  # noqa: N802
            if self.path != "/create-payment-link":
                self._reply(404, {"ok": False, "errors": ["Ruta no encontrada."]})
                return
            if endpoint_secret and self.headers.get("X-Aurex-Secret") != endpoint_secret:
                self._reply(401, {"ok": False, "errors": ["Secreto del endpoint invalido."]})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                self._reply(400, {"ok": False, "errors": ["JSON invalido."]})
                return
            result = process_cart(raw, location_id, dry_run=False)
            self._reply(200 if result.get("ok") else 422, result)

        def log_message(self, *args):  # silencio: nunca registrar cuerpos con datos del cliente
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    print(f"aurex-square-integration escuchando en http://{host}:{port}", file=sys.stderr)
    server.serve_forever()


def main() -> int:
    global CONFIG_PATH
    parser = argparse.ArgumentParser(description="Enlace de pago Square para el carrito AUREX completo")
    parser.add_argument("--cart", help="Archivo JSON del carrito (o - para stdin)")
    parser.add_argument("--dry-run", action="store_true", help="Solo construye e imprime el payload")
    parser.add_argument("--sandbox", action="store_true", help="Usa el host sandbox de Square (sin registrar aun)")
    parser.add_argument("--list-locations", action="store_true", help="Lectura inofensiva: lista locations de la cuenta")
    parser.add_argument(
        "--serve",
        type=int,
        nargs="?",
        const=0,
        default=None,
        metavar="PORT",
        help="Levanta el endpoint HTTP (puerto opcional; en modo externo usa $PORT)",
    )
    parser.add_argument("--config", default=str(CONFIG_PATH), help="Ruta de config.json")
    args = parser.parse_args()

    CONFIG_PATH = Path(args.config)
    config = load_config()
    location_id = os.environ.get("SQUARE_LOCATION_ID") or config.get("location_id", "PENDING_LOCATION_ID")

    if args.list_locations:
        result = square_request("GET", PROD_HOST, "/v2/locations", None)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.serve is not None:
        if external_mode():
            port = int(os.environ.get("PORT") or args.serve or 10000)
            serve(port, location_id, host="0.0.0.0")
        else:
            serve(args.serve or 8787, location_id)
        return 0

    if not args.cart:
        parser.error("Se requiere --cart, --list-locations o --serve.")
    raw_text = sys.stdin.read() if args.cart == "-" else Path(args.cart).read_text(encoding="utf-8")
    raw_cart = json.loads(raw_text)
    result = process_cart(raw_cart, location_id, dry_run=args.dry_run, sandbox=args.sandbox)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if location_id.startswith("PENDING") and args.dry_run:
        print(
            "AVISO: location_id es un marcador. El payload es exacto en forma; "
            "falta el location_id real para producción.",
            file=sys.stderr,
        )
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
