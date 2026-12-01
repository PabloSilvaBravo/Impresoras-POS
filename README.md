# Impresoras-POS

Servicio HTTP en una Raspberry Pi 5 para imprimir etiquetas en impresoras
térmicas **Xprinter XP-420B** (u otras compatibles con TSPL) vía API /
webhook. Preparado para crecer a varias impresoras USB conectadas a la misma
Pi.

Stack:

- Raspberry Pi OS Lite (64-bit), headless.
- Docker + Docker Compose.
- FastAPI + generador de comandos **TSPL** nativo de la XP-420B.
- Acceso directo al dispositivo USB (`/dev/usb/lpX`) — sin CUPS.

---

## 1. Flashear la Raspberry Pi desde tu Mac (sin pantalla)

1. Instala **Raspberry Pi Imager** en el Mac:
   `brew install --cask raspberry-pi-imager` (o descárgalo desde
   raspberrypi.com).
2. Inserta la microSD en el Mac.
3. Abre Raspberry Pi Imager y elige:
   - **Dispositivo:** Raspberry Pi 5
   - **Sistema:** Raspberry Pi OS **Lite (64-bit)**
   - **Almacenamiento:** tu microSD
4. Pulsa **"Siguiente" → "Editar ajustes"** y configura:
   - **Hostname:** `impresoras` (será `impresoras.local`).
   - **Usuario / contraseña:** por ejemplo `pi` y una contraseña fuerte.
   - **Wi-Fi:** SSID y contraseña de tu red (country: CL o el que
     corresponda). Si vas a usar Ethernet puedes saltarlo.
   - **Locale:** tu zona horaria y teclado.
   - **Pestaña Services:** habilita **SSH** (con contraseña, o mejor con
     clave pública si ya tienes una `~/.ssh/id_*.pub`).
5. Guarda, escribe la tarjeta y espera a que termine.
6. Inserta la microSD en la Pi, conecta la impresora XP-420B por USB, y
   alimenta la Pi. Espera ~1 minuto a que bootee y se conecte al Wi-Fi.

### Conectarte por SSH

Desde el Mac:

```bash
ssh pi@impresoras.local
```

Si `impresoras.local` no resuelve:

- Conéctala por cable Ethernet al router, o
- busca la IP en tu router / `arp -a`, y usa `ssh pi@<ip>`.

---

## 2. Instalar todo con un solo comando

Dentro de la Pi (por SSH):

```bash
curl -fsSL https://raw.githubusercontent.com/PabloSilvaBravo/Impresoras-POS/main/scripts/install.sh | bash
```

Este one-liner:

- Instala `git` si falta y clona el repo en `~/Impresoras-POS`.
- Lanza `scripts/bootstrap.sh`, que:
  - Hace `apt update` e instala `curl`, `gnupg`, `usbutils`, `openssl`.
  - Instala Docker Engine + Compose (oficial) y te agrega al grupo `docker`.
  - Carga el módulo del kernel `usblp` (crea `/dev/usb/lp0`, `/dev/usb/lp1`, …).
  - Instala la regla udev con permisos para impresoras USB.
  - Crea `.env` con un `API_TOKEN` aleatorio y `api/config/printers.yml`.
  - Hace `docker compose up -d --build` y espera a que `/health` responda.
  - Imprime al final la URL del servicio y el `API_TOKEN` generado.

> El bootstrap usa `sg docker -c ...` para tomar la membresía del grupo
> `docker` sin necesidad de cerrar sesión. Si prefieres, también puedes
> salir y volver a entrar por SSH después.

---

## 3. Configurar tus impresoras

Con el bootstrap ya corrido, el servicio levanta con la config por defecto
(una XP-420B en `/dev/usb/lp0`). Si tu layout es distinto:

1. Verifica qué ve la Pi:

   ```bash
   ~/Impresoras-POS/scripts/detect-printers.sh
   ```

2. Edita `~/Impresoras-POS/api/config/printers.yml` (ids, device, medidas).
   Para sumar más impresoras, duplica el bloque con otro `id` y `device`
   (`/dev/usb/lp1`, etc.) y reinicia: `docker compose restart api`.

3. Si no quieres autenticación (sólo LAN privada), edita `.env` y deja
   `API_TOKEN=` vacío. El token aleatorio generado por el bootstrap se
   imprimió al final de su ejecución y vive en `.env`.

### (Opcional) Nombres estables por impresora

Si vas a conectar varias XP-420B iguales, el orden de `lp0/lp1` puede
cambiar entre reinicios. Para fijarlos:

1. Conecta **sólo una** y corre `./scripts/detect-printers.sh`. Copia
   `idVendor`, `idProduct` y `serial`.
2. Edita `/etc/udev/rules.d/99-impresoras-pos.rules` (ya instalado por el
   bootstrap) y descomenta la línea `SYMLINK+="usb/xprinter-principal"`
   reemplazando los `XXXX/YYYY/ZZZZ`.
