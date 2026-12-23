#!/usr/bin/env python
"""Prueba que desplegar un servicio no deja a nadie sin respuesta: lo reinicia como en un despliegue
(kubectl rollout restart) mientras pide una página sin parar por el gateway, y cuenta lo que falló o tardó demasiado.

REINICIA el servicio en el contexto que se le dé: solo para el clúster local (se niega con cualquier otro).

  python scripts/probar_despliegue_sin_cortes.py frontend
  python scripts/probar_despliegue_sin_cortes.py productos --ruta /api/productos/productos
  python scripts/probar_despliegue_sin_cortes.py traefik-gateway --veces 1

Por qué: Kubernetes manda apagar el pod viejo y lo saca del balanceo a la vez, así que durante un instante el gateway
todavía le manda visitas. Si ya se apagó, esas visitas se quedan esperando a una dirección que no contesta. El
`preStop: sleep 5` de cada manifiesto lo mantiene atendiendo hasta que el gateway deja de usarlo.

Código de salida: 0 = nadie se quedó sin respuesta, 1 = hubo cortes.
"""
import argparse
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

CONTEXTO = "docker-desktop"
CADA = 0.05          # segundos entre dos visitas de cada hilo
HILOS = 6
ESPERA_MAXIMA = 6    # segundos sin respuesta: el visitante ya cree que no funciona
LENTA = 2.0          # una respuesta que tarda más que esto cuenta como corte
DESPUES = 8          # segundos que se sigue pidiendo cuando el despliegue ya terminó


def visita(url):
    """(qué salió mal o None, cuánto tardó) de una visita."""
    inicio = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=ESPERA_MAXIMA) as r:
            r.read()
            problema = None
    except urllib.error.HTTPError as e:
        problema = f"HTTP {e.code}" if e.code >= 500 else None
    except Exception as e:  # sin respuesta, conexión cortada…
        problema = type(getattr(e, "reason", e)).__name__
    tardo = time.monotonic() - inicio
    return problema or ("lenta" if tardo > LENTA else None), tardo


def visitar(url, fin, cuenta, cortes, candado):
    while not fin.is_set():
        problema, tardo = visita(url)
        with candado:
            cuenta.append(tardo)
            if problema:
                cortes.append((time.strftime("%H:%M:%S"), problema, tardo))
        fin.wait(CADA)


def kubectl(*argumentos):
    return subprocess.run(["kubectl", "--context", CONTEXTO, *argumentos], check=True, capture_output=True, text=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("servicio", help="el Deployment que se reinicia")
    # 127.0.0.1 y no localhost: en Windows, Python prueba antes localhost por IPv6 y cada visita tarda 2 segundos más.
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--ruta", default="/", help="la página que se pide mientras tanto")
    ap.add_argument("--veces", type=int, default=2, help="cuántos despliegues seguidos")
    args = ap.parse_args()

    antes = [visita(args.base + args.ruta) for _ in range(10)]
    if any(problema for problema, _ in antes):
        sys.exit(f"Ya fallaba antes de desplegar: {next(p for p, _ in antes if p)}. No se reinició nada.")

    fin, cuenta, cortes, candado = threading.Event(), [], [], threading.Lock()
    hilos = [threading.Thread(target=visitar, args=(args.base + args.ruta, fin, cuenta, cortes, candado), daemon=True)
             for _ in range(HILOS)]
    for h in hilos:
        h.start()
    try:
        for _ in range(args.veces):
            kubectl("rollout", "restart", f"deployment/{args.servicio}")
            kubectl("rollout", "status", f"deployment/{args.servicio}", "--timeout=180s")
            time.sleep(DESPUES)
    finally:
        fin.set()
        for h in hilos:
            h.join(ESPERA_MAXIMA + 1)

    print(f"{args.servicio}: {args.veces} despliegues, {len(cuenta)} visitas a {args.ruta}, "
          f"{len(cortes)} sin respuesta a tiempo (la más lenta, {max(cuenta):.2f} s)")
    for hora, problema, tardo in cortes[:12]:
        print(f"   {hora}  {problema}  {tardo:.2f} s")
    return 1 if cortes else 0


if __name__ == "__main__":
    sys.exit(main())
