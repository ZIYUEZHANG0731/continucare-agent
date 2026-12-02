"""Optional standard gzip for complete terminal JSON responses."""

from gzip import compress
from re import compile

from starlette.responses import Response

MINIMUM_BYTES = 1024
WEIGHT = compile(r"q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)")


def _quality_values(header):
    values = {}
    for member in header.lower().split(","):
        name, separator, parameter = member.strip().partition(";")
        name = name.strip()
        if name == "x-gzip":
            name = "gzip"
        if name not in {"gzip", "identity", "*"}:
            continue
        weight = WEIGHT.fullmatch(parameter.strip()) if separator else None
        if separator and weight is None:
            continue
        quality = float(weight[1]) if weight else 1.0
        values[name] = min(quality, values.get(name, 1.0))
    return values


def terminal_content_encoding(response: Response, accept_encoding: str, level: int) -> Response:
    vary = {name.strip().lower() for name in response.headers.get("vary", "").split(",")}
    if not {"*", "accept-encoding"} & vary:
        response.headers.add_vary_header("Accept-Encoding")
    if response.status_code not in (200, 304) or "Content-Encoding" in response.headers:
        return response

    quality = _quality_values(accept_encoding)
    wildcard = quality.get("*")
    gzip = quality.get("gzip", wildcard or 0)
    identity = quality.get("identity", 0 if wildcard == 0 else None)
    if gzip == 0 and identity == 0:
        return Response(status_code=406, headers={"Vary": response.headers["Vary"]})
    prefer_gzip = gzip > 0 and (identity is None or gzip >= identity)
    if response.status_code == 304 or not prefer_gzip or (len(response.body) < MINIMUM_BYTES and identity != 0):
        return response

    response.body = compress(response.body, compresslevel=level, mtime=0)
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(response.body))
    return response