3. `sudo udevadm control --reload-rules && sudo udevadm trigger`.
4. En `printers.yml`, usa `device: /dev/usb/xprinter-principal`.

---

## 4. Operar el servicio

El bootstrap ya lo levantó. Para administrarlo:

```bash
cd ~/Impresoras-POS
docker compose ps
docker compose logs -f api
docker compose restart api
docker compose down      # detener
docker compose up -d     # iniciar
```

Desde tu Mac u otro equipo en la red:

```bash
curl http://impresoras.local:8000/health
```

---

## 5. Imprimir

### Prueba rápida

```bash
API_TOKEN=<tu token> ./scripts/test-print.sh principal http://impresoras.local:8000
```

### API

Todas las rutas aceptan `Authorization: Bearer <API_TOKEN>` si lo
configuraste.

- `GET /health` — estado del servicio.
- `GET /printers` — impresoras configuradas y si están conectadas.
- `GET /printers/discover` — lista los `/dev/usb/lpX` visibles.
- `POST /print/{printer_id}` — imprime una etiqueta estructurada.
- `POST /print/{printer_id}/raw` — envía comandos TSPL crudos (útil para
  diseños avanzados).
- `POST /document/{printer_id}` — baja un PDF (`pdf_url`) y lo imprime en una
  impresora IPP (la Brother A4), por su cola. Ver la sección 9.

Estructura de `POST /print/{printer_id}`:

```json
{
  "width_mm": 100,
  "height_mm": 60,
  "gap_mm": 2,
  "copies": 1,
  "elements": [
    {"type": "text",    "x_mm": 5,  "y_mm": 5,  "content": "Pedido #123", "font": "4"},
    {"type": "barcode", "x_mm": 5,  "y_mm": 20, "content": "POS-000123", "symbology": "128", "height_mm": 12},
    {"type": "qrcode",  "x_mm": 70, "y_mm": 20, "content": "https://tu-dominio/pedido/123", "cell_width": 4},
    {"type": "line",    "x_mm": 5,  "y_mm": 45, "width_mm": 90, "thickness_mm": 0.4},
    {"type": "box",     "x_mm": 5,  "y_mm": 50, "width_mm": 90, "height_mm": 5, "thickness": 2}
  ]
}
```

Tipos de elementos soportados: `text`, `barcode`, `qrcode`, `line`, `box`.
Coordenadas y medidas siempre en **milímetros** — el API convierte a
puntos según `dots_per_mm` de cada impresora (XP-420B = 8 dots/mm = 203 dpi).

### Webhook desde otro sistema

Apunta tu POS / ERP / Zapier / n8n a:

```
POST http://<ip-pi>:8000/print/principal
Authorization: Bearer <API_TOKEN>
Content-Type: application/json
```

con el mismo JSON de arriba.

---

## 6. Agregar más impresoras a futuro

1. Conecta la nueva impresora a un puerto USB libre.
2. `./scripts/detect-printers.sh` para ver el nuevo `/dev/usb/lpX` (o el
   symlink estable si configuraste udev).
3. Añade otro bloque en `api/config/printers.yml` con un `id` nuevo.
4. `docker compose restart api`.

No necesitas rebuildear la imagen Docker — el `/dev` del host está montado
y el contenedor ve los dispositivos nuevos al reiniciar el servicio.

---

## 7. Operación y mantenimiento

- Logs del servicio: `docker compose logs -f api`.
- Actualizar código: `git pull && docker compose up -d --build`.
- Autoarranque: Docker ya está configurado para iniciar al bootear; el
  servicio usa `restart: unless-stopped`.
- **Rotar el `API_TOKEN`** (si se filtró o por higiene):
  ```bash
  sed -i "s|^API_TOKEN=.*|API_TOKEN=$(openssl rand -hex 24)|" .env
  docker compose up -d --force-recreate api
  grep API_TOKEN .env
  ```
  Usa `up -d --force-recreate`, **no** `restart` — `restart` no relee el
  archivo `.env`.
- Acceso remoto seguro: si vas a exponer el puerto 8000 fuera de la LAN,
  ponlo detrás de un Cloudflare Tunnel o un reverse proxy con TLS
  (Caddy/Traefik) en vez de abrirlo directo a internet.

---

## 8. Troubleshooting

| Síntoma | Qué revisar |
|--------|-------------|
| `GET /printers` dice `available: false` | `ls /dev/usb/lp*` en la Pi. Si no aparece, revisa cable/USB y `sudo modprobe usblp`. |
| `curl` se queda colgado | La impresora está sin papel o apagada. |
| Imprime caracteres raros | Confirma que la XP-420B está en modo **TSPL** (no ESC/POS). Algunos modelos se cambian por software con la utilidad del fabricante en Windows. |
| Cambió `lp0` ↔ `lp1` tras reiniciar | Usa el symlink udev estable descrito en la sección 3. |
| Permiso denegado al escribir al device | Revisa que el bootstrap haya instalado `/etc/udev/rules.d/99-impresoras-pos.rules` y reinicia. |

---

## 9. Documentos A4 por IPP: la cola de `POST /document/{id}`

Desde el 1-dic-2026 cada impresora IPP (hoy la Brother DCP-T720DW) tiene su
cola en la Pi (`api/app/cola_ipp.py`):

- Un documento a la vez, en orden de llegada. Nunca rechaza por estar
  ocupada: el documento espera su turno.
- Lo manda una tarea aparte de la petición. Si quien pidió cuelga (Cloudflare
  corta a los 100 s), el documento sale igual, completo. El turno se suelta
  recién cuando la impresora aceptó la última hoja.
- El PDF se baja apenas llega la petición, mientras espera su turno. Si la
  bajada falla, responde altiro, sin esperar turno ni ocupar la impresora.
- Una hoja se repite solo si la impresora contesta ocupada
  (`server-error-busy`, 0x0507) o no abre la conexión (no se mandó nada), con
  esperas de 1, 2, 4, 8 y 15 s hasta `ipp_busy_retry_s`. Lo que la impresora
  pudo haber aceptado no se repite: no hay hojas dobles.
- `GET /health` muestra `colas`: por impresora, si hay un documento en curso
  y cuántos esperan.
- Al detener el contenedor (deploy, restart) espera hasta 90 s que la cola
  termine (`stop_grace_period: 100s` en `docker-compose.yml`). La cola vive en
  memoria: un solo proceso de uvicorn, nunca varios workers.
- El registro (`docker compose logs api | grep "IPP document"`) dice cuándo
  llegó cada documento, cuánto esperó su turno, cada hoja con su job-id y cada
  reintento, y el motivo de cada falla. Nunca escribe el enlace del PDF, solo
  su host.

Respuesta:

- Éxito: HTTP 200 como antes (`status`, `ipp_status`, `ipp_reason`, `bytes`,
  `copies`, `format` y, si se convirtió, `converted_from` y `pages`), más
  `espera_cola_s` (segundos que esperó su turno) y `reintentos` (cuántas veces
  se repitió una hoja por ocupada o sin conexión).
- Falla: HTTP 503, nunca 502 (Cloudflare tapa el detalle de un 502):

  ```json
  {"detail": {"codigo": "ocupada_agotada", "paginas_total": 3, "paginas_enviadas": 1,
              "pagina_fallida": 2, "resultado_desconocido": true, "mensaje": "..."}}
  ```

  `codigo`: `pagina_fallida` (la impresora rechazó una hoja, o no contestó
  después de recibir datos), `ocupada_agotada`, `impresora_no_responde`,
  `bajada_fallida` o `conversion_fallida`. Con `resultado_desconocido: false`
  se sabe que no salió nada de ese documento. Con `true` alguna hoja pudo
  haber salido: no reenviarlo sin mirar la bandeja.

Opciones por impresora en `printers.yml` (sin ellas, los formatos quedan como
antes):

| Clave | Por omisión | Qué hace |
|-------|-------------|----------|
| `ipp_format` | `auto` | `auto`: PDF, luego PostScript, luego JPEG (un trabajo por hoja). `image/jpeg`: directo a JPEG, sin los dos intentos que la Brother rechaza. `image/pwg-raster`: el documento entero en un solo trabajo, así nada de otro computador se mete entre sus hojas. |
| `ipp_pwg_type` | `srgb_8` | Solo con `image/pwg-raster`: `srgb_8` (color) o `sgray_8` (gris, pesa la mitad o menos). |
| `ipp_busy_retry_s` | `45` | Hasta cuántos segundos se repite una hoja ocupada o sin conexión. |
| `ipp_timeout_s` | `120` | Espera de la respuesta a cada trabajo (antes 30 s). La Brother no contesta un trabajo mientras imprime el anterior. |

El código anterior al 1-dic-2026 no conoce estas claves y no arranca con
ellas: se agregan después de desplegar este código y se sacan antes de volver
atrás. Un cambio en `printers.yml` se aplica con `docker compose restart api`.

`image/pwg-raster` (`api/app/pwg_raster.py`) no necesita nada nuevo en la
imagen: dibuja cada página con pdftoppm a 300 dpi y la comprime en Python. Su
salida es igual byte a byte a la de libcups (las pruebas lo comparan en
macOS) y CUPS (`ippeveprinter` con `ippevepcl`) la lee entera. Viene apagado:
antes de dejarlo, probarlo en papel con una hoja.

### Pruebas (sin papel)

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r api/requirements.txt -r api/requirements-dev.txt
cd api && ../.venv/bin/pytest
```

Usan una impresora IPP falsa en 127.0.0.1 que, como la Brother, no contesta un
trabajo mientras imprime el anterior. Necesitan poppler (`pdftoppm`,
`pdfinfo`, `pdftops`).

